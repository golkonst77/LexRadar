"""GET-only P0.7 diagnostics. Reports counts without addresses or CRM IDs."""

import argparse
import hashlib
import json
import re
import sqlite3
import sys
import traceback

import control_mail_health as mail_health
from control_inbound import EMAIL_FIELDS
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlencode

from control_followup import JOURNALS, check_local_call_action, control_bindings, mailing_records, sent_time
from control_mailing import Mailing, REPEAT_DRAFT_MARKER, SETTINGS_PATH, draft_hash, load_settings, next_slot
from control_sales_dry_run import (
    EXCLUDE, MAX_AGE, SAFE_ID, contact_permission_reason, fresh, key_for, page_rows, plan, queue_snapshot,
    stage_email, actual_send,
)
from src.lexradar.contact_admission import MOSCOW, Queue, calendar_age
from src.lexradar.contact_crm_adapter import Evidence, OriginalEmail
from src.lexradar.contact_inbound import FRESH, MESSAGE_ID, coverage, disposition, verified_items
from src.lexradar.contact_reservation import Blocked, ReservationStore
from src.lexradar.espo_export import ADDRESS, API, APIError, Exporter, Hold, SENDER

MARKER = re.compile(r"LexRadar followup Email/([A-Za-z0-9_-]+)(?:\r?\n|\Z)")


class CollectionValidationError(Blocked):
    """Validation failure with diagnostic details safe to print."""


def read_rows(api, entity, fields, *, filters=None):
    records, seen, offset, expected_total = [], set(), 0, None
    sentinel_mode = None
    while True:
        query = urlencode(dict(maxSize=200, offset=offset, orderBy="id", order="asc",
                               select=fields, **(filters or {})))
        route = f"{entity}?{query}"
        try:
            response = api.request("GET", route)
        except APIError as exc:
            exc.add_note(f"Request: GET {route}")
            raise
        total, rows = response.get("total"), response.get("list")
        page = (f"GET {route}, total={total if type(total) is int else type(total).__name__}, "
                f"list={len(rows) if isinstance(rows, list) else type(rows).__name__}")
        if (type(total) is not int or not -2 <= total < 100_000
                or not isinstance(rows, list) or len(rows) > 200):
            raise CollectionValidationError(f"invalid_crm_page: {page}")
        if sentinel_mode is not None and sentinel_mode != (total < 0):
            raise CollectionValidationError(f"crm_page_total_mode_changed: {page}")
        sentinel_mode = total < 0
        next_offset = offset + len(rows)
        if (next_offset >= 100_000
                or expected_total is not None and total != expected_total
                or total >= 0 and (next_offset > total or not rows and offset < total)
                or total == -1 and not rows):
            raise CollectionValidationError(f"incomplete_crm_pages: {page}, expected_total={expected_total}")
        for row in rows:
            identifier = row.get("id") if isinstance(row, dict) else None
            if not isinstance(identifier, str) or not SAFE_ID.fullmatch(identifier) or identifier in seen:
                raise CollectionValidationError(f"invalid_or_duplicate_crm_id: {page}")
            seen.add(identifier)
        records.extend(rows)
        if total == -2 or next_offset == total:
            return records
        expected_total = total if total >= 0 else None
        offset = next_offset


def recipient(email):
    return str(email.get("to") or "").strip().casefold()


def queue_status(api, state):
    observed = read_rows(api, "Email", "id,status,dateSent,sendAt")
    path = state / "mailing.json"
    local = json.loads(path.read_text())
    if not isinstance(local, dict):
        raise CollectionValidationError("invalid_queue_journal: expected a JSON object")
    now = datetime.now(UTC)
    counts = Counter()
    remote = {item["id"]: item for item in observed}
    for eid, row in local.items():
        email = remote.get(eid, {})
        try:
            if not {"dateSent", "sendAt"} <= email.keys():
                outcome = "unknown"
            elif email.get("status") == "Sent" and not email["sendAt"] and sent_time(email["dateSent"]) <= now:
                outcome = "sent"
            elif email.get("status") == "Draft" and email["dateSent"] in (None, ""):
                if email["sendAt"] in (None, ""):
                    outcome = "draft_without_slot"
                else:
                    outcome = "draft_future_slot" if sent_time(email["sendAt"]) > now else "draft_slot_due"
            else:
                outcome = "unknown"
        except ValueError:
            outcome = "unknown"
        counts[outcome] += 1
        if row.get("status") == "SCHEDULED":
            if outcome != "draft_future_slot":
                counts["local_scheduled_without_confirmed_future_slot"] += 1
            elif row.get("slot"):
                try:
                    same_slot = sent_time(row["slot"]) == sent_time(email["sendAt"])
                except ValueError:
                    same_slot = False
                if not same_slot:
                    counts["local_scheduled_slot_differs"] += 1
    return {"checked_at": now.astimezone(MOSCOW).isoformat(), "journal_rows": len(local),
            "crm_email_rows_visible": len(observed), "counts": dict(counts)}


def age_band(sent, now):
    elapsed = calendar_age(sent, now)
    if elapsed < 5:
        return "under_5_calendar_days"
    if elapsed < 15:
        return "5_to_14_calendar_days"
    return "from_15_calendar_days"


def reviewed_row(row, email, sent, emails, tasks, accounts, now, *, live_inbound=False):
    """Match the reconciled P0.7 inputs to the current CRM identities and state."""
    raw = row["facts"]
    evidence = Evidence.model_validate(dict(
        raw, emails=[OriginalEmail.from_snapshot(item) for item in page_rows(row["email_pages"])],
        tasks=[{k: v for k, v in task.items() if k != "id"}
               for task in page_rows(row["task_pages"])],
        inbound=page_rows(row["inbound_pages"]), materials_validated=False))
    original = stage_email(evidence, Queue.PROPOSAL)
    aid = email["parentId"]
    if (original is None or original.id != email["id"] or original.status != "Sent"
            or original.date_sent != sent or evidence.organization_id != aid
            or evidence.recipient_email is None
            or evidence.recipient_email.casefold() != recipient(email)
            or not evidence.complete or not evidence.schema_verified
            or not fresh(evidence.checked_at, evidence.valid_until, now)):
        raise Blocked("review_binding_unconfirmed")
    for item in evidence.emails:
        live = emails.get(item.id, {})
        if (live.get("parentType") != "Account" or live.get("parentId") != aid
                or recipient(live) != recipient(email) or live.get("status") != item.status
                or "sendAt" not in live or "dateSent" not in live
                or (sent_time(live["dateSent"]) if live.get("dateSent") else None) != item.date_sent
                or (sent_time(live["sendAt"]) if live.get("sendAt") else None) != item.send_at):
            raise Blocked("review_email_changed")
    if {eid for eid in accounts.get(aid, ()) if not live_inbound or
            emails[eid].get("status") != "Archived"} != {item.id for item in evidence.emails} | {
        item.id for item in evidence.inbound if item.binding_verified and not live_inbound
    }:
        raise Blocked("review_email_history_changed")
    reviewed_tasks = page_rows(row["task_pages"])
    if {task["id"] for task in reviewed_tasks} != set(tasks):
        raise Blocked("review_task_history_changed")
    for task in reviewed_tasks:
        live = tasks[task["id"]]
        marker = MARKER.match(live.get("description") or "")
        if (not marker or marker[1] != email["id"] or task["result_field"] not in live
                or live.get("callResult") != task["call_result"]
                or live.get("cCallResult") != task["c_call_result"]
                or live.get("status") not in {"Not Started", "Completed", "Canceled"}
                or (live["status"] == "Not Started") != task["followup_active"]):
            raise Blocked("review_task_changed")
    for item in evidence.inbound if not live_inbound else ():
        if not item.binding_verified or emails.get(item.id, {}).get("status") != "Archived":
            raise Blocked("review_inbound_unconfirmed")
    return evidence


