"""Offline adapter for explicitly reconciled evidence, without CRM access."""

from datetime import datetime
from typing import Literal, Protocol

from pydantic import AwareDatetime, Field, StrictBool, ValidationError

from .contact_admission import ContactSnapshot, ProductionCalendar, Queue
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


class TaskEvidence(Model):
    # These are independent schema fields; neither is an alias for the other.
    call_result: str | None
    c_call_result: str | None
    result_field: Literal["callResult", "cCallResult"]
    followup_active: StrictBool


class Evidence(Model):
    """Normalized, independently confirmed observations; not an EspoCRM schema."""
    organization_id: str = Field(min_length=1, pattern=r"\S")
    selected_email_id: str = Field(min_length=1, pattern=r"\S")
    checked_at: AwareDatetime
    valid_until: AwareDatetime
    complete: StrictBool
    schema_verified: StrictBool
    emails: list[OriginalEmail]
    tasks: list[TaskEvidence]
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
    materials_validated: StrictBool | None
    history_reconciled: StrictBool | None
    duplicate_organization: StrictBool | None
    duplicate_network: StrictBool | None
    duplicate_recipient: StrictBool | None


class ReadOnlyPort(Protocol):
    def read(self) -> Evidence: ...


def facts(port: ReadOnlyPort, *, now: datetime, calendar: ProductionCalendar,
          paused: bool = True) -> Facts:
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
    for task in data.tasks:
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
    if (email.account_id != data.organization_id or not email.journal_binding_verified
            or not email.original_verified or email.status != "Sent" or email.date_sent is None
            or email.date_sent > now):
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
    return Facts(snapshot, calendar, set(), paused)
