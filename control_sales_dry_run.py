"""P0.7 snapshot planner with an optional persistent journal for synthetic data."""

import argparse
import fcntl
import hashlib
import json
import os
import re
from collections import Counter
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from pydantic import ValidationError

from control_followup import sent_time
from control_mailing import next_slot, validate_settings
from src.lexradar.contact_admission import INDIVIDUAL, Queue, assess_contact_eligibility, calendar_age, individual_review
from src.lexradar.contact_crm_adapter import Evidence, FakeCRM, OriginalEmail, draft_export, facts
from src.lexradar.contact_materials import (
    artifact, attachment_manifest, coupon_expiry, render_template, review_binding,
)
from src.lexradar.contact_reservation import Blocked, ReservationStore

MAX_AGE = timedelta(minutes=5)
EXCLUDE = {"replied", "refused", "consent_withdrawn", "prohibited", "negotiating",
           "contracted", "undeliverable", "invalid_address", "dsn_permanent", "legacy_followup_active",
           "local_followup_blocked"}
STOP = EXCLUDE | {"dsn_temporary", "dsn_permanent", "dsn_policy",
                  "lawful_contact_unconfirmed", "hold",
                  "new_address_requires_separate_verification"}
SAFE_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}\Z")


def page_rows(pages):
    """Fixed totals and contiguous offsets from one reconciled export."""
    if not isinstance(pages, list) or not pages:
        raise Blocked("incomplete_pages")
    rows = []
    total = pages[0]["total"]
    if type(total) is not int or total < 0:
        raise Blocked("unknown_page_total")
    for page in pages:
        data = page["list"]
        if (type(page["offset"]) is not int or page["offset"] != len(rows)
                or type(page["total"]) is not int or page["total"] != total
                or not isinstance(data, list) or len(data) > 200 or (not data and total)):
            raise Blocked("incomplete_pages")
        rows.extend(data)
    ids = [row["id"] for row in rows]
    if (len(rows) != total or any(not SAFE_ID.fullmatch(identifier) for identifier in ids)
            or len(set(ids)) != len(ids)):
        raise Blocked("incomplete_or_duplicate_pages")
    return rows


def fresh(checked_at, valid_until, now):
    return now - MAX_AGE <= checked_at <= now <= valid_until


def stage_email(evidence, queue):
    matches = [email for email in evidence.emails if email.queue == queue]
    if not matches:
        return None
    if len(matches) != 1:
        raise Blocked("ambiguous_stage_email")
    email = matches[0]
    if (email.account_id != evidence.organization_id
            or email.recipient_id != evidence.recipient_id
            or email.campaign_id != evidence.selected_email_id
            or not email.journal_binding_verified or not SAFE_ID.fullmatch(email.id)
            or (email.status == "Sent" and not email.original_verified)):
        raise Blocked("stage_binding_unconfirmed")
    return email


def actual_send(email, previous, now):
    if (email.status != "Sent" or email.send_at is not None or email.date_sent is None
            or not previous < email.date_sent <= now):
        raise Blocked("stage_actual_send_unconfirmed")
    return email.date_sent


def key_for(org, proposal, queue):
    return hashlib.sha256(json.dumps([org, proposal, queue], separators=(",", ":")).encode()).hexdigest()


def contact_permission_reason(evidence, queue=None):
    if evidence.lawful_contact is not True or not (evidence.permission_evidence or "").strip():
        return "lawful_contact_unconfirmed"
    if queue is not None and queue.value not in evidence.permission_stages:
        return "stage_permission_unconfirmed"
    return None