def crm_inbound(api, state, emails, review=None):
    from control_inbound import SNAPSHOT, classify_archive, stop_event
    from src.lexradar.espo_export import save

    events = {}
    archived = {eid: email for eid, email in emails.items() if email["status"] == "Archived"}
    holds = set()
    unmatched = []
    ledger = state / "crm-inbound-stops.json"
    saved = json.loads(ledger.read_text()) if ledger.exists() else {}
    previous = saved.get("stop_events", [])
    legacy = state / SNAPSHOT
    old = json.loads(legacy.read_text()) if legacy.exists() else {}
    origin = (old.get("target") or [None])[0]
    for event in [*old.get("stop_events", []), *previous]:
        if event.get("crm_url", origin) == api.base_url:
            events[event["account_id"], event["original_email_id"], event["recipient"], event["reason"]] = {
                **event, "crm_url": api.base_url}
    # The mailbox pass already read CRM-only details and recorded their stops.
    classified = {item["id"] for item in (review or {}).get("archive_items", ())}
    remaining = {eid: row for eid, row in archived.items() if eid not in classified}
    for item in classify_archive(api, remaining, (), emails):
        if event := stop_event(item):
            events[event["account_id"], event["original_email_id"], event["recipient"], event["reason"]] = {
                **event, "crm_url": api.base_url, "source": "crm_archive"}
        if item["kind"] in {"unknown", "historical"}:
            holds.update(item["scope_accounts"])
            unmatched.append(dict(email_id=item["id"], reason=item["reason"],
                                  account_ids=item["scope_accounts"]))
    # Preserve events for other CRM origins if this state directory is reused.
    retained = [event for event in previous if event["crm_url"] != api.base_url]
    current = retained + list(events.values())
    if current != previous:
        save(ledger, {"stop_events": current})
    return list(events.values()), holds, {
        "unmatched": unmatched,
        "archived": len(archived), "checked_at": datetime.now(UTC).isoformat(),
        "latest_imported_at": max((row["createdAt"] for row in archived.values() if row.get("createdAt")), default=None),
    }


def historical_recipients(state, bindings, missing):
    """Recover identity only. A pre-reimport export never proves a send."""
    path = state / "mailing-archive.json"
    if not missing or not path.exists():
        return {}
    archive = json.loads(path.read_text())
    matches = {}
    for journal in JOURNALS[0].parent.glob("crm-prepare-before-reimport-*.json"):
        for entry in json.loads(journal.read_text()).values():
            steps = entry.get("steps", {})
            eid = steps.get("email", {}).get("id")
            if eid not in missing or eid not in archive:
                continue
            row = archive[eid]
            address = str((entry.get("binding") or {}).get("email") or "").strip().casefold()
            if (row.get("id") == eid and row.get("status") == "HOLD" and row.get("recipient_verified") is True
                    and entry.get("account_id") == row.get("account_id") == bindings[eid]["account_id"]
                    and row.get("document_id") and row["document_id"] == steps.get("document", {}).get("id")
                    and ADDRESS.fullmatch(address)):
                matches.setdefault(eid, set()).add(address)
            else:
                matches.setdefault(eid, set()).add(None)
    return {eid: next(iter(values)) for eid, values in matches.items() if len(values) == 1 and None not in values}


