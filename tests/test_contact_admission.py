"""Synthetic facts only; no production state, API, or transport."""

from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from lexradar.contact_admission import (
    ContactSnapshot,
    ProductionCalendar,
    Queue,
    assess_contact,
)


@pytest.fixture(autouse=True)
def no_network():
    with patch("socket.socket", side_effect=AssertionError("Network forbidden")):
        yield


@pytest.fixture
def facts():
    return ContactSnapshot(
        organization_id="synthetic-organization", proposal_cycle="synthetic-sent-email-1",
        checked_at=datetime(2026, 11, 1, tzinfo=UTC),
        valid_until=datetime(2026, 12, 1, tzinfo=UTC),
        proposal_sent_at=datetime(2026, 11, 2, 9, tzinfo=UTC),
        lawful_contact=True, permission_evidence="synthetic permission record",
        replied=False, refused=False, consent_withdrawn=False, negotiating=False,
        contracted=False, undeliverable=False, prohibited=False, hold=False,
        legacy_followup_active=False, binding_verified=True,
        original_proposal_verified=True, materials_validated=True, history_reconciled=True,
    )


@pytest.fixture
def calendar():
    # Synthetic calendar, not an assertion about real Russian holidays.
    start = date(2026, 11, 1)
    return ProductionCalendar(source="synthetic fixture", days={
        start + timedelta(days=i): (start + timedelta(days=i)).weekday() < 5
        for i in range(40)
    })


def assess(facts, calendar, day=9, **kwargs):
    return assess_contact(facts, Queue.LEGAL_RED_TEAM,
                          now=datetime(2026, 11, day, 12, tzinfo=UTC),
                          calendar=calendar, occupied=kwargs.pop("occupied", set()),
                          paused=kwargs.pop("paused", False), **kwargs)


@pytest.mark.parametrize(("day", "allowed"), [(6, False), (8, False), (9, True)])
def test_four_five_working_days_and_weekend(facts, calendar, day, allowed):
    assert assess(facts, calendar, day).allowed is allowed


def test_send_day_is_zero(facts, calendar):
    assert assess(facts, calendar, 2).reason == "before_five_working_days"


def test_holiday_and_transferred_saturday(facts, calendar):
    calendar.days[date(2026, 11, 4)] = False
    assert not assess(facts, calendar).allowed
    calendar.days[date(2026, 11, 7)] = True
    assert assess(facts, calendar).allowed


@pytest.mark.parametrize(("day", "attach"), [(16, False), (17, True), (27, True)])
def test_fourteen_fifteen_calendar_days(facts, calendar, day, attach):
    result = assess(facts, calendar, day)
    assert result.allowed
    assert result.attach_original_proposal is attach


def test_moscow_day_boundaries(facts, calendar):
    facts.proposal_sent_at = datetime(2026, 11, 1, 21, 30, tzinfo=UTC)  # Nov 2 MSK
    before = assess_contact(facts, Queue.LEGAL_RED_TEAM,
                            now=datetime(2026, 11, 16, 20, 59, tzinfo=UTC),
                            calendar=calendar, occupied=set(), paused=False)
    after = assess_contact(facts, Queue.LEGAL_RED_TEAM,
                           now=datetime(2026, 11, 16, 21, tzinfo=UTC),
                           calendar=calendar, occupied=set(), paused=False)
    assert before.allowed and not before.attach_original_proposal
    assert after.allowed and after.attach_original_proposal


@pytest.mark.parametrize("field", [
    "replied", "refused", "consent_withdrawn", "negotiating", "contracted",
    "undeliverable", "prohibited", "hold", "legacy_followup_active",
])
@pytest.mark.parametrize("value", [True, None])
def test_stop_signals_and_unknowns(facts, calendar, field, value):
    setattr(facts, field, value)
    assert not assess(facts, calendar).allowed