def plan(row, batch, root, settings, used, store, now, *, synthetic=False, journal=False, crm=None, autonomous=False, draft_only=False, guard=None, repeat_preview=False, industry_state=None):
    result = {"status": "HOLD", "reason": "invalid_snapshot", "timing_due": None,
              "contact_eligible": None, "materials_ready": None}
    pending = []
    touch = None
    observation = {}
    saved = None
    try:
        raw = dict(row["facts"])
        if raw.get("complete") is not True:
            raise Blocked("incomplete_history_or_unknown_schema")
        raw["emails"] = [OriginalEmail.from_snapshot(item) for item in page_rows(row["email_pages"])]
        raw["tasks"] = [{k: v for k, v in task.items() if k != "id"}
                        for task in page_rows(row["task_pages"])]
        raw["inbound"] = page_rows(row["inbound_pages"])
        raw["materials_validated"] = False
        evidence = Evidence.model_validate(raw)
        if not fresh(evidence.checked_at, evidence.valid_until, now):
            raise Blocked("stale_or_future_snapshot")
        if not evidence.schema_verified:
            raise Blocked("incomplete_history_or_unknown_schema")
        if not SAFE_ID.fullmatch(evidence.organization_id) or not SAFE_ID.fullmatch(evidence.selected_email_id):
            raise Blocked("invalid_opaque_id")
        # Prefer the bound CRM identities over labels or recipient text in reports.
        second = stage_email(evidence, Queue.LEGAL_RED_TEAM)
        third = stage_email(evidence, Queue.FINAL_OFFER)
        pending = [email for email in (second, third) if email and email.status == "Draft"]
        original = stage_email(evidence, Queue.PROPOSAL)
        if not original or original.id != evidence.selected_email_id:
            raise Blocked("unconfirmed_original_sent_email")
        if (original.status != "Sent" or original.date_sent is None
                or original.send_at is not None or original.date_sent > now):
            raise Blocked("unconfirmed_original_sent_email")
        queue, anchor = Queue.LEGAL_RED_TEAM, original.date_sent
        if second and second.status == "Sent":
            queue, anchor = Queue.FINAL_OFFER, actual_send(second, anchor, now)
            if journal:
                store.record_touch((evidence.organization_id, original.id, Queue.LEGAL_RED_TEAM),
                                   status="SENT", sent_at=anchor.isoformat(), crm_email_id=second.id,
                                   planned_at=second.send_at.isoformat() if second.send_at else None)
        if third:
            if queue != Queue.FINAL_OFFER:
                raise Blocked("third_without_second_sent")
            if third.status == "Sent":
                third_sent = actual_send(third, anchor, now)
                if journal:
                    store.record_touch((evidence.organization_id, original.id, queue),
                                       status="SENT", sent_at=third_sent.isoformat(), crm_email_id=third.id,
                                       planned_at=third.send_at.isoformat() if third.send_at else None)
                return {"status": "COMPLETED", "reason": "third_sent",
                        "coupon_expiry_moscow": coupon_expiry(third_sent).isoformat()}
        result.update(stage=queue.value, key=key_for(evidence.organization_id, original.id, queue))
        touch = (evidence.organization_id, original.id, queue)
        saved = store.touch(touch) if crm is not None else None
        if saved and saved["reason"] and saved["reason"].startswith("crm_cancelled"):
            return {**result, "status": "EXCLUDED", "reason": saved["reason"],
                    "crm_status": "CANCELLED"}
        existing = second if queue == Queue.LEGAL_RED_TEAM else third
        if existing:
            observation = {"crm_email_id": existing.id,
                           "planned_at": existing.send_at.isoformat() if existing.send_at else None}

        if saved and saved["status"] == "CANCEL_PENDING" and saved["planned_at"]:
            return {**result, "status": "EXCLUDED", "reason": saved["reason"],
                    **draft_export(crm, store, touch, result["key"], evidence,
                                   slot=sent_time(saved["planned_at"]), stop=saved["reason"], now=now)}
        result.update(timing_due=calendar_age(anchor, now) >= 5, contact_eligible=False)
        individual = row.get("individual_admission")
        stage_review = None
        if autonomous and individual is not None:
            content_hash = hashlib.sha256(json.dumps(
                row["materials"], sort_keys=True, ensure_ascii=False, separators=(",", ":")
            ).encode()).hexdigest()
            stage_review = individual.get(queue.value) if isinstance(individual, dict) else None
            if not individual_review(stage_review, queue, evidence.organization_id,
                                     original.id, evidence.recipient_email, content_hash):
                raise Blocked("individual_stage_review_unconfirmed")
            if evidence.lawful_contact is False:
                raise Blocked("lawful_contact_unconfirmed")
            if queue == Queue.LEGAL_RED_TEAM or repeat_preview:
                permission = stage_review.get("permission_evidence")
                recipient_source = stage_review.get("recipient_evidence")
                reviewed_at = stage_review.get("checked_at")
                valid_until = stage_review.get("valid_until")
                if (all(isinstance(value, str) and value.strip()
                        for value in (permission, recipient_source, reviewed_at, valid_until))
                        and fresh(sent_time(reviewed_at), sent_time(valid_until), now)):
                    evidence = evidence.model_copy(update={
                        "lawful_contact": True, "permission_evidence": permission,
                        "permission_stages": [queue.value],
                        "valid_until": min(evidence.valid_until, sent_time(valid_until)),
                    })
                elif queue == Queue.FINAL_OFFER:
                    raise Blocked("stage_permission_unconfirmed")
            else:
                evidence = evidence.model_copy(update={
                    "lawful_contact": True, "permission_evidence": stage_review["evidence_source"],
                    "permission_stages": [queue.value],
                })
            result["admission_basis"] = INDIVIDUAL
        normalized = facts(SimpleNamespace(read=lambda: evidence), now=now, paused=False)
        if any(getattr(evidence, field) is None for field in (
                "replied", "refused", "consent_withdrawn", "negotiating", "contracted",
                "undeliverable", "prohibited", "hold", "local_followup_blocked")):
            raise Blocked("unknown_stop_facts")
        if reason := contact_permission_reason(evidence):
            raise Blocked(reason)

        if autonomous and (
                not evidence.inbound_coverage_verified or evidence.inbound_checked_at is None
                or not fresh(evidence.inbound_checked_at, evidence.valid_until, now)):
            raise Blocked("inbound_coverage_stale_or_unconfirmed")
        if autonomous and (reason := contact_permission_reason(evidence, queue)):
            raise Blocked(reason)

        snapshot = normalized.snapshot.model_copy(update={
            "second_sent_at": anchor if queue == Queue.FINAL_OFFER else None,
        })
        preliminary = assess_contact_eligibility(snapshot, queue, now=now, occupied=set(),
                                                 paused=False, simulate_final_offer=True)
        if not preliminary.allowed:
            raise Blocked(preliminary.reason)
        if draft_only and not repeat_preview and queue != Queue.LEGAL_RED_TEAM:
            raise Blocked("second_touch_already_sent")
        if guard:
            if (not existing or existing.id != guard["draft_id"] or existing.status != "Draft"
                    or existing.send_at != (guard["slot"] if guard["phase"] == "claim" else None)):
                raise Blocked("guard_draft_state_changed")
        else:
            if draft_only and existing:
                raise Blocked("repeat_email_exists" if repeat_preview else "second_touch_draft_exists")
            if crm is not None and existing:
                raise Blocked("existing_draft_requires_reconciliation")
            if existing and existing.send_at is not None:
                raise Blocked("existing_schedule_requires_reconciliation")
        result["contact_eligible"] = True
        if not result["timing_due"]:
            if journal:
                store.record_touch(touch, status="WAIT", **observation)
            return {**result, "status": "WAIT", "reason": "before_five_calendar_days"}
        result["candidate"] = True
        if journal and crm is None and store.touch_status(touch) == "PLAN":
            raise Blocked("contact_occupied_RESERVED")
        slot = guard["slot"] if guard else None
        if not (guard or draft_only) and settings is not None and used is not None:
            slot = sent_time(next_slot(now, used, settings))
        if slot is not None and saved and saved["status"] == "PLAN":
            slot = sent_time(saved["planned_at"])
        attachment_date = now if repeat_preview and guard and guard["phase"] == "claim" else slot or now
        attach = queue == Queue.LEGAL_RED_TEAM and calendar_age(anchor, attachment_date) >= 15
        result.update(attach_original=attach, materials_ready=False)
        manifest = attachment_manifest(row, evidence, queue, attach, root,
                                       batch.get("approvals", []), now, result["key"], synthetic=synthetic,
                                       autonomous=autonomous, industry_state=industry_state,
                                       dynamic_coupon=repeat_preview)
        if stage_review and stage_review.get("attachments_sha256") != {
                item["role"]: item["sha256"] for item in manifest}:
            raise Blocked("individual_attachment_review_unconfirmed")
        result["materials_ready"] = True
        if journal:
            observation["documents"] = [
                {**item, "path": str(root / row["materials"][item["role"]]["path"])}
                for item in manifest
            ]
        if draft_only or guard:
            return {**result, "status": "READY", "reason": "guard_preview" if guard else "draft_preview",
                    "attachments": manifest,
                    "evidence_valid_until": min(evidence.checked_at + MAX_AGE,
                                                evidence.inbound_checked_at + MAX_AGE,
                                                evidence.valid_until).isoformat()}
        if slot is None:
            raise Blocked("queue_snapshot_unconfirmed")
        if autonomous:
            result["evidence_valid_until"] = min(
                evidence.checked_at + MAX_AGE, evidence.inbound_checked_at + MAX_AGE,
                evidence.valid_until, sent_time(batch["queue"]["checked_at"]) + MAX_AGE,
                sent_time(batch["queue"]["valid_until"]),
            ).isoformat()
        # The persisted P0 decision uses the observation date. The plan uses the
        # slot date and must be reevaluated if the worker runs on a different day.
        ready = replace(normalized, snapshot=snapshot.model_copy(update={"materials_validated": True}))
        export = {}
        reservation_id = None
        if crm is not None:
            documents = observation["documents"]
            pinned = {"attachments": documents, "binding": review_binding(result["key"], row["materials"])}
            if saved and saved["status"] == "PLAN":
                saved_documents = json.loads(saved["documents"])
                if isinstance(saved_documents, dict):
                    if pinned != saved_documents:
                        raise Blocked("journal_documents_changed")
                    saved_documents = saved_documents["attachments"]
                # Older simulator journals stored the same immutable bytes without a version field.
                expected_documents = [
                    item if "version" in previous else {k: v for k, v in item.items() if k != "version"}
                    for item, previous in zip(documents, saved_documents)
                ]
                if len(documents) != len(saved_documents) or expected_documents != saved_documents:
                    raise Blocked("journal_documents_changed")
            observation["documents"] = pinned
            materials = row["materials"]
            body = render_template(artifact(root, materials[queue.value + "_letter"], "template").decode(),
                                   materials.get("variables", {}))
            files = [(item, artifact(root, materials[item["role"]], "pdf")) for item in documents]
        if not saved or saved["status"] != "PLAN":
            reservation = store.reserve(touch, "dry-run", lambda: ready,
                                        journal={**observation, "planned_at": slot.isoformat()} if journal else None)
            reservation_id = reservation.id
            used.append(slot)
        if crm is not None:
            export = draft_export(crm, store, touch, result["key"], evidence,
                                  slot=slot, documents=files, body=body, now=now)
        return {**result, "status": "PLAN", "reason": "simulation_only",
                "reservation": reservation_id, "slot_utc": slot.isoformat(),
                "attachments": manifest,
                "operations": ["verify_existing_draft" if existing else "draft",
                               "document_and_attachments", "sendAt_intent"],
                "before_write": ["fresh_facts", "reconcile_history", "recalculate_slot_and_materials",
                                 "verify_draft_and_attachments", "confirm_sender_interlock"], **export}
    except Blocked as exc:
        reason = str(exc)
        if journal and reason == "storage_unavailable":
            raise
        result["reason"] = reason
        if saved and saved["status"] == "CANCEL_PENDING":
            result["crm_status"] = "CANCEL_PENDING"
            return result
        if reason in EXCLUDE:
            result["status"] = "EXCLUDED"
        if reason in STOP:
            if saved and saved["status"] == "PLAN":
                store.record_touch(touch, status="CANCEL_PENDING", reason=reason)
                try:
                    result.update(draft_export(crm, store, touch, result["key"], evidence,
                                               slot=sent_time(saved["planned_at"]), stop=reason, now=now))
                except Blocked as cancel_error:
                    if str(cancel_error) == "storage_unavailable":
                        raise
                    result["crm_status"] = "CANCEL_PENDING"
                    result["crm_reason"] = str(cancel_error)
                return result
            result["cancel_intents"] = [
                {"operation": "cancel_sendAt", "draft_id": email.id,
                 "expected_send_at": email.send_at.isoformat() if email.send_at else None,
                 "requires_sender_interlock": True}
                for email in pending
            ]
        if (journal and touch and not reason.startswith("contact_occupied_")
                and not (crm is not None and store.touch_status(touch) in {"PLAN", "CANCEL_PENDING"})):
            status = "CANCEL_PENDING" if result.get("cancel_intents") else result["status"]
            store.record_touch(touch, status=status, reason=reason, **observation)
        return result
    except (ValidationError, AttributeError, KeyError, TypeError, ValueError, OverflowError):
        if (journal and touch
                and not (crm is not None and store.touch_status(touch) in {"PLAN", "CANCEL_PENDING"})):
            store.record_touch(touch, status="HOLD", reason=result["reason"], **observation)
        return result


