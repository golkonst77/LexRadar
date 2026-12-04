"""GET-only P0.7 diagnostics. Reports counts without addresses or CRM IDs."""

import argparse
import json
import re
import sqlite3
import sys
import traceback
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlencode

from control_followup import JOURNALS, check_local_call_action, control_bindings, sent_time
from control_mailing import SETTINGS_PATH, load_settings
from control_sales_dry_run import (
    MAX_AGE, SAFE_ID, fresh, page_rows, plan, queue_snapshot, stage_email,
)
from src.lexradar.contact_admission import MOSCOW, Queue, calendar_age
from src.lexradar.contact_crm_adapter import Evidence, OriginalEmail
from src.lexradar.contact_reservation import Blocked, ReservationStore
from src.lexradar.espo_export import ADDRESS, API, Hold

MARKER = re.compile(r"LexRadar followup Email/([A-Za-z0-9_-]+)(?:\r?\n|\Z)")


def read_rows(api, entity, fields):
    records, seen, offset, expected_total = [], set(), 0, None
    while True:
        query = urlencode(dict(maxSize=200, offset=offset, orderBy="id", order="asc",
                               select=fields))
        response = api.request("GET", f"{entity}?{query}")
        total, rows = response.get("total"), response.get("list")
        if (type(total) is not int or not -2 <= total < 100_000
                or not isinstance(rows, list) or len(rows) > 200):
            raise Blocked("invalid_crm_page")
        next_offset = offset + len(rows)
        if (next_offset >= 100_000
                or expected_total is not None and total != expected_total
                or total >= 0 and (next_offset > total or not rows and offset < total)
                or total == -1 and not rows):
            raise Blocked("incomplete_crm_pages")
        for row in rows:
            identifier = row.get("id") if isinstance(row, dict) else None
            if not isinstance(identifier, str) or not SAFE_ID.fullmatch(identifier) or identifier in seen:
                raise Blocked("invalid_or_duplicate_crm_id")
            seen.add(identifier)
        records.extend(rows)
        if total == -2 or next_offset == total:
            return records
        expected_total = total if total >= 0 else None
        offset = next_offset


def recipient(email):
    return str(email.get("to") or "").strip().casefold()


def age_band(sent, now):
    elapsed = calendar_age(sent, now)
    if elapsed < 5:
        return "under_5_calendar_days"
    if elapsed < 15:
        return "5_to_14_calendar_days"
    return "from_15_calendar_days"