@pytest.mark.parametrize("field", [
    "lawful_contact", "binding_verified", "original_proposal_verified",
    "materials_validated", "history_reconciled",
])
@pytest.mark.parametrize("value", [False, None])
def test_required_confirmations(facts, calendar, field, value):
    setattr(facts, field, value)
    assert not assess(facts, calendar).allowed


@pytest.mark.parametrize("evidence", [None, "", "   "])
def test_public_email_does_not_prove_permission(facts, calendar, evidence):
    facts.permission_evidence = evidence
    assert assess(facts, calendar).reason == "missing_permission_evidence"


def test_incomplete_calendar_blocks(facts, calendar):
    del calendar.days[date(2026, 11, 4)]
    assert assess(facts, calendar).reason == "unknown_production_calendar"


@pytest.mark.parametrize("sent", [None, datetime(2026, 11, 10, tzinfo=UTC)])
def test_missing_future_actual_send(facts, calendar, sent):
    facts.proposal_sent_at = sent
    assert assess(facts, calendar).reason == "missing_or_future_actual_send"


def test_stale_and_future_snapshots(facts, calendar):
    facts.valid_until = datetime(2026, 11, 8, tzinfo=UTC)
    assert assess(facts, calendar).reason == "stale_or_future_snapshot"
    facts.valid_until = datetime(2026, 12, 1, tzinfo=UTC)
    facts.checked_at = datetime(2026, 11, 10, tzinfo=UTC)
    assert assess(facts, calendar).reason == "stale_or_future_snapshot"


def test_deduplication_and_unknown_outcome(facts, calendar):
    first = assess(facts, calendar)
    occupied = {first.key}
    assert assess(facts, calendar, occupied=occupied).reason == "duplicate"
    assert occupied == {first.key}
    assert assess(facts, calendar, occupied=None).reason == "unknown_contact_history"
    facts.history_reconciled = False
    assert not assess(facts, calendar).allowed


def test_key_separates_cycle_organization_and_queue(facts, calendar):
    first = assess(facts, calendar)
    facts.proposal_cycle = "synthetic-sent-email-2"
    assert assess(facts, calendar, occupied={first.key}).allowed
    facts.proposal_cycle = first.key[1]
    facts.organization_id = "other-synthetic-organization"
    assert assess(facts, calendar, occupied={first.key}).allowed
    facts.organization_id = first.key[0]
    assert assess(facts, calendar, occupied={(*first.key[:2], Queue.FINAL_OFFER)}).allowed


@pytest.mark.parametrize(("queue", "reason"), [
    (Queue.PROPOSAL, "primary_queue_unmanaged"),
    (Queue.FINAL_OFFER, "third_contact_disabled"),
])
def test_other_queues_cannot_be_authorized(facts, calendar, queue, reason):
    result = assess_contact(facts, queue, now=datetime(2026, 11, 27, tzinfo=UTC),
                            calendar=calendar, occupied=set(), paused=False)
    assert not result.allowed and result.reason == reason


def test_pause_default_and_recheck(facts, calendar):
    assert assess(facts, calendar).allowed
    assert not assess(facts, calendar, paused=True).allowed
    assert not assess_contact(facts, Queue.LEGAL_RED_TEAM,
                              now=datetime(2026, 11, 9, tzinfo=UTC),
                              calendar=calendar, occupied=set()).allowed
    facts.replied = True
    assert assess(facts, calendar).reason == "replied"


def test_validation_and_naive_time(facts, calendar):
    with pytest.raises(ValidationError):
        facts.lawful_contact = "yes"
    with pytest.raises(ValidationError):
        facts.proposal_sent_at = datetime(2026, 11, 2)
    with pytest.raises(ValidationError):
        ProductionCalendar(source="synthetic", days={date(2026, 11, 2): "false"})
    result = assess_contact(facts, Queue.LEGAL_RED_TEAM, now=datetime(2026, 11, 9),
                            calendar=calendar, occupied=set(), paused=False)
    assert result.reason == "unknown_time_zone"