def queue_snapshot(batch, scratch, now, *, autonomous=False):
    try:
        queue = batch["queue"]
        if (queue.get("coverage_verified") is not True
                or not fresh(sent_time(queue["checked_at"]), sent_time(queue["valid_until"]), now)):
            raise Blocked("queue_snapshot_unconfirmed")
        settings = validate_settings(queue["settings"])
        rows = page_rows(queue["pages"])
        used = [sent_time(item["sendAt"]) for item in rows]
        path = scratch / "explicit-settings.json"
        path.write_text(json.dumps(settings if autonomous else dict(settings, weekdays=list(range(1, 8)))), encoding="utf-8")
        return path, [slot for slot in used if slot > now]
    except (Blocked, KeyError, AttributeError, ValueError, TypeError):
        return None, None


def run(batch, root, scratch, now, repeat=False, synthetic=False, *, journal_store=None, crm=None, autonomous=False):
    if crm is not None and (not synthetic or journal_store is None or type(crm) is not FakeCRM):
        raise Blocked("crm_export_requires_isolated_demo_journal")
    settings, used = queue_snapshot(batch, scratch, now, autonomous=autonomous)
    store = journal_store
    if store is None:
        store = ReservationStore(scratch / "repeat-contact.sqlite", clock=lambda: now,
                                 simulate_final_offer=True)
        store.initialize()
    rows = batch["rows"]
    identities = []
    for row in rows:
        raw = row.get("facts") if isinstance(row, dict) else None
        identities.append(tuple(
            (key, raw[key].casefold() if key == "recipient_email" else raw[key])
            for key in ("organization_id", "recipient_id", "recipient_email")
            if isinstance(raw, dict) and isinstance(raw.get(key), str) and raw[key]
        ))
    occurrences = Counter(identity for keys in identities for identity in keys)

    def evaluate():
        slots = used.copy() if used is not None else None
        if slots is not None and journal_store is not None:
            slots.extend(store.planned_slots())
        results = []
        for index, (row, keys) in enumerate(zip(rows, identities), 1):
            if any(occurrences[key] > 1 for key in keys):
                decision = {"status": "HOLD", "reason": "conflicting_batch_identity"}
            else:
                decision = plan(row, batch, root, settings, slots, store, now,
                                synthetic=synthetic, journal=journal_store is not None, crm=crm, autonomous=autonomous)
            results.append({"row": index, **decision})
        return results

    results = evaluate()
    return {"mode": "dry-run", "external_write_enabled": False, "now": now.isoformat(),
            "results": results, "repeat": evaluate() if repeat else [], "synthetic": synthetic}