def diagnose(api, bindings, warnings, state, batch, root, scratch, step, *, autonomous=False, mail=None, second_preview=False, guard=None, live_review=False, attestation=None, progress=None, crm_only=False, schedule=False, inbound_config=None, pending_draft=None, selected=None):
    started = datetime.now(UTC)
    step("read collection", "Email")
    email_fields = "id,status,dateSent,sendAt,parentType,parentId,to,attachmentsIds"
    if autonomous:
        email_fields += "," + EMAIL_FIELDS
    if live_review:
        email_fields += ",createdAt"
    emails = {email["id"]: email for email in read_rows(api, "Email", email_fields)}
    primary_scope_issues = Counter()
    missing = bindings.keys() - emails.keys()
    historical = historical_recipients(state, bindings, missing) if live_review else {}
    held_accounts, held_addresses = set(), set()
    for eid in sorted(missing):
        try:
            email = api.get("Email", eid)
        except Hold as exc:
            if isinstance(exc, APIError) and exc.temporary:
                raise
            if eid in historical and isinstance(exc, APIError) and str(exc).startswith("CRM HTTP 404:"):
                held_accounts.add(bindings[eid]["account_id"])
                held_addresses.add(historical[eid])
                primary_scope_issues["historical_email_local_hold"] += 1
                continue
            primary_scope_issues["exact_email_unavailable"] += 1
            continue
        if (email.get("parentType") != "Account" or email.get("parentId") != bindings[eid]["account_id"]
                or not {"status", "dateSent", "sendAt"} <= email.keys()):
            primary_scope_issues["exact_email_binding_or_fields_unverified"] += 1
            continue
        emails[eid] = email
    if schedule and (not crm_only or any("sendAt" not in email for email in emails.values())):
        raise Blocked("queue_snapshot_unconfirmed")
    inbound_summary, stop_events = {}, []
    initial_preview = live_review and second_preview and not guard
    if crm_only:
        if not (autonomous and live_review and second_preview):
            raise ValueError("invalid CRM repeat mode")
        from control_inbound import reconcile
        from control_second_touch import material_approvals

        review, inbound_summary = reconcile(api, state, emails, mail=mail, config=inbound_config, wait=True)
        stop_events, crm_holds, archive_summary = crm_inbound(api, state, emails, review)
        inbound_summary.pop("stop_events", None)  # crm_inbound also reads the freshly saved stop facts.
        inbound_summary.update(archive_summary)
        if review:
            crm_holds.update(aid for item in [*review["items"], *review["archive_items"]]
                             if item["kind"] == "unknown" for aid in item["scope_accounts"])
        batch = {**batch, "inbound_review": None, "approvals": material_approvals(batch, state)}
    if live_review and not crm_only:
        from control_inbound import reconcile
        from control_second_touch import material_approvals

        step("independent IMAP reconciliation", "LexRadarInboundWatermark")
        generated_review, inbound_summary = reconcile(api, state, emails, attestation=attestation, mail=mail)
        stop_events = inbound_summary.pop("stop_events", [])
        if guard and generated_review:
            for item in generated_review["items"]:
                if item.get("initial_history"):
                    item["kind"] = "unknown"
        batch = {**batch, "inbound_review": generated_review, "approvals": material_approvals(batch, state)}
    step("read schema", "Metadata")
    metadata = api.request("GET", "Metadata")
    task_fields = metadata["entityDefs"]["Task"]["fields"]
    if not isinstance(task_fields, dict):
        raise Blocked("invalid_task_metadata")
    result_fields = [field for field in ("callResult", "cCallResult") if field in task_fields]
    task_select = ",".join(["id,parentType,parentId,accountId,description,status", *result_fields])
    account_fields = metadata["entityDefs"]["Account"]["fields"]
    account_select = [field for field in ("status", "cStatus", "optOut", "doNotCall", "doNotEmail", "emailAddressIsOptedOut")
                      if field in account_fields]
    step("read collection", "Account")
    fields = ["id", *account_select]
    admission_accounts = {row["id"]: row for row in read_rows(
        api, "Account", ",".join(fields + (["name", "website"] if initial_preview else [])))}
    organizations = ({aid: {field: row[field] for field in fields if field in row}
                      for aid, row in admission_accounts.items()} if initial_preview else admission_accounts)
    permissions_path = state / "mailing-permissions.json"
    permissions = json.loads(permissions_path.read_text()) if permissions_path.exists() else {}
    if not isinstance(permissions, dict):
        raise Blocked("invalid_permissions")
    step("read collection", "Task")
    tasks_by_account = {}
    for task in read_rows(api, "Task", task_select):
        aid = task.get("parentId") if task.get("parentType") == "Account" else task.get("accountId")
        tasks_by_account.setdefault(aid, {})[task["id"]] = task
    now = datetime.now(UTC)
    inbound_coverage = None
    message_ids = Counter(email.get("messageId") for email in emails.values())
    inbound_review = batch.get("inbound_review") if autonomous else None
    inbound_items = verified_items(inbound_review, emails, message_ids)
    scoped_holds = set()
    if live_review and inbound_review:
        scoped_holds = {aid for item in [*inbound_review["items"], *inbound_review.get("archive_items", ())]
                        if item["kind"] == "unknown"
                        for aid in item["scope_accounts"]}
        inbound_items = [item for item in inbound_items if item["kind"] not in {"unknown", "unrelated", "historical", "service"}]
    native_replies = {}
    reviewed_inbound_ids = {item["id"] for item in inbound_items}
    for incoming in emails.values():
        reply_to = incoming.get("repliedId")
        if (autonomous and not live_review and reply_to and incoming.get("status") == "Archived"
                and incoming["id"] not in reviewed_inbound_ids and incoming.get("isAutoReply") is False):
            native_replies.setdefault(reply_to, []).append(incoming)
    sent_by_message = {item["messageId"]: item for item in emails.values()
                       if item.get("messageId") and message_ids[item["messageId"]] == 1
                       and item.get("status") == "Sent"}
    if inbound_review:
        step("verify mailbox coverage", "LexRadarInboundWatermark")
        try:
            watermark = api.request("GET", "LexRadarInboundWatermark")
            now = datetime.now(UTC)
            inbound_coverage = coverage(inbound_review, watermark, emails, inbound_items, now, live_scoped=live_review,
                                        allow_initial=initial_preview)
        except (Hold, Blocked):
            pass
    accounts = {}
    for email in emails.values():
        if email.get("parentType") == "Account":
            accounts.setdefault(email.get("parentId"), []).append(email["id"])

    step("index evidence")
    reviews, duplicate_reviews = {}, set()
    for row in batch.get("rows", []):
        eid = row["facts"]["selected_email_id"]
        if eid in reviews:
            duplicate_reviews.add(eid)
        reviews[eid] = row
    technical = []
    step("reconcile queue snapshot")
    needs_queue = not second_preview and (not guard or guard["phase"] == "slot")
    settings, slots = (queue_snapshot(batch, scratch, now, autonomous=autonomous)
                       if needs_queue else (None, None))
    if settings is not None:
        step("parse schedule", "Email")
        future = {eid: sent_time(email["sendAt"]) for eid, email in emails.items() if email.get("sendAt")}
        future = {eid: slot for eid, slot in future.items() if slot > now}
        step("reconcile queue snapshot")
        declared = {item["id"]: sent_time(item["sendAt"]) for item in page_rows(batch["queue"]["pages"])}
        if (declared != future or batch["queue"]["settings"] != load_settings(state / SETTINGS_PATH.name)
                or any("sendAt" not in item for item in emails.values())
                or now - started > MAX_AGE or warnings):
            settings, slots = None, None
    step("initialize temporary store")
    store = None
    if not crm_only:
        store = ReservationStore(scratch / "live-diagnostic.sqlite", clock=lambda: now)
        store.initialize()
    counts = dict.fromkeys((
        "primary_sent", "primary_unverified", "contacts", "under_5_calendar_days",
        "5_to_14_calendar_days", "from_15_calendar_days",
        "replies_confirmed", "refusals_confirmed", "non_deliveries_confirmed",
        "outcomes_unverified", "permission_unconfirmed", "potential_second_touch",
        "second_touch_before_documents", "second_touch_materials_ready", "second_touch_admitted",
        "second_sent", "third_sent",
    ), 0)
    holds, exclusions, calls, delivery_counts = Counter(), Counter(), Counter(), Counter()
    inbound_counts = Counter()
    account_statuses = {field: Counter() for field in account_select}
    saved_permission_counts, review_issues = Counter(), Counter()
    due = 0
    decisions, operator_actions = [], []
    repeat_occupied = {}
    step("reconcile primary emails", "Email")
    sent_rows = []
    for eid, binding in bindings.items():
        email = emails.get(eid)
        if email is None:
            continue
        if email.get("status") in {"Draft", "Sending", "Failed", "Archived"}:
            continue
        try:
            sent = sent_time(email.get("dateSent"))
            if (email.get("status") != "Sent" or email.get("sendAt") or sent > now
                    or email.get("parentType") != "Account" or email.get("parentId") != binding["account_id"]):
                raise ValueError
        except ValueError:
            primary_scope_issues["email_status_date_slot_or_account_unverified"] += 1
            continue
        sent_rows.append((sent, eid, email))
    counts["primary_sent"] = len(sent_rows)
    counts["primary_unverified"] = sum(value for key, value in primary_scope_issues.items()
                                       if key != "historical_email_local_hold")
    if counts["primary_unverified"]:
        settings, slots = None, None
    org_counts = Counter(email["parentId"] for _, _, email in sent_rows)
    address_counts = Counter(recipient(email) for _, _, email in sent_rows)
    sent_rows.sort(reverse=True)
    prepared = {}
    transfer_history = {}
    if crm_only:
        path = state / "second-touch-transfer.json"
        transfer_history = json.loads(path.read_text()) if path.exists() else {}
        if not isinstance(transfer_history, dict):
            raise Blocked("repeat_transfer_history_invalid")
        # The manual export holds the transfer lock and has yet to attempt Email POST.
        if pending_draft is not None:
            entry = transfer_history.get(pending_draft, {})
            if entry.get("target", {}).get("manual_draft") is True and "email" not in entry["steps"]:
                del transfer_history[pending_draft]
    dossier_index = None
    internal_diagnostics = {}
    if initial_preview or live_review and guard:
        from control_dossiers import DossierIndex
        from control_second_touch import DOSSIER_REPORT, OPERATOR_APPROVALS

        operator_approvals = mail_health.read(state / OPERATOR_APPROVALS)
        dossier_index = DossierIndex(state)
        internal_diagnostics = mail_health.read(state / DOSSIER_REPORT).get("rows", {})
    def repeat_history(email):
        aid, eid = email["parentId"], email["id"]
        stage, history = Queue.LEGAL_RED_TEAM, []
        last_sent = sent_time(email["dateSent"])
        for touch in (Queue.LEGAL_RED_TEAM, Queue.FINAL_OFFER):
            entry = transfer_history.get(key_for(aid, eid, touch))
            if entry is None:
                break
            steps = entry["steps"]
            repeat_id = steps.get("email", {}).get("id")
            record = emails.get(repeat_id, {})
            copies = {step.get("id") for name, step in steps.items() if name.endswith("_email_attachment")}
            if (entry.get("status") != "DRAFT_VERIFIED"
                    or entry.get("target", {}).get("url") != api.base_url
                    or not record or record["id"] == eid or record.get("parentType") != "Account"
                    or record.get("parentId") != aid or recipient(record) != recipient(email)
                    or record.get("from") != SENDER or not copies or None in copies
                    or set(record.get("attachmentsIds") or ()) != copies):
                raise Blocked("repeat_transfer_history_unconfirmed")
            history.append((record, touch))
            if record["status"] != "Sent":
                break
            actual = sent_time(record.get("dateSent"))
            if not last_sent < actual <= now or record.get("sendAt"):
                raise Blocked("repeat_send_date_unconfirmed")
            last_sent = actual
            stage = Queue.FINAL_OFFER
        if key_for(aid, eid, Queue.FINAL_OFFER) in transfer_history and len(history) != 2:
            raise Blocked("third_without_second_sent")
        return stage, history

    if selected is not None and not (crm_only and initial_preview and selected):
        raise Blocked("invalid_preview_selection")
    if initial_preview:
        from control_second_touch import RENDERED, document_account_verified, prepare_admission

        rendered_index = mail_health.read(state / RENDERED)

        candidates = {}
        for sent, eid, email in sent_rows:
            candidates.setdefault((email["parentId"], recipient(email)), (sent, eid, email))
        eligible = [(sent, eid, email) for sent, eid, email in candidates.values()
                    if age_band(sent, now) != "under_5_calendar_days" and (selected is None or eid in selected)]
        if progress:
            progress(0, len(eligible))
        documents = {}
        ids = sorted({bindings[eid]["document_id"] for _, eid, _ in eligible
                      if isinstance(bindings[eid].get("document_id"), str)
                      and SAFE_ID.fullmatch(bindings[eid]["document_id"])})
        step("read proposal documents", "Document")
        for index in range(0, len(ids), 50):
            page_ids = ids[index:index + 50]
            filters = {"where[0][type]": "in", "where[0][attribute]": "id",
                       **{f"where[0][value][{i}]": eid for i, eid in enumerate(page_ids)}}
            page = read_rows(api, "Document", "id,fileId", filters=filters)
            if any(row["id"] not in page_ids for row in page):
                raise Blocked("inexact_document_batch")
            documents.update((row["id"], row) for row in page)

        @lru_cache(maxsize=None)
        def verify_account(document_id, account_id):
            return document_account_verified(api, document_id, account_id)

        get_file = lru_cache(maxsize=16)(api.file)

        def prepare(sent, eid, email):
            try:
                return prepare_admission(api, state, root, reviews.get(eid), bindings[eid],
                                         email, sent, recipient(email), None,
                                         snapshots=(admission_accounts, documents), rendered_index=rendered_index,
                                         verify_account=verify_account, get_file=get_file,
                                         dossier_index=dossier_index, internal_diagnostics=internal_diagnostics,
                                         stage=repeat_history(email)[0] if crm_only else None, crm_only=crm_only)
            except (Blocked, Hold, OSError, ValueError, TypeError, KeyError) as exc:
                return str(exc) if isinstance(exc, Blocked) else "crm_or_material_details_unverified"

        # The full Account relation and the two binary resources have record-specific GET routes.
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = {pool.submit(prepare, sent, eid, email): eid for sent, eid, email in eligible}
            pending = set(futures)
            while pending:
                finished, pending = wait(pending, timeout=2, return_when=FIRST_COMPLETED)
                for future in finished:
                    prepared[futures[future]] = future.result()
                if progress:
                    progress(len(prepared), len(eligible))
    if crm_only:
        from control_second_touch import RENDERED, automatic_second_touch, second_touch_technical_status

        rendered = mail_health.read(state / RENDERED)
    contacts = set()
    for sent, eid, email in sent_rows:
        if guard and eid != guard["original_email_id"]:
            continue
        step("reconcile contacts")
        aid, address = email["parentId"], recipient(email)
        key = (aid, address)
        if key in contacts:
            continue
        contacts.add(key)
        band = age_band(sent, now)
        counts[band] += 1

        tasks = tasks_by_account.get(aid, {})
        evidence = None
        review_error = None
        automatic_review = False
        technical_status = {}
        row = reviews.get(eid)
        history = []
        if crm_only:
            try:
                _, history = repeat_history(email)
                if schedule:
                    for record, stage in history:
                        if record.get("sendAt"):
                            repeat_occupied[record["id"]] = dict(stage=stage, slot=record["sendAt"])
            except (Blocked, KeyError, TypeError, ValueError) as exc:
                review_error = str(exc) if isinstance(exc, Blocked) else "repeat_transfer_history_unconfirmed"
        if selected is not None and eid not in selected:
            continue
        if live_review and not review_error and (second_preview and band != "under_5_calendar_days" or guard):
            from control_second_touch import prepare_admission

            try:
                from control_second_touch import prepared_row

                if initial_preview:
                    package = prepared[eid]
                    if isinstance(package, str):
                        raise Blocked(package)
                else:
                    package = prepare_admission(api, state, root, row, bindings[eid], email, sent,
                                                address, guard, dossier_index=dossier_index,
                                                internal_diagnostics=internal_diagnostics, crm_only=crm_only)
                technical.append(package)
                automatic_review = crm_only and automatic_second_touch(package)
                approvals = operator_approvals.get(eid, {})
            except (Blocked, Hold, OSError, ValueError, TypeError, KeyError) as exc:
                review_error = str(exc) if isinstance(exc, Blocked) else "crm_or_material_details_unverified"
                technical.append(dict(email_id=eid, account_id=aid, recipient=address, reason=review_error))
            else:
                if not crm_only and not inbound_coverage:
                    review_error = inbound_summary.get("reason") or "inbound_coverage_stale_or_unconfirmed"
                elif dossier_index is not None and package["dossier_status"] != "matched":
                    review_error = package["dossier_status"]
                elif package["missing_attachments"]:
                    internal = package.get("internal_review") or {}
                    if "stress_test_pdf" in package["missing_attachments"] and dossier_index is not None:
                        review_error = ("stress_test_render_failed" if
                                        "html_pdf_render_failed" in internal.get("blockers", ())
                                        else "stress_test_not_generated")
                    else:
                        review_error = ("saved_dossier_missing" if not package["materials"].get("dossier")
                                        else "missing_attachments: " + ", ".join(package["missing_attachments"]))
                try:
                    if automatic_review and review_error:
                        technical_status = dict(technical_ready=False, technical_reason=review_error)
                    elif automatic_review:
                        attachment_date = guard["slot"] if guard and guard["phase"] == "slot" else now
                        technical_status = second_touch_technical_status(
                            state, package, sent, batch["approvals"], rendered.get(eid, {}), now,
                            attachment_date=attachment_date)
                        review_error = technical_status.get("technical_reason")
                    elif not review_error and package["stage"] not in approvals:
                        review_error = "individual_stage_review_unconfirmed"
                    if not review_error:
                        row = prepared_row(package, row, approvals, email, emails, tasks, result_fields,
                                           now, state, guard, history=history if crm_only else None)
                except (Blocked, OSError, KeyError, TypeError, ValueError) as exc:
                    review_error = str(exc) if isinstance(exc, Blocked) else "review_snapshot_invalid"
        if row and eid not in duplicate_reviews and now - started <= MAX_AGE:
            try:
                evidence = reviewed_row(row, email, sent, emails, tasks, accounts, now, live_inbound=autonomous)
            except (Blocked, ValueError, TypeError, KeyError, AttributeError) as exc:
                if not crm_only or not review_error:
                    review_error = str(exc) if isinstance(exc, Blocked) else "review_snapshot_invalid"
                review_issues["review_not_reconciled"] += 1

        step("check call outcomes", "Task")
        interested, call_conflict = False, False
        for task in tasks.values():
            marker = MARKER.match(task.get("description") or "")
            if not marker or marker[1] != eid or task.get("accountId") not in (None, "", aid):
                continue
            current, legacy = task.get("cCallResult"), task.get("callResult")
            if current and legacy and current != legacy:
                call_conflict = True
                calls["conflicting_results"] += 1
            else:
                value = current if "cCallResult" in result_fields else legacy
                interested |= value == "Заинтересовались"
                calls[{"Заинтересовались": "interested", "Не звонили": "not_called",
                       None: "missing", "": "empty"}.get(value, "other_recorded_result")] += 1
        organization = organizations.get(aid, {})
        for field in account_select:
            value = organization.get(field)
            options = account_fields[field].get("options", ())
            label = str(value) if type(value) is bool or value in options else (
                "missing" if value is None else "other")
            account_statuses[field][label] += 1
        step("check local actions")
        refused = bool(isinstance(permissions.get(eid), dict)
                       and permissions[eid].get("refused") is True)
        local_block = False
        try:
            check_local_call_action(state, eid, aid)
        except ValueError as exc:
            local_block = True
            refused |= "сохранён отказ от контактов" in str(exc)

        inbound = evidence.inbound if evidence else ()
        inbound_reason, inbound_checked = None, None
        related = [email]
        if autonomous and not crm_only:
            if evidence:
                related.extend(emails[item.id] for item in evidence.emails
                               if item.id != eid and item.status == "Sent")
            if all(MESSAGE_ID.fullmatch(item.get("messageId") or "")
                   and message_ids[item["messageId"]] == 1 for item in related):
                originals = [dict(id=item["id"], message_id=item["messageId"], account_id=aid, recipient=address)
                             for item in related]
                inbound_reason = disposition(inbound_items, originals, emails, sent_by_message)
                if inbound_reason is None and aid in scoped_holds:
                    inbound_reason = "inbound_classification_unconfirmed"
                if inbound_reason not in {"refusal", "dsn_permanent"} and any(
                        recipient({"to": item.get("from")}) == address
                        and (not item.get("parentId") or item.get("parentType") == "Account"
                             and item["parentId"] == aid)
                        for original in related for item in native_replies.get(original["id"], ())):
                    inbound_reason = "human_reply"
                if inbound_coverage and (inbound_coverage[0] <= sent or
                                         initial_preview and inbound_review.get("initial_confirmed")):
                    inbound_checked = inbound_coverage[1]
        if crm_only:
            related.extend(record for record, _ in history if record["status"] == "Sent")
            if inbound_summary["status"] == "OK":
                inbound_checked = sent_time(inbound_summary["last_success"])
                if not timedelta(0) <= now - inbound_checked <= FRESH:
                    inbound_checked = None
            if aid in crm_holds:
                inbound_reason = "inbound_classification_unconfirmed"
        related_ids = {row["id"] for row in related}
        local_stops = {event["reason"] for event in stop_events
                       if (event["recipient"] == address and event["reason"] in {"dsn_permanent", "dsn_temporary"})
                       or (event["account_id"] == aid and (event["original_email_id"] in related_ids
                           or crm_only and (event["reason"] == "refusal" or event["recipient"] == address)))}
        inbound_reason = next((reason for reason in ("refusal", "dsn_permanent", "human_reply", "dsn_temporary")
                               if reason == inbound_reason or reason in local_stops), inbound_reason)
        classified = {item.id for item in inbound if item.kind != "unknown"}
        archived = {item for item in accounts.get(aid, ()) if emails[item].get("status") == "Archived"}
        inbound_counts["account_archived_unclassified"] += len(archived - classified)
        for item in inbound:
            inbound_counts[item.kind] += 1
        replied = bool(evidence and evidence.replied) or any(x.kind == "human_reply" for x in inbound) or inbound_reason == "human_reply"
        refused |= bool(evidence and evidence.refused) or any(x.kind == "refusal" for x in inbound) or inbound_reason == "refusal"
        dsn = inbound_reason in {"dsn_permanent", "dsn_temporary"} or bool(evidence and evidence.undeliverable) or bool(evidence and evidence.dsn_bound
              and evidence.delivery in {"invalid", "temporary", "permanent", "policy"}
              and any(x.kind == "dsn" for x in inbound))
        counts["replies_confirmed"] += replied
        counts["refusals_confirmed"] += refused
        counts["non_deliveries_confirmed"] += dsn
        if dsn:
            delivery = (inbound_reason.removeprefix("dsn_") if inbound_reason in {"dsn_permanent", "dsn_temporary"}
                        else evidence.delivery if evidence and evidence.dsn_bound else "unclassified")
            delivery_counts[{"invalid": "permanent", "permanent": "permanent", "temporary": "temporary",
                             "policy": "policy"}.get(delivery, "unclassified")] += 1
        counts["outcomes_unverified"] += not evidence or any(
            getattr(evidence, flag) is None for flag in ("replied", "refused", "undeliverable")
        ) or evidence.delivery == "unknown" or any(x.kind == "unknown" for x in inbound)
        permission = bool(evidence and evidence.recipient_bound is True
                          and evidence.new_address_pending is False
                          and contact_permission_reason(evidence) is None)
        counts["permission_unconfirmed"] += not permission

        if autonomous:
            reason, second = None, None
            if evidence:
                try:
                    second = stage_email(evidence, Queue.LEGAL_RED_TEAM)
                    third = stage_email(evidence, Queue.FINAL_OFFER)
                    if second and second.status == "Sent":
                        second_sent = actual_send(second, sent, now)
                        counts["second_sent"] += 1
                        if third and third.status == "Sent":
                            actual_send(third, second_sent, now)
                            counts["third_sent"] += 1
                except Blocked:
                    reason = "unconfirmed_repeat_history"
            stop_reason = next((name for name, active in (
                ("refusal", refused), ("dsn_permanent", inbound_reason == "dsn_permanent"),
                ("human_reply", replied), ("call_interested", interested),
                ("local_action_requires_review", local_block), ("conflicting_task_results", call_conflict),
                ("account_opt_out", any(organization.get(flag) is True for flag in
                ("optOut", "doNotEmail", "emailAddressIsOptedOut"))),
            ) if active), None)
            if stop_reason:
                reason = stop_reason
                if reason in {"refusal", "dsn_permanent", "human_reply"}:
                    operator_actions.append(dict(account_id=aid, email_id=eid, reason=reason,
                        disposition="operator_handoff" if reason == "human_reply" else "stop_mailing"))
            elif aid in held_accounts or address in held_addresses:
                reason = "historical_email_local_hold"
            elif org_counts[aid] > 1 or address_counts[address] > 1:
                reason = "conflicting_batch_identity"
            elif inbound_reason:
                reason = inbound_reason
            elif crm_only and history and history[-1][0]["status"] != "Sent" and not guard:
                reason = "repeat_email_exists"
            elif automatic_review and not inbound_checked:
                reason = inbound_summary.get("reason") or "inbound_coverage_stale_or_unconfirmed"
            elif automatic_review and (warnings or counts["primary_unverified"]):
                reason = "primary_scope_unverified"
            elif live_review and review_error:
                reason = review_error
            elif not evidence or not organization or not ADDRESS.fullmatch(address):
                reason = "review_not_reconciled"
                if second_preview:
                    reason = (review_error or ("duplicate_review_rows" if eid in duplicate_reviews else
                              "review_missing_or_stale")) if not evidence else (
                              "account_not_visible" if not organization else "invalid_address")
            elif not inbound_checked:
                reason = (inbound_summary["reason"] if crm_only and inbound_summary["status"] != "OK"
                          else "inbound_coverage_stale_or_unconfirmed")
            elif live_review and not automatic_review and not isinstance(row.get("individual_admission"), dict):
                reason = "individual_stage_review_unconfirmed"
            elif mail_health.status(mail or {}, "imap", now) != "OK":
                reason = "imap_not_fresh_ok"
            elif mail_health.status(mail or {}, "smtp", now) != "OK":
                reason = "smtp_not_fresh_ok"
            if evidence and not reason:
                original_material = row.get("materials", {}).get("sent_proposal") or {}
                binding = bindings[eid]
                if original_material and (
                        original_material.get("attachment_id") not in (email.get("attachmentsIds") or [])
                        or original_material.get("document_id") != binding.get("document_id")):
                    reason = "original_attachment_binding_unconfirmed"
            if guard and not reason and (warnings or counts["primary_unverified"]):
                reason = "primary_scope_unverified"
            if guard and not reason:
                known = {item.id for item in evidence.emails}
                if guard["phase"] == "slot" and not crm_only and settings is None:
                    reason = "queue_snapshot_unconfirmed"
                elif any(other["id"] not in known and recipient(other) == address
                         and other.get("status") in {"Draft", "Sending", "Sent"}
                         for other in emails.values()):
                    reason = "duplicate_recipient_history"
            if second_preview:
                if not crm_only and (band == "under_5_calendar_days" or (second and second.status == "Sent"
                                                        and reason != "unconfirmed_repeat_history")):
                    continue
                if not reason and (warnings or counts["primary_unverified"]):
                    reason = "primary_scope_unverified"
                known = ({eid, *(record["id"] for record, _ in history)} if crm_only else {eid})
                if not reason and any(other["id"] not in known
                                      and recipient(other) == address
                                      and (other.get("status") in {"Draft", "Sending", "Sent"}
                                           or crm_only and other.get("status") == "Failed")
                                      for other in emails.values()):
                    reason = "duplicate_recipient_history"
            if (crm_only and band == "under_5_calendar_days" and not stop_reason and not inbound_reason
                    and reason in {None, "review_missing_or_stale", "review_not_reconciled"}):
                reason = "before_five_calendar_days"
            if crm_only and not stop_reason and not inbound_reason and history and all(
                    touch["status"] == "Sent" for touch, _ in history) and len(history) == 2:
                from src.lexradar.contact_materials import coupon_expiry

                third_sent = sent_time(history[-1][0]["dateSent"])
                coupon = transfer_history.get(key_for(aid, eid, Queue.FINAL_OFFER), {}).get("coupon_artifact")
                mismatch = coupon and coupon["send_date"] != third_sent.astimezone(MOSCOW).date().isoformat()
                decision = {"status": "COMPLETED",
                            "reason": "third_coupon_send_date_mismatch" if mismatch else "third_sent",
                            "coupon_expiry_moscow": coupon_expiry(third_sent).isoformat()}
            elif reason:
                decision = {"status": "HOLD", "reason": reason}
            else:
                verified_row = {**row, "facts": {**row["facts"],
                    "inbound_coverage_verified": True, "inbound_checked_at": inbound_checked,
                }}
                decision = plan(verified_row, batch, root, settings, slots, store, now, autonomous=True,
                                draft_only=second_preview, guard=guard, repeat_preview=crm_only,
                                industry_state=state if crm_only else None)
                if decision["status"] in {"READY", "PLAN"}:
                    from control_second_touch import complete_preview, verify_original_attachment

                    try:
                        account = api.get("Account", aid)
                        if account.get("id") != aid or account.get("deleted"):
                            raise Blocked("account_not_visible")
                        try:
                            Mailing(state).check_refusal(account, {"account_id": aid, "email": address})
                        except ValueError:
                            raise Blocked("account_opt_out_or_invalid_address") from None
                        if automatic_review or decision.get("admission_basis") or decision["stage"] == Queue.FINAL_OFFER:
                            from src.lexradar.legal_red_team import host

                            variables = row["materials"]["variables"]
                            if (account.get("name") != variables["organization_name"]
                                    or not host(variables["site_url"])
                                    or host(account.get("website")) != host(variables["site_url"])):
                                raise Blocked("materials_account_identity_unconfirmed")
                            verify_original_attachment(api, row["materials"]["sent_proposal"],
                                                       bindings[eid], email, aid)
                        if guard:
                            expected = {}
                            if crm_only or decision["stage"] == Queue.LEGAL_RED_TEAM:
                                package = complete_preview(api, row, root, decision, bindings[eid],
                                                           email, evidence, organization,
                                                           state=state if crm_only else None)
                                expected = {"name": package["subject"], "body": package["body"]}
                                if crm_only and decision["stage"] == Queue.FINAL_OFFER:
                                    entry = transfer_history.get(decision["key"], {})
                                    coupon = entry.get("coupon_artifact")
                                    if not coupon or entry.get("coupon_binding") != package["coupon_binding"]:
                                        raise Blocked("third_coupon_send_date_unconfirmed")
                                    decision["attachments"] = [*package["attachments"], coupon]
                                    decision["coupon_package"] = package
                            else:
                                from src.lexradar.contact_materials import artifact, render_template

                                materials = row["materials"]
                                expected["body"] = render_template(
                                    artifact(root, materials["final_offer_letter"], "template").decode(),
                                    materials["variables"],
                                )
                            verified_draft = verify_guard_draft(
                                api, emails, state, guard, decision, aid, address, now, expected, crm_only=crm_only,
                            )
                            if crm_only:
                                latest = read_rows(api, "Email", email_fields)
                                if {item["id"]: item for item in latest} != emails:
                                    raise Blocked("crm_email_inventory_changed_during_claim")
                            else:
                                latest_watermark = api.request("GET", "LexRadarInboundWatermark")
                                coverage(inbound_review, latest_watermark, emails, inbound_items, datetime.now(UTC),
                                         live_scoped=live_review)
                            if api.get("Account", aid) != account:
                                raise Blocked("guard_account_changed_after_recheck")
                            try:
                                check_local_call_action(state, eid, aid)
                            except ValueError:
                                raise Blocked("local_action_requires_review") from None
                            if api.get("Email", guard["draft_id"]) != verified_draft:
                                raise Blocked("guard_draft_changed_after_recheck")
                        if second_preview and not guard:
                            decision.update(complete_preview(api, row, root, decision, bindings[eid],
                                                             email, evidence, organization,
                                                             state=state if crm_only else None))
                        expiry = sent_time(decision["evidence_valid_until"])
                        if crm_only:
                            expiry = min(expiry, inbound_checked + FRESH)
                            decision["evidence_valid_until"] = expiry.isoformat()
                        if guard and guard["phase"] == "slot" and not crm_only:
                            expiry = min(expiry, sent_time(batch["queue"]["checked_at"]) + MAX_AGE,
                                         sent_time(batch["queue"]["valid_until"]))
                        if crm_only and any(mail_health.status(mail or {}, protocol, datetime.now(UTC)) != "OK"
                                            for protocol in ("imap", "smtp")):
                            raise Blocked("mail_health_stale_during_reconciliation")
                        if datetime.now(UTC) > expiry:
                            raise Blocked("evidence_expired_during_reconciliation")
                    except (Blocked, Hold, OSError, ValueError, TypeError, KeyError) as exc:
                        decision.update(status="HOLD", materials_ready=False,
                                        reason=str(exc) if isinstance(exc, Blocked)
                                        else "crm_or_material_details_unverified")
                decision.pop("reservation", None)
                decision.pop("cancel_intents", None)
            if second_preview or guard:
                decision.update(candidate=True, email_id=eid, account_id=aid,
                                age_days=calendar_age(sent, now))
                if second_preview and decision["status"] != "READY":
                    decision["recipient"] = address
            if live_review and not crm_only and decision["status"] in {"READY", "PLAN"} and not guard:
                try:
                    latest = api.request("GET", "LexRadarInboundWatermark")
                    coverage(inbound_review, latest, emails, inbound_items, datetime.now(UTC),
                                     live_scoped=live_review, allow_initial=initial_preview)
                except (Blocked, Hold):
                    decision = {key: decision[key] for key in ("email_id", "account_id", "age_days", "candidate")}
                    decision.update(status="HOLD", reason="inbound_coverage_changed_during_preview")
            decision["verdict"] = "GO" if decision["status"] in {"READY", "PLAN"} else "HOLD"
            if decision["reason"] in {"refusal", "dsn_permanent", "human_reply", "replied", "refused",
                                      "account_opt_out", "account_opt_out_or_invalid_address",
                                      "invalid_address", "undeliverable"}:
                action = "operator_handoff" if decision["reason"] in {"human_reply", "replied"} else "stop_mailing"
                decision["disposition"] = action
                if not stop_reason:
                    operator_actions.append(dict(account_id=aid, email_id=eid, reason=decision["reason"],
                                                 disposition=action))
            if crm_only:
                decision.update(technical_status)
                decision["organization"] = admission_accounts.get(aid, {}).get("name")
                decision["website"] = admission_accounts.get(aid, {}).get("website") or bindings[eid].get("site_url")
                decision["last_sent"] = 1 + sum(record["status"] == "Sent" for record, _ in history)
                decision["business_state"] = ("STOP" if decision.get("disposition") or reason in {
                    "call_interested", "account_opt_out", "refusal", "human_reply", "dsn_permanent"} else
                    f"sent_{decision['last_sent']}" if decision["status"] in {"READY", "COMPLETED", "WAIT"}
                    or decision["reason"] == "before_five_calendar_days" else "HOLD")
                latest_email = history[-1][0] if history else email
                decision["crm_status"] = latest_email["status"]
                decision["crm_send_at"] = latest_email.get("sendAt")
                decision["original_sent_at"] = sent.isoformat()
                if history and history[0][0]["status"] == "Sent":
                    decision["second_sent_at"] = history[0][0].get("dateSent")
                if schedule or guard:
                    cancel = decision["business_state"] == "STOP" or decision["reason"] in EXCLUDE
                    if cancel and history and latest_email["status"] == "Draft" and latest_email.get("sendAt"):
                        decision["cancel_preview"] = dict(email_id=latest_email["id"],
                                                          send_at=latest_email["sendAt"])
            decisions.append(decision)
            continue

        if band == "under_5_calendar_days":
            continue
        due += 1
        saved = permissions.get(eid)
        saved_permission = (isinstance(saved, dict) and saved.get("advertising_send_authorized") is True
                            and saved.get("basis", "advertising_consent") == "advertising_consent"
                            and not saved.get("refused") and saved.get("account_id") == aid
                            and ADDRESS.fullmatch(address) and isinstance(saved.get("email"), str)
                            and saved["email"].strip().casefold() == address
                            and isinstance(saved.get("evidence_source"), str)
                            and bool(saved["evidence_source"].strip()))
        saved_permission_counts["matched" if saved_permission else "missing_or_unmatched"] += 1
        # The first matching reason makes the due-to-candidate reconciliation additive.
        conditions = (
            ("refusal", refused),
            ("human_reply", replied),
            ("call_interested", interested),
            ("non_delivery", dsn),
            ("local_action_requires_review", local_block),
            ("reviewed_stop", evidence and any(getattr(evidence, flag) is True for flag in
             ("prohibited", "consent_withdrawn", "negotiating", "contracted", "hold"))),
            ("later_touch_exists", evidence and any(item.queue != Queue.PROPOSAL for item in evidence.emails)),
            ("invalid_address", not ADDRESS.fullmatch(address)),
            ("duplicate_organization", org_counts[aid] > 1),
            ("duplicate_address", address_counts[address] > 1),
        )
        exclusion = next((reason for reason, active in conditions if active), None)
        if exclusion:
            exclusions[exclusion] += 1
            continue
        counts["potential_second_touch"] += 1
        if not permission:
            holds["permission_evidence_not_reconciled" if saved_permission else "permission_missing"] += 1
            continue
        if reason := contact_permission_reason(evidence, Queue.LEGAL_RED_TEAM):
            holds[reason] += 1
            continue
        if not organization:
            holds["account_not_visible"] += 1
            continue
        if organization.get("optOut") is True:
            holds["account_opt_out"] += 1
            continue
        if call_conflict:
            holds["conflicting_task_results"] += 1
            continue
        step("simulate second touch")
        decision = plan(row, batch, root, settings, slots, store, now)
        counts["second_touch_before_documents"] += bool(decision.get("candidate"))
        counts["second_touch_materials_ready"] += decision.get("materials_ready") is True
        counts["second_touch_admitted"] += decision["status"] == "PLAN"
        if decision["status"] != "PLAN":
            holds[decision["reason"]] += 1
    counts["contacts"] = len(contacts)
    occupied = occupied_repeat_slots(emails, state) if schedule else ()
    return dict(as_of_moscow=now.astimezone(MOSCOW).isoformat(), primary_bindings=len(bindings),
                binding_warnings=warnings,
                primary_scope_issues=dict(primary_scope_issues),
                primary_scope_verified=not warnings and not counts["primary_unverified"],
                crm_visibility="API-key ACL", task_result_fields=result_fields,
                counts=counts, due_by_age=due, exclusions=dict(exclusions), holds=dict(holds),
                review_issues=dict(review_issues), saved_permission_due=dict(saved_permission_counts), call_results=dict(calls),
                delivery_results=dict(delivery_counts), account_statuses=account_statuses,
                inbound_observations=dict(inbound_counts),
                **({"decisions": decisions, "operator_actions": operator_actions} if autonomous else {}),
                inbound_reconciliation=inbound_summary, technical_admission=technical,
                **({"occupied": occupied,
                    "repeat_occupied": list(repeat_occupied.values())}
                   if schedule else {}),
                crm_writes=0, emails_sent=0)


