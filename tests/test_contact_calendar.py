"""Synthetic calendar only; no real holiday assertions or external services."""

import json
from datetime import UTC, date, datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from lexradar.contact_admission import Queue, assess_contact
from lexradar.contact_calendar import load_calendar
from lexradar.contact_reservation import Blocked, Facts, ReservationStore
from test_contact_admission import facts as facts


@pytest.fixture(autouse=True)
def no_network():
    with patch("socket.socket", side_effect=AssertionError("Network forbidden")):
        yield


@pytest.fixture
def data():
    start = date(2026, 11, 2)
    days = {str(start + timedelta(days=i)): (start + timedelta(days=i)).weekday() < 5
            for i in range(15)}
    days["2026-11-04"] = False  # Synthetic holiday.
    days["2026-11-07"] = True  # Synthetic transferred Saturday.
    return dict(source="synthetic", version="1", valid_from="2026-11-01",
                valid_until="2026-11-16", coverage_start="2026-11-02",
                coverage_end="2026-11-16", days=days)


def load(tmp_path, data, *, now=None, sent=None, approved=None):
    path = tmp_path / "synthetic.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return load_calendar(path, now=now or datetime(2026, 11, 9, tzinfo=UTC),
                         sent_at=sent or datetime(2026, 11, 2, 9, tzinfo=UTC),
                         approved={('synthetic', '1')} if approved is None else approved)


def test_holiday_saturday_and_admission(tmp_path, data, facts):
    result = load(tmp_path, data)
    assert result.reason == "ok"
    def assess(now):
        return assess_contact(facts, Queue.LEGAL_RED_TEAM, now=now, calendar=result.calendar,
                              occupied=set(), paused=False)
    assert assess(datetime(2026, 11, 6, 20, 59, tzinfo=UTC)).reason == "before_five_working_days"
    assert assess(datetime(2026, 11, 6, 21, tzinfo=UTC)).reason == "before_five_working_days"
    assert assess(datetime(2026, 11, 8, 20, 59, tzinfo=UTC)).reason == "before_five_working_days"
    assert assess(datetime(2026, 11, 8, 21, tzinfo=UTC)).allowed
    data["days"]["2026-11-07"] = False
    cal = load(tmp_path, data).calendar
    assert assess_contact(facts, Queue.LEGAL_RED_TEAM, now=datetime(2026, 11, 8, 21, tzinfo=UTC),
                          calendar=cal, occupied=set(), paused=False).reason == "before_five_working_days"


def test_offsets_and_validity_boundary(tmp_path, data):
    now = datetime(2026, 11, 16, 20, 59, tzinfo=UTC)
    sent = datetime(2026, 11, 2, 12, tzinfo=timezone(timedelta(hours=3)))
    assert load(tmp_path, data, now=now, sent=sent).reason == "ok"
    assert load(tmp_path, data, now=now.astimezone(timezone(timedelta(hours=-7))), sent=sent).reason == "ok"
    assert load(tmp_path, data, now=now + timedelta(minutes=1), sent=sent).reason == "calendar_not_current"
    assert load(tmp_path, data, now=now.replace(tzinfo=None)).reason == "unknown_time_zone"
    assert load(tmp_path, data, sent=sent.replace(tzinfo=None)).reason == "unknown_time_zone"


@pytest.mark.parametrize("change,reason", [
    (lambda d: d['days'].pop('2026-11-04'), 'incomplete_calendar'),
    (lambda d: d.update(coverage_end='2026-11-08'), 'invalid_calendar'),
    (lambda d: d['days'].update({'2026-11-04': 'false'}), 'invalid_calendar'),
    (lambda d: d.update(valid_until='2026-02-30'), 'invalid_calendar'),
    (lambda d: d.update(source='unknown'), 'unknown_source'),
    (lambda d: d.update(valid_from='2026-11-10'), 'calendar_not_current'),
])
def test_rejections(tmp_path, data, change, reason):
    change(data)
    result = load(tmp_path, data)
    assert result.calendar is None and result.reason == reason


def test_coverage_and_invalid_json(tmp_path, data):
    data['coverage_end'] = '2026-11-08'
    data['days'] = {k: v for k, v in data['days'].items() if k <= '2026-11-08'}
    assert load(tmp_path, data).reason == 'insufficient_coverage'
    path = tmp_path / 'bad.json'
    path.write_text('{"source":"x","source":"y"}')
    assert load_calendar(path, now=datetime.now(UTC), sent_at=datetime.now(UTC), approved=set()).reason in {'invalid_calendar', 'future_send'}
    assert load_calendar(tmp_path / 'missing', now=datetime(2026, 1, 1, tzinfo=UTC),
                         sent_at=datetime(2026, 1, 1, tzinfo=UTC), approved=set()).reason == 'invalid_calendar'


def test_reservation_uses_adapted_calendar(tmp_path, data, facts):
    now = datetime(2026, 11, 9, tzinfo=UTC)
    calendar = load(tmp_path, data, now=now).calendar
    store = ReservationStore(tmp_path / 'ledger.sqlite', clock=lambda: now)
    store.initialize()
    key = (facts.organization_id, facts.proposal_cycle, Queue.LEGAL_RED_TEAM)
    reservation = store.reserve(key, 'synthetic-owner', lambda: Facts(facts, calendar, set(), False))
    assert reservation.state == 'RESERVED'
    with pytest.raises(Blocked, match='contact_occupied'):
        store.reserve(key, 'other', lambda: Facts(facts, calendar, set(), False))