def summary(report):
    results = report["results"]
    statuses = Counter(row["status"] for row in results)
    due = sum(row.get("timing_due") is True for row in results)
    eligible = sum(row.get("contact_eligible") is True for row in results)
    ready = sum(row.get("materials_ready") is True for row in results)
    holds = Counter(row["reason"] for row in results if row["status"] == "HOLD")
    cancels = sum(len(row.get("cancel_intents", [])) for row in results)
    print(f"Всего {len(results)} | срок наступил {due} | контакт допустим {eligible} | "
          f"материалы готовы {ready} | планы {statuses['PLAN']} | HOLD {statuses['HOLD']} | "
          f"ожидают {statuses['WAIT']} | завершены {statuses['COMPLETED']} | "
          f"исключены {statuses['EXCLUDED']} | намерения отмены {cancels}")
    if holds:
        print("Причины HOLD — " + ", ".join(f"{key}={value}" for key, value in sorted(holds.items())))
    for row in results:
        if row["status"] in {"HOLD", "EXCLUDED"}:
            print(f"  #{row['row']} {row['status']} {row['reason']}")
    if report["repeat"] and not any("crm_status" in row for row in results):
        repeated = Counter(row["reason"] for row in report["repeat"])
        print(f"Повтор — занятых резервов {repeated['contact_occupied_RESERVED']}, "
              f"новых планов {repeated['simulation_only']}")
    simulated = Counter(row.get("crm_status") for row in results)
    if simulated.keys() - {None}:
        print(f"CRM-симуляция — назначено {simulated['SCHEDULED']}, "
              f"отменено {simulated['CANCELLED']}, ожидают отмены {simulated['CANCEL_PENDING']}")
    print("Внешние записи и отправка: 0")


