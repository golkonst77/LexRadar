"""Synthetic evidence only; the adapter never contacts a real service."""
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from lexradar.contact_admission import Queue, assess_contact
from lexradar.contact_crm_adapter import Evidence, facts
from lexradar.contact_reservation import Blocked, ReservationStore, State
from test_contact_admission import calendar as calendar

NOW = datetime(2026, 11, 9, 12, tzinfo=UTC)


@pytest.fixture(autouse=True)
def no_network():
    with patch("socket.socket", side_effect=AssertionError("network forbidden")):
        yield


@pytest.fixture
def evidence():
    return Evidence(
        organization_id="org-1", selected_email_id="email-1", checked_at=NOW,
        valid_until=NOW + timedelta(hours=1), complete=True, schema_verified=True,
        emails=[dict(id="email-1", account_id="org-1", status="Sent",
                     date_sent=datetime(2026, 11, 2, 9, tzinfo=UTC),
                     journal_binding_verified=True, parent_type="Account", original_verified=True)],
        tasks=[dict(call_result="Не звонили", c_call_result=None, result_field="callResult",
                    followup_active=False)],
        replied=False, refused=False, consent_withdrawn=False, negotiating=False,
        contracted=False, undeliverable=False, prohibited=False, hold=False,
        local_followup_blocked=False, lawful_contact=True, permission_evidence="synthetic basis",
        materials_validated=True, history_reconciled=True, duplicate_organization=False,
        duplicate_network=False, duplicate_recipient=False,
    )


class FakePort:
    def __init__(self, data):
        self.data = data

    def read(self):
        if self.data is None:
            raise OSError("synthetic outage")
        return self.data


def get(data, calendar, now=NOW):
    return facts(FakePort(data), now=now, calendar=calendar, paused=False)


def allowed(data, calendar):
    value = get(data, calendar)
    return assess_contact(value.snapshot, Queue.LEGAL_RED_TEAM, now=NOW,
                          calendar=value.calendar, occupied=value.occupied, paused=value.paused)


def test_sent_draft_and_missing_binding(evidence, calendar):
    assert allowed(evidence, calendar).allowed
    evidence.emails[0].status = "Draft"
    with pytest.raises(Blocked, match="unconfirmed_original"):
        get(evidence, calendar)
    evidence.emails[0].status = "Sent"
    evidence.emails[0].journal_binding_verified = False
    with pytest.raises(Blocked, match="unconfirmed_original"):
        get(evidence, calendar)


@pytest.mark.parametrize("field", ["refused", "replied", "prohibited", "local_followup_blocked"])
def test_positive_blocks(evidence, calendar, field):
    setattr(evidence, field, True)
    with pytest.raises(Blocked, match=field):
        get(evidence, calendar)


@pytest.mark.parametrize("field", ["replied", "refused", "lawful_contact", "history_reconciled"])
def test_unknown_does_not_allow(evidence, calendar, field):
    setattr(evidence, field, None)
    assert not allowed(evidence, calendar).allowed


def test_no_legal_basis(evidence, calendar):
    evidence.permission_evidence = None
    assert not allowed(evidence, calendar).allowed
    evidence.permission_evidence = "synthetic personal data consent only"
    evidence.lawful_contact = None
    assert not allowed(evidence, calendar).allowed


def test_task_schema_and_conflict(evidence, calendar):
    evidence.tasks[0].result_field = "cCallResult"
    with pytest.raises(Blocked, match="unknown_task_result"):
        get(evidence, calendar)
    evidence.tasks[0].c_call_result = "Отказ"
    with pytest.raises(Blocked, match="conflicting_task_results"):
        get(evidence, calendar)
    evidence.tasks[0].call_result = None
    with pytest.raises(Blocked, match="legacy_followup"):
        get(evidence, calendar)


def test_ambiguous_and_new_cycle(evidence, calendar):
    email = evidence.emails[0].model_copy(deep=True)
    evidence.emails.append(email)
    with pytest.raises(Blocked, match="ambiguous"):
        get(evidence, calendar)
    email.id = "email-2"
    evidence.selected_email_id = "email-2"
    assert get(evidence, calendar).snapshot.proposal_cycle == "email-2"
    evidence.emails.clear()
    with pytest.raises(Blocked, match="ambiguous"):
        get(evidence, calendar)


@pytest.mark.parametrize("field", ["duplicate_organization", "duplicate_network", "duplicate_recipient"])
def test_duplicates_and_shared_recipient(evidence, calendar, field):
    setattr(evidence, field, True)
    with pytest.raises(Blocked, match="duplicate"):
        get(evidence, calendar)
    setattr(evidence, field, None)
    with pytest.raises(Blocked, match="unknown_duplicates"):
        get(evidence, calendar)


def test_stale_incomplete_schema_and_outage(evidence, calendar):
    with pytest.raises(Blocked, match="stale"):
        get(evidence, calendar, NOW + timedelta(hours=2))
    evidence.complete = False
    with pytest.raises(Blocked, match="incomplete"):
        get(evidence, calendar)
    evidence.complete = True
    evidence.schema_verified = False
    with pytest.raises(Blocked, match="unknown_schema"):
        get(evidence, calendar)
    with pytest.raises(Blocked, match="unavailable"):
        get(None, calendar)


def test_recheck_after_reservation_and_unknown(tmp_path, evidence, calendar):
    store = ReservationStore(tmp_path / "synthetic.sqlite", clock=lambda: NOW)
    store.initialize()
    port = FakePort(evidence)
    callback = lambda: facts(port, now=NOW, calendar=calendar, paused=False)
    key = ("org-1", "email-1", Queue.LEGAL_RED_TEAM)
    ticket = store.reserve(key, "worker", callback)
    evidence.refused = True
    with pytest.raises(Blocked, match="refused"):
        store.start(ticket, callback)
    assert store.get(ticket.id).state == State.RESERVED
    evidence.refused = False
    running = store.start(ticket, callback)
    unknown = store.finish(running, "uncertain")
    with pytest.raises(Blocked, match="UNKNOWN"):
        store.reserve(key, "worker", callback)
    assert store.get(unknown.id).state == State.UNKNOWN