def reviewed_row(row, email, sent, emails, tasks, accounts, now):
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
                or (sent_time(live["dateSent"]) if live.get("dateSent") else None) != item.date_sent
                or (sent_time(live["sendAt"]) if live.get("sendAt") else None) != item.send_at):
            raise Blocked("review_email_changed")
    if set(accounts.get(aid, ())) != {item.id for item in evidence.emails} | {
        item.id for item in evidence.inbound if item.binding_verified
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
    for item in evidence.inbound:
        if not item.binding_verified or emails.get(item.id, {}).get("status") != "Archived":
            raise Blocked("review_inbound_unconfirmed")
    return evidence


def diagnose(api, bindings, warnings, state, batch, root, scratch, step):
    started = datetime.now(UTC)
    step("read schema", "Metadata")
    metadata = api.request("GET", "Metadata")
    task_fields = metadata["entityDefs"]["Task"]["fields"]
    if not isinstance(task_fields, dict):
        raise Blocked("invalid_task_metadata")
    result_fields = [field for field in ("callResult", "cCallResult") if field in task_fields]
    task_select = ",".join(["id,parentType,parentId,accountId,description,status", *result_fields])
    account_fields = metadata["entityDefs"]["Account"]["fields"]
    account_select = [field for field in ("status", "cStatus", "optOut", "doNotCall")
                      if field in account_fields]
    step("read collection", "Account")
    organizations = {row["id"]: row for row in read_rows(api, "Account", ",".join(["id", *account_select]))}
    permissions_path = state / "mailing-permissions.json"
    permissions = json.loads(permissions_path.read_text()) if permissions_path.exists() else {}
    if not isinstance(permissions, dict):
        raise Blocked("invalid_permissions")
    step("read collection", "Email")
    emails = {email["id"]: email for email in read_rows(
        api, "Email", "id,status,dateSent,sendAt,parentType,parentId,to,attachmentsIds")}
    step("read collection", "Task")
    tasks_by_account = {}
    for task in read_rows(api, "Task", task_select):
        aid = task.get("parentId") if task.get("parentType") == "Account" else task.get("accountId")
        tasks_by_account.setdefault(aid, {})[task["id"]] = task
    now = datetime.now(UTC)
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
    step("reconcile queue snapshot")
    settings, slots = queue_snapshot(batch, scratch, now)
    if settings is not None:
        step("parse schedule", "Email")
        future = {eid: sent_time(email["sendAt"]) for eid, email in emails.items() if email.get("sendAt")}
        future = {eid: slot for eid, slot in future.items() if slot > now}
        step("reconcile queue snapshot")
        declared = {item["id"]: sent_time(item["sendAt"]) for item in page_rows(batch["queue"]["pages"])}
        if (declared != future or batch["queue"]["settings"] != load_settings(state / SETTINGS_PATH.name)
                or now - started > MAX_AGE or warnings):
            settings, slots = None, None
    step("initialize temporary store")
    store = ReservationStore(scratch / "live-diagnostic.sqlite", clock=lambda: now)
    store.initialize()
    counts = dict.fromkeys((
        "primary_sent", "primary_unverified", "contacts", "under_5_calendar_days",
        "5_to_14_calendar_days", "from_15_calendar_days",
        "replies_confirmed", "refusals_confirmed", "non_deliveries_confirmed",
        "outcomes_unverified", "permission_unconfirmed", "potential_second_touch",
        "second_touch_before_documents", "second_touch_materials_ready", "second_touch_admitted",
    ), 0)
    holds, exclusions, calls, delivery_counts = Counter(), Counter(), Counter(), Counter()
    inbound_counts = Counter()
    account_statuses = {field: Counter() for field in account_select}
    saved_permission_counts, review_issues = Counter(), Counter()
    due = 0
    step("reconcile primary emails", "Email")
    sent_rows = []
    for eid, binding in bindings.items():
        email = emails.get(eid, {})
        if email.get("status") in {"Draft", "Sending", "Failed", "Archived"}:
            continue
        try:
            sent = sent_time(email.get("dateSent"))
            if (email.get("status") != "Sent" or email.get("sendAt") or sent > now
                    or email.get("parentType") != "Account" or email.get("parentId") != binding["account_id"]):
                raise ValueError
        except ValueError:
            counts["primary_unverified"] += 1
            continue
        sent_rows.append((sent, eid, email))
    counts["primary_sent"] = len(sent_rows)
    if counts["primary_unverified"]:
        settings, slots = None, None
    org_counts = Counter(email["parentId"] for _, _, email in sent_rows)
    address_counts = Counter(recipient(email) for _, _, email in sent_rows)
    contacts = set()
    for sent, eid, email in sorted(sent_rows, reverse=True):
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
        row = reviews.get(eid)
        if row and eid not in duplicate_reviews and now - started <= MAX_AGE:
            try:
                evidence = reviewed_row(row, email, sent, emails, tasks, accounts, now)
            except (Blocked, ValueError, TypeError, KeyError, AttributeError):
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
        refused, local_block = False, False
        try:
            check_local_call_action(state, eid, aid)
        except ValueError as exc:
            local_block = True
            refused = "сохранён отказ от контактов" in str(exc)

        inbound = evidence.inbound if evidence else ()
        classified = {item.id for item in inbound if item.kind != "unknown"}
        archived = {item for item in accounts.get(aid, ()) if emails[item].get("status") == "Archived"}
        inbound_counts["account_archived_unclassified"] += len(archived - classified)
        for item in inbound:
            inbound_counts[item.kind] += 1
        replied = bool(evidence and evidence.replied) or any(x.kind == "human_reply" for x in inbound)
        refused |= bool(evidence and evidence.refused)
        dsn = bool(evidence and evidence.undeliverable) or bool(evidence and evidence.dsn_bound
              and evidence.delivery in {"invalid", "temporary", "policy"}
              and any(x.kind == "dsn" for x in inbound))
        counts["replies_confirmed"] += replied
        counts["refusals_confirmed"] += refused
        counts["non_deliveries_confirmed"] += dsn
        if dsn:
            delivery = evidence.delivery if evidence.dsn_bound else "unclassified"
            delivery_counts[{"invalid": "permanent", "temporary": "temporary",
                             "policy": "policy"}.get(delivery, "unclassified")] += 1
        counts["outcomes_unverified"] += not evidence or any(
            getattr(evidence, flag) is None for flag in ("replied", "refused", "undeliverable")
        ) or evidence.delivery == "unknown" or any(x.kind == "unknown" for x in inbound)
        permission = bool(evidence and evidence.recipient_bound is True
                          and evidence.new_address_pending is False and evidence.lawful_contact is True
                          and (evidence.permission_evidence or "").strip())
        counts["permission_unconfirmed"] += not permission

        if band == "under_5_calendar_days":
            continue
        due += 1
        saved = permissions.get(eid)
        saved_permission = (isinstance(saved, dict) and saved.get("advertising_send_authorized") is True
                            and saved.get("account_id") == aid and recipient({"to": saved.get("email")}) == address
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
    return dict(as_of_moscow=now.astimezone(MOSCOW).isoformat(), primary_bindings=len(bindings),
                binding_warnings=warnings,
                primary_scope_verified=not warnings and not counts["primary_unverified"],
                crm_visibility="API-key ACL", task_result_fields=result_fields,
                counts=counts, due_by_age=due, exclusions=dict(exclusions), holds=dict(holds),
                review_issues=dict(review_issues), saved_permission_due=dict(saved_permission_counts), call_results=dict(calls),
                delivery_results=dict(delivery_counts), account_statuses=account_statuses,
                inbound_observations=dict(inbound_counts),
                crm_writes=0, emails_sent=0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", type=Path, help="P0.7 bundle with optional reconciled rows")
    parser.add_argument("--state-dir", type=Path, default=SETTINGS_PATH.parent)
    parser.add_argument("--debug", action="store_true", help="show failure stage and safe traceback on stderr")
    args = parser.parse_args()
    stage, collection = "read evidence", None

    def step(name, entity=None):
        nonlocal stage, collection
        stage, collection = name, entity

    try:
        batch = json.loads(args.evidence.read_text(encoding="utf-8")) if args.evidence else {}
        if not isinstance(batch, dict) or not isinstance(batch.get("rows", []), list):
            raise ValueError("invalid evidence bundle")
        root = args.evidence.resolve().parent if args.evidence else None
        step("read local bindings")
        bindings, warnings = control_bindings(args.state_dir, JOURNALS)
        step("initialize temporary directory")
        with TemporaryDirectory(prefix="lexradar-live-read-", dir="/tmp") as directory:
            step("initialize CRM client")
            report = diagnose(API(), bindings, warnings, args.state_dir, batch, root, Path(directory), step)
            step("clean up temporary directory")
    except (Hold, Blocked, OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error) as exc:
        if args.debug:
            print(f"Stage: {stage}; CRM collection: {collection or '-'}", file=sys.stderr)
            # Exception messages, source lines and locals can contain CRM data.
            print("Traceback (most recent call last):", file=sys.stderr)
            for frame, line in traceback.walk_tb(exc.__traceback__):
                print(f"  {Path(frame.f_code.co_filename).name}:{line} in {frame.f_code.co_name}", file=sys.stderr)
            print(type(exc).__name__, file=sys.stderr)
            if exc.__context__ is not None:
                print(f"Underlying exception: {type(exc.__context__).__name__}", file=sys.stderr)
        if isinstance(exc, Hold):
            message = re.match(r"CRM (?:connection failed \([\w =]+\)|HTTP \d{3})", str(exc))
            parser.exit(2, f"Live read unavailable ({message[0] if message else 'CRM read failed'})\n")
        parser.exit(2, "Live read incomplete: invalid or unavailable input/CRM collection\n")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