def demo(root, now):
    """Fictitious identifiers and hash probes. The artifacts are not usable PDFs."""
    stamp = now.isoformat()
    end = (now + timedelta(minutes=5)).isoformat()

    def save(name, value):
        path = root / name
        if not path.exists() or path.read_bytes() != value:
            path.write_bytes(value)
        return {"path": name, "sha256": hashlib.sha256(value).hexdigest(), "version": "synthetic-1"}

    approvals = []

    def approve(role, record, binding=None):
        approvals.append({**record, "role": role, "binding": binding, "reviewer": "fixture",
                          "approved_at": stamp, "valid_until": end})

    def pages(items):
        return [{"offset": offset, "total": len(items), "list": [item]}
                for offset, item in enumerate(items)] or [{"offset": 0, "total": 0, "list": []}]

    def candidate(label, age=14, *, second_at=None, third_at=None, draft=False, **changes):
        org, original, recipient = "org-" + label, "proposal-" + label, "recipient-" + label
        queue = Queue.FINAL_OFFER if second_at else Queue.LEGAL_RED_TEAM
        key = key_for(org, original, queue)
        evidence = dict(organization_id=org, recipient_id=recipient, selected_email_id=original,
                        checked_at=stamp, valid_until=end, complete=True, schema_verified=True,
                        inbound_checked_at=stamp, inbound_coverage_verified=True,
                        recipient_email=label + "@example.invalid", recipient_bound=True,
                        new_address_pending=False, delivery="no_known_dsn", dsn_bound=None,
                        replied=False, refused=False, consent_withdrawn=False, negotiating=False,
                        contracted=False, undeliverable=False, prohibited=False, hold=False,
                        local_followup_blocked=False, lawful_contact=True, permission_evidence="fixture",
                        history_reconciled=True, duplicate_organization=False,
                        duplicate_network=False, duplicate_recipient=False)
        evidence.update(changes)

        def email(stage, id, actual, scheduled=None):
            return dict(id=id, account_id=org, recipient_id=recipient, queue=stage,
                        campaign_id=original, status="Sent" if actual else "Draft",
                        date_sent=(now - timedelta(days=actual)).isoformat() if actual else None,
                        send_at=scheduled, parent_type="Account", journal_binding_verified=True,
                        original_verified=True)

        emails = [email(Queue.PROPOSAL, original, age)]
        if second_at or draft:
            emails.append(email(Queue.LEGAL_RED_TEAM, "second-" + label, second_at,
                                (now + timedelta(hours=1)).isoformat() if draft else None))
        if third_at:
            emails.append(email(Queue.FINAL_OFFER, "third-" + label, third_at))

        materials = {}
        # Shared fixture approvals are installed once per stage.
        for suffix, value in (("html", b"{{organization_name}}"), ("letter", b"{{site_url}}")):
            role = f"{queue}_{suffix}"
            record = save(role + ".txt", value)
            if not any(item["role"] == role for item in approvals):
                approve(role, record)
            materials[role] = record
        materials.update(
            variables={"organization_name": "Synthetic", "site_url": "https://example.invalid"},
            sections={"episodes": [{"episode_id": "fixture-episode", "observation_code": "synthetic_signal"}]},
            sent_proposal={**save(label + "-original.pdf", f"%PDF- fixture {label}".encode()),
                           "email_id": original, "recipient_id": recipient, "account_id": org,
                           "attachment_bound": True, "attachment_id": "att-" + label,
                           "document_id": "doc-" + label},
        )
        roles = (["stress_test_pdf"] if queue == Queue.LEGAL_RED_TEAM
                 else ["industry_review_pdf", "checklist_pdf", "coupon_pdf"])
        for role in roles:
            if role == "industry_review_pdf":
                suffix = ""
            else:
                suffix = "-" + label
            record = save(role + suffix + ".pdf", f"%PDF- fixture {role}{suffix}".encode())
            materials[role] = record
        if queue == Queue.LEGAL_RED_TEAM:
            materials["legal_validation"] = {
                "status": "REVIEWED", "renderer": "chromium", "render_ok": True, "blockers": [],
                "artifact_sha256": materials["stress_test_pdf"]["sha256"],
                "template_sha256": materials[f"{queue}_html"]["sha256"],
                "reviews": [{"episode_id": "fixture-episode", "observation_code": "synthetic_signal", "evidence_sha256": "a" * 64,
                             "requirement_id": "fixture_requirement", "norm_card_id": "fixture_norm",
                             "norm_card_sha256": "b" * 64, "koap_card_id": "fixture_koap",
                             "koap_card_sha256": "c" * 64, "subject": "fixture_subject",
                             "conditions": ["fixture_condition"], "exceptions": [],
                             "applicable_at": stamp, "approved_at": stamp, "reviewer": "fixture",
                             "disposition": "conditional"}],
            }
        else:
            materials.update(
                checklist=[dict(dossier_sha256="a" * 64, evidence_sha256="b" * 64,
                                url="https://example.invalid", observed_at=stamp, action="fixture",
                                priority="fixture", acceptance="fixture", owner="fixture")],
                coupon=dict(code=key, proposal_email_id=original, proposal_document_id="doc-" + label,
                            proposal_sha256=materials["sent_proposal"]["sha256"], currency="XXX",
                            original_price="100", final_price="85", discount_amount="15",
                            extended_original_price="200", extended_final_price="170",
                            activation_terms="fixture only",
                            expires_at_rule="actual_third_sent_moscow_plus_7_calendar_days"),
                coupon_expiry_mode="reference_actual_sent_in_approved_document",
            )
        for role in roles:
            if role != "industry_review_pdf" or not any(item["role"] == role for item in approvals):
                approve(role, materials[role],
                        None if role == "industry_review_pdf" else review_binding(key, materials))
        return dict(facts=evidence, email_pages=pages(emails), task_pages=pages([]),
                    inbound_pages=pages([]), materials=materials)

    rows = [
        candidate("day14"),
        candidate("day15", 15),
        candidate("third", 20, second_at=7),
        candidate("reply", replied=True, draft=True),
        candidate("refused", refused=True),
        candidate("temp-dsn", delivery="temporary", dsn_bound=True, draft=True),
        candidate("invalid-dsn", delivery="invalid", dsn_bound=True),
        candidate("permission", lawful_contact=None),
        candidate("pages"),
        candidate("missing-material"),
        candidate("missing-original", 15),
        candidate("completed", 25, second_at=14, third_at=5),
        candidate("day4", 4),
        candidate("day5", 5),
        candidate("new-address", new_address_pending=True),
        candidate("unknown-reply", replied=None),
    ]
    rows[0]["inbound_pages"] = pages([dict(id="auto-1", kind="auto_reply",
                                          binding_verified=True)])
    rows[3]["inbound_pages"] = pages([dict(id="reply-1", kind="human_reply",
                                          binding_verified=True)])
    for index in (5, 6):
        rows[index]["inbound_pages"] = pages([dict(id=f"dsn-{index}", kind="dsn",
                                                  binding_verified=True)])
    rows[8]["email_pages"][0]["total"] = 2
    del rows[9]["materials"]["stress_test_pdf"]
    del rows[10]["materials"]["sent_proposal"]
    return dict(rows=rows, approvals=approvals,
                queue=dict(coverage_verified=True, checked_at=stamp, valid_until=end,
                           settings=dict(interval_minutes=30, weekdays=[1, 2, 3, 4, 5, 6],
                                         start_time="09:00", end_time="18:30", timezone="Europe/Moscow"),
                           pages=pages([dict(id="primary-slot",
                                             sendAt=(now + timedelta(minutes=30)).isoformat())])))