def occupied_repeat_slots(emails, state):
    occupied = {email["sendAt"] for email in emails.values() if email.get("sendAt")}
    for row in mailing_records(state).values():
        if row.get("schedule_intent"):
            occupied.add(row["schedule_intent"])
        occupied.update(pause["sendAt"] for pause in row.get("pause_history", []) if pause.get("sendAt"))
    return sorted(occupied)


def verify_guard_draft(api, emails, state, guard, decision, account_id, address, now, expected, *, crm_only=False):
    """Read-only gate. The future writer must call it inside its claim/slot interlock."""
    eid = guard["draft_id"]
    slot = guard["slot"]
    draft = api.get("Email", eid)
    schedule = slot if guard["phase"] == "claim" else None
    if ("sendAt" not in draft or "dateSent" not in draft or draft["dateSent"]
            or (sent_time(draft["sendAt"]) if draft["sendAt"] else None) != schedule
            or draft.get("id") != eid or draft_hash(draft) != guard["draft_sha256"]
            or guard["stage"] != decision["stage"]):
        raise Blocked("guard_draft_state_changed")
    body = draft.get("body")
    if isinstance(body, str):
        body = body.removeprefix(REPEAT_DRAFT_MARKER)
    Exporter.verify_email({**draft, "sendAt": None, "body": body}, {
        "status": "Draft", "parentType": "Account", "parentId": account_id,
        "from": SENDER, "to": address, **expected,
    })
    ids = draft.get("attachmentsIds") or []
    if len(ids) != len(decision["attachments"]) or len(set(ids)) != len(ids):
        raise Blocked("guard_attachment_bytes_changed")
    hashes = {aid: hashlib.sha256(api.file(aid)).hexdigest() for aid in ids}
    if sorted(hashes.values()) != sorted(item["sha256"] for item in decision["attachments"]):
        raise Blocked("guard_attachment_bytes_changed")
    if crm_only and guard["stage"] == Queue.FINAL_OFFER:
        names = draft.get("attachmentsNames") or {}
        if {names.get(aid): sha for aid, sha in hashes.items()} != {
                item["filename"]: item["sha256"] for item in decision["attachments"]}:
            raise Blocked("guard_attachment_bytes_changed")
    if guard["phase"] == "slot":
        if crm_only:
            from control_second_touch import repeat_slots

            used = {sent_time(value) for value in occupied_repeat_slots(emails, state)}
            valid = slot not in used and slot in repeat_slots(
                now, load_settings(state / SETTINGS_PATH.name), guard["stage"])
        else:
            used = [sent_time(item["sendAt"]) for item in emails.values() if item.get("sendAt")]
            valid = slot == sent_time(next_slot(now, used, state / SETTINGS_PATH.name))
        if not valid or slot <= datetime.now(UTC):
            raise Blocked("guard_slot_changed")
    elif slot > now:
        raise Blocked("guard_slot_not_due")
    return draft


