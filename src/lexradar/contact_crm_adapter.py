"""Offline contact evidence and simulated draft export."""

import base64
import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs
from uuid import uuid4
from typing import Literal, Protocol

from pydantic import AwareDatetime, Field, StrictBool, ValidationError

from control_followup import sent_time
from . import espo_export as espo

from .contact_admission import ContactSnapshot, Queue
from .contact_reservation import Blocked, Facts
from .models import Model


class OriginalEmail(Model):
    id: str = Field(min_length=1, pattern=r"\S")
    account_id: str = Field(min_length=1, pattern=r"\S")
    status: Literal["Sent", "Draft"]
    date_sent: AwareDatetime | None
    journal_binding_verified: StrictBool
    parent_type: Literal["Account"]
    original_verified: StrictBool
    queue: Queue
    recipient_id: str = Field(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")
    campaign_id: str
    send_at: AwareDatetime | None = None

    @classmethod
    def from_snapshot(cls, row):
        return cls.model_validate({**row, **{
            key: sent_time(row[key]) for key in ("date_sent", "send_at") if row.get(key)
        }})


class TaskEvidence(Model):
    # These are independent schema fields; neither is an alias for the other.
    call_result: str | None
    c_call_result: str | None
    result_field: Literal["callResult", "cCallResult"]
    followup_active: StrictBool
    account_id: str
    proposal_email_id: str


class InboundEvidence(Model):
    id: str
    kind: Literal["human_reply", "refusal", "auto_reply", "dsn", "unknown"]
    binding_verified: StrictBool


def bind_inbound(message, originals):
    """Match normalized, reviewed metadata without searching by subject or domain.

    The caller supplies links from authenticated reply headers or a reviewed DSN,
    and the correspondent (original recipient for DSN). Coverage is independent.
    """
    refs = set(message["original_message_ids"])
    matches = [item for item in originals if item["message_id"] in refs]
    bound = (len(matches) == 1 and len(refs) == 1
             and message["account_id"] == matches[0]["account_id"]
             and bool(message["account_id"] and message["correspondent"])
             and message["correspondent"].casefold() == matches[0]["recipient"].casefold())
    kind = message["kind"] if bound else "unknown"
    evidence = InboundEvidence(id=message["id"], kind=kind, binding_verified=bound)
    if kind != "dsn":
        return evidence, None
    status = message.get("dsn_status")
    if not isinstance(status, str) or not re.fullmatch(r"[45]\.[0-9]{1,3}\.[0-9]{1,3}", status):
        return evidence, "unknown"
    family = ".".join(status.split(".")[:2])
    delivery = "temporary" if status.startswith("4.") else {
        "5.1": "invalid", "5.7": "policy",
    }.get(family, "permanent")
    return evidence, delivery


class Evidence(Model):
    """Normalized, independently confirmed observations; not an EspoCRM schema."""
    organization_id: str = Field(min_length=1, pattern=r"\S")
    selected_email_id: str = Field(min_length=1, pattern=r"\S")
    recipient_id: str = Field(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")
    recipient_email: str | None
    recipient_bound: StrictBool | None
    new_address_pending: StrictBool | None
    delivery: Literal["no_known_dsn", "invalid", "temporary", "permanent", "policy", "unknown"]
    dsn_bound: StrictBool | None
    checked_at: AwareDatetime
    valid_until: AwareDatetime
    complete: StrictBool
    schema_verified: StrictBool
    emails: list[OriginalEmail]
    tasks: list[TaskEvidence]
    inbound: list[InboundEvidence]
    inbound_checked_at: AwareDatetime | None = None
    inbound_coverage_verified: StrictBool = False
    replied: StrictBool | None
    refused: StrictBool | None
    consent_withdrawn: StrictBool | None
    negotiating: StrictBool | None
    contracted: StrictBool | None
    undeliverable: StrictBool | None
    prohibited: StrictBool | None
    hold: StrictBool | None
    local_followup_blocked: StrictBool | None
    lawful_contact: StrictBool | None
    permission_evidence: str | None
    permission_stages: list[Literal["legal_red_team", "final_offer"]] = Field(default_factory=list)
    materials_validated: StrictBool | None
    history_reconciled: StrictBool | None
    duplicate_organization: StrictBool | None
    duplicate_network: StrictBool | None
    duplicate_recipient: StrictBool | None


class ReadOnlyPort(Protocol):
    def read(self) -> Evidence: ...


def facts(port: ReadOnlyPort, *, now: datetime, paused: bool = True) -> Facts:
    """Read fresh evidence for reserve/start; exceptions always block the caller."""
    try:
        raw = port.read()
        data = Evidence.model_validate(raw.model_dump() if isinstance(raw, Evidence) else raw)
    except Exception as exc:
        raise Blocked("evidence_unavailable_or_invalid") from exc
    if now.tzinfo is None or now.utcoffset() is None or not data.checked_at <= now <= data.valid_until:
        raise Blocked("stale_or_future_snapshot")
    if not data.complete or not data.schema_verified:
        raise Blocked("incomplete_history_or_unknown_schema")
    # Any positive safety evidence wins, including contradictory negative observations.
    for name in ("refused", "replied", "consent_withdrawn", "prohibited", "hold",
                 "local_followup_blocked", "negotiating", "contracted", "undeliverable"):
        if getattr(data, name) is True:
            raise Blocked(name)
    if any(item.kind == "human_reply" and item.binding_verified for item in data.inbound):
        raise Blocked("replied")
    if any(item.kind == "refusal" and item.binding_verified for item in data.inbound):
        raise Blocked("refused")
    if any(item.kind == "unknown" or not item.binding_verified for item in data.inbound):
        raise Blocked("inbound_classification_unconfirmed")
    has_dsn = any(item.kind == "dsn" for item in data.inbound)
    if has_dsn != (data.delivery != "no_known_dsn"):
        raise Blocked("dsn_history_unreconciled")
    if data.recipient_bound is not True:
        raise Blocked("recipient_binding_unconfirmed")
    if data.new_address_pending is not False:
        raise Blocked("new_address_requires_separate_verification")
    if data.recipient_email is None:
        raise Blocked("unknown_recipient_email_state")
    if not espo.ADDRESS.fullmatch(data.recipient_email):
        raise Blocked("invalid_address")
    if data.delivery != "no_known_dsn":
        if data.dsn_bound is not True:
            raise Blocked("dsn_binding_unconfirmed")
        raise Blocked("invalid_address" if data.delivery == "invalid" else "dsn_" + data.delivery)
    for task in data.tasks:
        if (task.account_id, task.proposal_email_id) != (data.organization_id, data.selected_email_id):
            raise Blocked("task_binding_unconfirmed")
        if task.call_result is not None and task.c_call_result is not None and task.call_result != task.c_call_result:
            raise Blocked("conflicting_task_results")
        value = task.call_result if task.result_field == "callResult" else task.c_call_result
        if value is None:
            raise Blocked("unknown_task_result")
        if task.followup_active or value not in ("", "Не звонили"):
            raise Blocked("legacy_followup_active")
    matches = [email for email in data.emails if email.id == data.selected_email_id]
    if len(matches) != 1:
        raise Blocked("ambiguous_original_email")
    email = matches[0]
    if (email.queue != Queue.PROPOSAL or email.account_id != data.organization_id
            or email.recipient_id != data.recipient_id or not email.journal_binding_verified
            or not email.original_verified or email.status != "Sent" or email.date_sent is None
            or email.send_at is not None or email.date_sent > now):
        raise Blocked("unconfirmed_original_sent_email")
    duplicates = (data.duplicate_organization, data.duplicate_network, data.duplicate_recipient)
    if any(value is None for value in duplicates):
        raise Blocked("unknown_duplicates")
    if any(duplicates):
        raise Blocked("duplicate")
    try:
        snapshot = ContactSnapshot(
            organization_id=data.organization_id, proposal_cycle=email.id,
            checked_at=data.checked_at, valid_until=data.valid_until, proposal_sent_at=email.date_sent,
            lawful_contact=data.lawful_contact, permission_evidence=data.permission_evidence,
            replied=data.replied, refused=data.refused, consent_withdrawn=data.consent_withdrawn,
            negotiating=data.negotiating, contracted=data.contracted,
            undeliverable=data.undeliverable, prohibited=data.prohibited, hold=data.hold,
            legacy_followup_active=data.local_followup_blocked,
            binding_verified=True, original_proposal_verified=True,
            materials_validated=data.materials_validated, history_reconciled=data.history_reconciled,
        )
    except ValidationError as exc:
        raise Blocked("invalid_snapshot") from exc
    return Facts(snapshot, set(), paused)


class FakeCRM:
    """File-backed simulator. Every supported operation is local."""

    get = espo.API.get
    find = espo.API.find
    file = espo.API.file

    def __init__(self, path):
        self.path = path
        self.state = json.loads(path.read_text()) if path.exists() else {"records": {}}

    def request(self, method, route, payload=None, *, binary=False):
        records = self.state["records"]
        resource, _, query = route.partition("?")
        if method == "GET" and query:
            filters = parse_qs(query)
            if filters["where[0][type]"] != ["equals"]:
                raise espo.Hold("Unsupported simulated CRM filter")
            field = filters["where[0][attribute]"][0]
            value = filters["where[0][value]"][0]
            rows = [r for key, r in records.items()
                    if key.startswith(resource + "/") and r.get(field) == value]
            return {"list": rows, "total": len(rows)}
        if method == "GET" and binary and route.startswith("Attachment/file/"):
            return base64.b64decode(records["Attachment/" + route.rsplit("/", 1)[1]]["file"].split(",", 1)[1])
        if method == "GET" and route in records:
            return dict(records[route])
        if method == "POST" and route == "Document/action/getAttachmentList":
            source = records["Document/" + payload["id"]]["fileId"]
            attachment = records["Attachment/" + source]
            eid = "copy-" + source
            records.setdefault("Attachment/" + eid, {**attachment, "id": eid})
            result = {"list": [{"id": eid, "name": attachment["name"], "sourceId": source}]}
        elif method == "POST" and route in {"Attachment", "Document", "Email"}:
            eid = uuid4().hex
            result = {**payload, "id": eid}
            records[route + "/" + eid] = result
        elif method == "PUT" and route.startswith("Email/") and route in records:
            result = records[route]
            result.update(payload)
            if "attachmentsIds" in payload:
                result["attachmentsNames"] = {
                    eid: records["Attachment/" + eid]["name"] for eid in payload["attachmentsIds"]
                }
        else:
            raise espo.Hold("Unsupported or missing simulated CRM record")
        espo.save(self.path, self.state)
        return dict(result)


def draft_export(crm, store, touch, marker, evidence, *, slot, documents=None, body=None,
                 stop=None, now):
    """Reconcile a journal-bound Draft and simulate scheduling or clearing sendAt."""
    if type(crm) is not FakeCRM:
        raise Blocked("fake_crm_required")
    name = "P0.7 [" + marker + "]"
    expected = {"name": name, "status": "Draft", "to": evidence.recipient_email,
                "from": espo.SENDER, "parentType": "Account", "parentId": touch[0]}
    journal = store.touch(touch)
    if not journal or journal["status"] != ("CANCEL_PENDING" if stop else "PLAN"):
        raise Blocked("crm_export_intent_missing")
    saved_id = journal["crm_email_id"]
    send_at = slot.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")
    try:
        matches = crm.find("Email", "name", name)
        if len(matches) > 1 or (saved_id and [r["id"] for r in matches] != [saved_id]):
            raise Blocked("draft_missing_or_ambiguous")
        draft = crm.get("Email", matches[0]["id"]) if matches else None

        def verify(record, fields):
            espo.Exporter.verify_email({**record, "sendAt": None}, fields)
            if record.get("dateSent") or record.get("sendAt") not in (None, send_at):
                raise Blocked("draft_sent_or_schedule_changed")

        if stop:
            if draft:
                verify(draft, expected)
                if draft.get("sendAt"):
                    crm.request("PUT", "Email/" + draft["id"], {"sendAt": None})
                checked = crm.get("Email", draft["id"])
                verify(checked, expected)
                if checked.get("sendAt") is not None:
                    raise Blocked("cancellation_unconfirmed")
            store.record_touch(touch, status="EXCLUDED", reason="crm_cancelled:" + stop,
                               crm_email_id=draft["id"] if draft else None)
            return {"crm_status": "CANCELLED"}

        if not isinstance(body, str) or not body.strip():
            raise Blocked("crm_draft_body_missing")
        expected["body"] = body
        entry = crm.state.setdefault(marker, {"steps": {}})
        exporter = espo.Exporter(crm, crm.path, crm.state, {"Account": {"fields": {}}})
        if draft:
            verify(draft, expected)
        elif slot <= now:
            raise Blocked("crm_slot_expired")
        else:
            draft = exporter.ensure(entry, "email", "Email", expected)
            verify(draft, expected)

        eid = draft["id"]
        if not saved_id:
            store.record_touch(touch, status="PLAN", planned_at=slot.isoformat(), crm_email_id=eid,
                               reason="crm_draft_verified")
        if not draft.get("attachmentsIds"):
            if draft.get("sendAt") or slot <= now:
                raise Blocked("crm_slot_or_attachments_unconfirmed")
            ids = []
            for item, data in documents:
                role, sha = item["role"], item["sha256"]
                filename = Path(item["path"]).name
                uploaded = exporter.ensure(entry, role + "_file", "Attachment", {
                    "name": filename, "type": "application/pdf", "role": "Attachment",
                    "relatedType": "Document", "field": "file",
                    "file": "data:application/pdf;base64," + base64.b64encode(data).decode(),
                })["id"]
                if hashlib.sha256(crm.file(uploaded)).hexdigest() != sha:
                    raise Blocked("crm_document_hash_mismatch")
                document = exporter.ensure(entry, role, "Document", {
                    "name": marker + "-" + role, "fileId": uploaded,
                    "publishDate": slot.date().isoformat(), "accountsIds": [touch[0]],
                })
                if document.get("accountsIds") != [touch[0]]:
                    raise Blocked("crm_document_binding_mismatch")
                copy_step = role + "_email_attachment"
                steps = entry["steps"]
                if copy_step in steps:
                    copy_id = steps[copy_step].get("id")
                    if not copy_id:
                        raise Blocked("crm_attachment_copy_unconfirmed")
                else:
                    steps[copy_step] = {"pending": True}
                    espo.save(crm.path, crm.state)
                    copies = crm.request("POST", "Document/action/getAttachmentList",
                                         {"id": document["id"], "field": "attachments",
                                          "parentType": "Email"})["list"]
                    if len(copies) != 1 or copies[0]["sourceId"] != uploaded or copies[0]["id"] == uploaded:
                        raise Blocked("crm_attachment_binding_mismatch")
                    copy_id = copies[0]["id"]
                    if not isinstance(copy_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", copy_id):
                        raise Blocked("crm_attachment_binding_mismatch")
                    steps[copy_step] = {"id": copy_id}
                    espo.save(crm.path, crm.state)
                if hashlib.sha256(crm.file(copy_id)).hexdigest() != sha:
                    raise Blocked("crm_attachment_binding_mismatch")
                ids.append(copy_id)
            crm.request("PUT", "Email/" + eid, {"attachmentsIds": ids})

        def verified_draft():
            record = crm.get("Email", eid)
            verify(record, expected)
            ids = record.get("attachmentsIds") or []
            if (len(ids) != len(documents) or len(set(ids)) != len(ids)
                    or any(hashlib.sha256(crm.file(attachment)).hexdigest() != item["sha256"]
                           or (record.get("attachmentsNames") or {}).get(attachment) != Path(item["path"]).name
                           for attachment, (item, _) in zip(ids, documents))):
                raise Blocked("crm_attachments_unconfirmed")
            return record

        if not verified_draft().get("sendAt"):
            current = store.touch(touch)
            if current["reason"] in {"crm_scheduled", "crm_schedule_intent"}:
                raise Blocked("crm_schedule_changed_or_unconfirmed")
            if slot <= now:
                raise Blocked("crm_slot_expired")
            store.record_touch(touch, status="PLAN", planned_at=slot.isoformat(), reason="crm_schedule_intent")
            crm.request("PUT", "Email/" + eid, {"sendAt": send_at})
        if verified_draft().get("sendAt") != send_at:
            raise Blocked("crm_schedule_unconfirmed")
        if journal["reason"] != "crm_scheduled":
            store.record_touch(touch, status="PLAN", planned_at=slot.isoformat(), crm_email_id=eid,
                               reason="crm_scheduled")
        return {"crm_status": "SCHEDULED", "crm_email_id": eid}
    except espo.Hold as exc:
        raise Blocked("crm_verification_failed") from exc