@contextmanager
def test_journal(name, now):
    directory = Path("/tmp") / f"lexradar-p07-{name}"
    directory.mkdir(mode=0o700, exist_ok=True)
    if (directory.is_symlink() or directory.stat().st_uid != os.getuid()
            or directory.stat().st_mode & 0o077):
        raise Blocked("unsafe_test_journal_directory")
    with (directory / "journal.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = directory / "repeat-contact.sqlite"
        if not path.exists():
            with TemporaryDirectory(dir=directory) as staging:
                candidate = ReservationStore(Path(staging) / path.name)
                candidate.initialize()
                candidate.path.replace(path)
        yield directory, ReservationStore(path, clock=lambda: now, simulate_final_offer=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--demo", action="store_true", help="use explicit synthetic data")
    source.add_argument("--snapshot", type=Path, help="read a normalized snapshot bundle")
    parser.add_argument("--json", action="store_true", help="emit full JSON instead of the summary")
    parser.add_argument("--repeat", action="store_true", help="recheck against the same temporary ledger")
    parser.add_argument("--test-journal", metavar="NAME",
                        help="persist only demo data in /tmp/lexradar-p07-NAME")
    parser.add_argument("--crm-export", action="store_true", help="simulate CRM export with the demo journal")
    args = parser.parse_args()
    if args.crm_export and (not args.demo or not args.test_journal):
        parser.error("--crm-export requires --demo and --test-journal")
    if args.test_journal is not None and (
            not args.demo or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", args.test_journal)):
        parser.error("--test-journal requires --demo and a name containing 1–64 letters, digits, _ or -")
    with TemporaryDirectory(prefix="lexradar-sales-", dir="/tmp") as directory:
        scratch = Path(directory)
        if args.demo:
            now = sent_time("2026-12-03T10:00:00+03:00")
            journal = test_journal(args.test_journal, now) if args.test_journal else nullcontext((scratch, None))
            with journal as (root, store):
                batch = demo(root, now)
                crm_path = root / "fake-crm.json"
                if crm_path.exists() and not args.crm_export:
                    parser.error("this test journal requires --crm-export")
                crm = FakeCRM(crm_path) if args.crm_export else None
                report = run(batch, root, scratch, now, repeat=True, synthetic=True,
                             journal_store=store, crm=crm)
        else:
            now = datetime.now(UTC)
            root = args.snapshot.resolve().parent
            try:
                batch = json.loads(args.snapshot.read_text(encoding="utf-8"))
                if not isinstance(batch, dict) or not isinstance(batch.get("rows"), list):
                    raise ValueError
            except (OSError, ValueError):
                parser.exit(2, "Невозможно прочитать нормализованный снимок\n")
            report = run(batch, root, scratch, now, repeat=args.repeat)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        summary(report)


if __name__ == "__main__":
    main()
