"""Offline repeat-contact policy. No storage, transport, or production callers."""

from datetime import date, datetime, timedelta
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
    """Explicit day-by-day calendar, including holidays and working Saturdays.

    No weekday fallback: missing dates block admission. Source is supplied by
    the caller; this module neither downloads nor certifies a calendar.
    """

    source: str = Field(min_length=1, pattern=r"\S")
    days: dict[date, StrictBool]


class Admission(Model):
    allowed: bool = False
    reason: str
    key: ContactKey
    attach_original_proposal: bool = False


def assess_contact(
    snapshot: ContactSnapshot,
    queue: Queue,
    *,
    now: datetime,
    calendar: ProductionCalendar,
    occupied: set[ContactKey] | None,
    paused: bool = True,
) -> Admission:
    """Assess one snapshot; repeat with fresh facts before any future dispatch.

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
    if queue == Queue.FINAL_OFFER:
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
    for field in ("binding_verified", "original_proposal_verified", "materials_validated",
                  "history_reconciled"):
        if getattr(snapshot, field) is not True:
            return decision("unconfirmed_" + field)
    if occupied is None:
        return decision("unknown_contact_history")
    if key in occupied:
        return decision("duplicate")
    sent = snapshot.proposal_sent_at
    if sent is None or sent > now:
        return decision("missing_or_future_actual_send")
    today = now.astimezone(MOSCOW).date()
    sent_day = sent.astimezone(MOSCOW).date()
    elapsed = (today - sent_day).days
    working_days = 0
    day = sent_day
    while day < today and working_days < 5:
        day += timedelta(days=1)
        if day not in calendar.days:
            return decision("unknown_production_calendar")
        working_days += calendar.days[day]
    if working_days < 5:
        return decision("before_five_working_days")
    return decision("eligible", allowed=True, attach=elapsed >= 15)