def local_second_touch(state, now):
    """Report observed Sent records without assigning live GO from a saved journal."""
    result = []
    for eid, row in mailing_records(state).items():
        if row.get("status") != "SENT":
            continue
        try:
            sent = sent_time(row.get("dateSent"))
        except ValueError:
            sent = None
        if sent and sent <= now and calendar_age(sent, now) < 5:
            continue
        aid = row.get("account_id")
        try:
            check_local_call_action(state, eid, aid)
            reason = ("original_sent_time_unverified" if not sent or sent > now
                      else "live_crm_and_inbound_coverage_unverified")
        except ValueError as exc:
            reason = ("local_refusal" if "сохранён отказ от контактов" in str(exc)
                      else "local_action_requires_review")
        result.append(dict(email_id=eid, account_id=aid,
                           sent_at=sent.isoformat() if sent else None, verdict="HOLD", reason=reason))
    return sorted(result, key=lambda row: (row["sent_at"] or "", row["email_id"]), reverse=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", type=Path, help="P0.7 bundle with optional reconciled rows")
    parser.add_argument("--state-dir", type=Path, default=SETTINGS_PATH.parent)
    parser.add_argument("--debug", action="store_true", help="show failure stage and safe traceback on stderr")
    parser.add_argument("--queue-only", action="store_true", help="compare saved queue with current CRM Emails")
    parser.add_argument("--crm-origin", help="alternative HTTPS EspoCRM origin for staging")
    parser.add_argument("--export-journal", type=Path, action="append",
                        help="replace default export journals with explicitly selected journals")
    parser.add_argument("--guard", choices=("slot", "claim"), help="read-only recheck of a pinned Draft")
    parser.add_argument("--local-second-touch", action="store_true", help="journal-only candidate preview")
    args = parser.parse_args()
    if args.local_second_touch:
        print(json.dumps(local_second_touch(args.state_dir, datetime.now(UTC)), ensure_ascii=False, indent=2))
        return
    args.state_dir = args.state_dir.resolve()
    stage, collection, api = "read evidence", None, None

    def step(name, entity=None):
        nonlocal stage, collection
        stage, collection = name, entity

    try:
        from control_inbound import CONFIG
        from control_second_touch import https_crm_url

        config = mail_health.read(args.state_dir / CONFIG) if args.guard else {}
        live = bool(args.guard and (args.state_dir / CONFIG).exists())
        crm_url = config.get("crm_url") if live and not args.crm_origin else https_crm_url(args.crm_origin)
        if live and (not isinstance(crm_url, str) or not crm_url.startswith("https://")):
            raise Blocked("configure_inbound_first")
        if args.queue_only:
            step("check queue", "Email")
            api = API(base_url=crm_url)
            print(json.dumps(queue_status(api, args.state_dir), ensure_ascii=False, indent=2))
            return
        batch = json.loads(args.evidence.read_text(encoding="utf-8")) if args.evidence else {}
        if not isinstance(batch, dict) or not isinstance(batch.get("rows", []), list):
            raise ValueError("invalid evidence bundle")
        root = args.evidence.resolve().parent if args.evidence else None
        guard = None
        if args.guard:
            step("read guard")
            guard = dict(batch["guard"], phase=args.guard, slot=sent_time(batch["guard"]["slot"]))
            if (guard["stage"] not in (Queue.LEGAL_RED_TEAM, Queue.FINAL_OFFER)
                    or not all(SAFE_ID.fullmatch(guard[key]) for key in ("draft_id", "original_email_id"))
                    or not re.fullmatch(r"[a-f0-9]{64}", guard["draft_sha256"])):
                raise Blocked("invalid_guard_binding")
        step("read local bindings")
        journals = tuple(path.resolve() for path in (args.export_journal or JOURNALS))
        bindings, warnings = control_bindings(args.state_dir, journals, proposal_identity=live)
        step("initialize temporary directory")
        with TemporaryDirectory(prefix="lexradar-live-read-", dir="/tmp") as directory:
            step("initialize CRM client")
            api = API(base_url=crm_url)
            report = diagnose(api, bindings, warnings, args.state_dir, batch, root, Path(directory), step,
                              autonomous=bool(guard), guard=guard, live_review=live,
                              mail=mail_health.live_observations(api) if live else
                              mail_health.read(args.state_dir / "mail-health.json"))
            step("clean up temporary directory")
    except (Hold, Blocked, OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error) as exc:
        if args.debug:
            print(f"Stage: {stage}; CRM collection: {collection or '-'}", file=sys.stderr)
            # Exception messages, source lines and locals can contain CRM data.
            print("Traceback (most recent call last):", file=sys.stderr)
            for frame, line in traceback.walk_tb(exc.__traceback__):
                print(f"  {Path(frame.f_code.co_filename).name}:{line} in {frame.f_code.co_name}", file=sys.stderr)
            print(type(exc).__name__, file=sys.stderr)
            if isinstance(exc, CollectionValidationError):
                print(f"Validation: {exc}", file=sys.stderr)
            elif isinstance(exc, json.JSONDecodeError):
                print(f"Validation: invalid JSON at line {exc.lineno}, column {exc.colno}", file=sys.stderr)
            elif isinstance(exc, APIError) and api is not None and api.failures:
                failure = api.failures[-1]
                print(f"HTTP status: {failure['http_status'] or 'unavailable'}", file=sys.stderr)
                print(f"Underlying exception: {failure['exception']}", file=sys.stderr)
                if str(exc).startswith("CRM invalid JSON"):
                    print("Validation: expected a valid JSON object from CRM", file=sys.stderr)
                for note in getattr(exc, "__notes__", ()):
                    print(note, file=sys.stderr)
            elif exc.__context__ is not None:
                print(f"Underlying exception: {type(exc.__context__).__name__}", file=sys.stderr)
        if isinstance(exc, Hold):
            message = re.match(r"CRM (?:connection failed \([\w =]+\)|HTTP \d{3})", str(exc))
            parser.exit(2, f"Live read unavailable ({message[0] if message else 'CRM read failed'})\n")
        parser.exit(2, "Live read incomplete: invalid or unavailable input/CRM collection\n")
    if args.guard:
        if live:
            from control_second_touch import ADMISSION_REPORT
            from src.lexradar.espo_export import save

            # Guard packages are isolated from the all-candidate preview.
            save(args.state_dir / ("guard-" + ADMISSION_REPORT), {
                "checked_at": report["as_of_moscow"], "rows": report["technical_admission"],
                "root": str(root), "target": {"url": crm_url, "journals": [str(path) for path in journals]},
            })
        decisions = report["decisions"]
        result = decisions[0] if len(decisions) == 1 else {
            "verdict": "HOLD", "reason": "guard_original_sent_not_reconciled"}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["verdict"] == "GO" else 2
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    raise SystemExit(main())
