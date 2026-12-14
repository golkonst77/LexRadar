"""Offline repeat-contact policy. No storage, transport, or production callers."""

from datetime import date, datetime
from enum import StrEnum
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, Field, StrictBool

from .models import Model

MOSCOW = ZoneInfo("Europe/Moscow")


class Queue(StrEnum):
    PROPOSAL = "proposal"
    LEGAL_RED_TEAM = "legal_red_team"
    FINAL_OFFER = "final_offer"


ContactKey = tuple[str, str, Queue]


class ContactSnapshot(Model):
    """Confirmed facts supplied by a future adapter; None always means unknown.

    Cycle identifies the original sent proposal, not just its template version.
    Contact permission must cover this recipient, purpose and repeat contact.
    """

    organization_id: str = Field(min_length=1, pattern=r"\S")
    proposal_cycle: str = Field(min_length=1, pattern=r"\S")
    checked_at: AwareDatetime
    valid_until: AwareDatetime
    proposal_sent_at: AwareDatetime | None = None
    second_sent_at: AwareDatetime | None = None
    lawful_contact: StrictBool | None = None
    permission_evidence: str | None = None
    replied: StrictBool | None = None
    refused: StrictBool | None = None
    consent_withdrawn: StrictBool | None = None
    negotiating: StrictBool | None = None
    contracted: StrictBool | None = None
    undeliverable: StrictBool | None = None
    prohibited: StrictBool | None = None
    hold: StrictBool | None = None
    legacy_followup_active: StrictBool | None = None
    binding_verified: StrictBool | None = None
    original_proposal_verified: StrictBool | None = None
    materials_validated: StrictBool | None = None
    # False includes unresolved operations; never retry an uncertain send.
    history_reconciled: StrictBool | None = None


class ProductionCalendar(Model):
    """Explicit day-by-day calendar for standalone validation."""

    source: str = Field(min_length=1, pattern=r"\S")
    days: dict[date, StrictBool]


def calendar_age(sent: datetime, now: datetime) -> int:
    return (now.astimezone(MOSCOW).date() - sent.astimezone(MOSCOW).date()).days


class Admission(Model):
    allowed: bool = False
    reason: str
    key: ContactKey
    attach_original_proposal: bool = False


def assess_contact_eligibility(
    snapshot: ContactSnapshot,
    queue: Queue,
    *,
    now: datetime,
    occupied: set[ContactKey] | None,
    paused: bool = True,
    simulate_final_offer: bool = False,
) -> Admission:
    """Assess contact eligibility independently of elapsed days and materials.

    occupied covers reserved/generating/draft/queued/sending/sent and uncertain
    operations. This is a pure check, not an atomic reservation or send permit.
    """
    queue = Queue(queue)
    key = (snapshot.organization_id, snapshot.proposal_cycle, queue)

    def decision(reason: str, *, allowed: bool = False, attach: bool = False) -> Admission:
        return Admission(allowed=allowed, reason=reason, key=key,
                         attach_original_proposal=attach)

    if queue == Queue.PROPOSAL:
        return decision("primary_queue_unmanaged")
    if queue == Queue.FINAL_OFFER and not simulate_final_offer:
        return decision("third_contact_disabled")
    if paused is not False:
        return decision("queue_paused")
    if now.tzinfo is None or now.utcoffset() is None:
        return decision("unknown_time_zone")
    if not snapshot.checked_at <= now <= snapshot.valid_until:
        return decision("stale_or_future_snapshot")
    for field in ("replied", "refused", "consent_withdrawn", "negotiating", "contracted",
                  "undeliverable", "prohibited", "hold", "legacy_followup_active"):
        value = getattr(snapshot, field)
        if value is not False:
            return decision(field if value is True else "unknown_" + field)
    if snapshot.lawful_contact is not True:
        return decision("lawful_contact_unconfirmed")
    if not snapshot.permission_evidence or not snapshot.permission_evidence.strip():
        return decision("missing_permission_evidence")
    for field in ("binding_verified", "original_proposal_verified",
                  "history_reconciled"):
        if getattr(snapshot, field) is not True:
            return decision("unconfirmed_" + field)
    if occupied is None:
        return decision("unknown_contact_history")
    if key in occupied:
        return decision("duplicate")
    sent = snapshot.second_sent_at if queue == Queue.FINAL_OFFER else snapshot.proposal_sent_at
    if sent is None or sent > now:
        return decision("missing_or_future_actual_send")
    attach = queue == Queue.LEGAL_RED_TEAM and calendar_age(sent, now) >= 15
    return decision("eligible", allowed=True, attach=attach)


def assess_contact(
    snapshot: ContactSnapshot,
    queue: Queue,
    *,
    now: datetime,
    occupied: set[ContactKey] | None,
    paused: bool = True,
    simulate_final_offer: bool = False,
) -> Admission:
    admission = assess_contact_eligibility(snapshot, queue, now=now, occupied=occupied,
                                           paused=paused, simulate_final_offer=simulate_final_offer)
    if not admission.allowed:
        return admission
    sent = snapshot.second_sent_at if queue == Queue.FINAL_OFFER else snapshot.proposal_sent_at
    if calendar_age(sent, now) < 5:
        return admission.model_copy(update={"allowed": False, "reason": "before_five_calendar_days"})
    if snapshot.materials_validated is not True:
        return admission.model_copy(update={"allowed": False, "reason": "unconfirmed_materials_validated"})
    return admission


INDIVIDUAL = "individual_business_correspondence"
OWNER_POSITION = "LexRadar v1.0"


def individual_review(review, queue, account_id, original_id, recipient, content_sha256):
    """Operator approval of this exact material set and recipient for one touch."""
    return isinstance(review, dict) and all((
        review.get("basis") == INDIVIDUAL,
        review.get("position") == OWNER_POSITION,
        review.get("stage") == queue.value,
        review.get("account_id") == account_id,
        review.get("original_email_id") == original_id,
        review.get("recipient") == recipient,
        review.get("content_sha256") == content_sha256,
        review.get("individual_content") is True,
        review.get("recipient_matches") is True,
        review.get("linked_to_original_proposal") is True,
        all(isinstance(review.get(key), str) and review[key].strip()
            for key in ("operator", "evidence_source")),
    ))
