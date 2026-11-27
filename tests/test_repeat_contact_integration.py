"""End-to-end synthetic P0 wiring; no transport or real CRM."""
import json
from datetime import timedelta
from unittest.mock import patch

import pytest

from lexradar.contact_admission import Queue
from lexradar.contact_calendar import load_calendar
from lexradar.contact_crm_adapter import facts
from lexradar.contact_queue_policy import Config, QueuePolicy
from lexradar.contact_reservation import Blocked, ReservationStore, State
from test_contact_calendar import data as calendar_data
from test_contact_crm_adapter import evidence as evidence, FakePort, NOW


@pytest.fixture(autouse=True)
def no_network():
    with patch("socket.socket", side_effect=AssertionError("network forbidden")):
        yield


@pytest.fixture
def chain(tmp_path, calendar_data, evidence):
    clock = [NOW]
    path = tmp_path / "calendar.json"
    path.write_text(json.dumps(calendar_data), encoding="utf-8")
    port = FakePort(evidence)
    config = [Config(False, True, False)]
    store = ReservationStore(tmp_path / "ledger.sqlite", clock=lambda: clock[0])
    store.initialize()

    def fresh():
        result = load_calendar(path, now=clock[0], sent_at=evidence.emails[0].date_sent,
                               approved={('synthetic', '1')})
        if result.calendar is None:
            raise Blocked(result.reason)
        return facts(port, now=clock[0], calendar=result.calendar, paused=False)

    policy = QueuePolicy(store, lambda: config[0], fresh, clock=lambda: clock[0])
    return policy, evidence, port, config, clock, path


def key(evidence, queue=Queue.LEGAL_RED_TEAM):
    return evidence.organization_id, evidence.selected_email_id, queue


def test_complete_chain_and_new_cycle(chain):
    policy, evidence, _, _, _, _ = chain
    assert policy.evaluate(Queue.LEGAL_RED_TEAM).allowed
    ticket = policy.reserve(key(evidence), "worker")
    with pytest.raises(Blocked, match="occupied"):
        policy.reserve(key(evidence), "other")
    running = policy.start(ticket)
    assert policy.check_processing(running).allowed
    effects = ["synthetic effect"]
    assert policy.store.finish(running, "effect_confirmed").state == State.COMPLETED
    assert effects == ["synthetic effect"]
    with pytest.raises(Blocked, match="occupied"):
        policy.reserve(key(evidence), "other")
    email = evidence.emails[0].model_copy(update={"id": "email-2"})
    evidence.emails.append(email)
    evidence.selected_email_id = email.id
    assert policy.reserve(key(evidence), "worker").state == State.RESERVED


@pytest.mark.parametrize("field", ["replied", "refused", "hold", "duplicate_recipient", "duplicate_network"])
def test_changed_evidence_stops_before_effect(chain, field):
    policy, evidence, _, _, _, _ = chain
    ticket = policy.reserve(key(evidence), "worker")
    setattr(evidence, field, True)
    with pytest.raises(Blocked):
        policy.start(ticket)
    assert policy.store.get(ticket.id).state == State.RESERVED


def test_pause_expiry_and_stale_owner(chain):
    policy, evidence, _, config, clock, _ = chain
    ticket = policy.reserve(key(evidence), "worker")
    config[0] = Config()
    with pytest.raises(Blocked):
        policy.start(ticket)
    config[0] = Config(False, True, False)
    clock[0] += timedelta(minutes=5)
    assert policy.store.expire(ticket).state == State.CANCELLED
    evidence.checked_at = clock[0]
    replacement = policy.reserve(key(evidence), "other")
    with pytest.raises(Blocked, match="stale"):
        policy.start(ticket)
    assert policy.store.get(replacement.id) == replacement


def test_lost_confirmation_unknown_and_reconciliation(chain):
    policy, evidence, _, _, clock, _ = chain
    running = policy.start(policy.reserve(key(evidence), "worker"))
    effects = ["synthetic effect"]
    clock[0] += timedelta(minutes=5)
    unknown = policy.store.expire(running)
    assert unknown.state == State.UNKNOWN and len(effects) == 1
    with pytest.raises(Blocked, match="UNKNOWN"):
        policy.reserve(key(evidence), "other")
    done = policy.store.reconcile(unknown, outcome="effect_confirmed", reviewer="operator",
                                  evidence_sha256="a" * 64)
    assert done.state == State.COMPLETED
    with pytest.raises(Blocked):
        policy.reserve(key(evidence), "other")


@pytest.mark.parametrize("failure", ["history", "calendar", "storage", "permission", "stale"])
def test_missing_prerequisites_block(chain, failure):
    policy, evidence, port, _, clock, path = chain
    if failure == "history":
        port.data = None
    elif failure == "calendar":
        path.unlink()
    elif failure == "storage":
        policy.store.path.unlink()
    elif failure == "permission":
        evidence.lawful_contact = False
    else:
        clock[0] += timedelta(hours=2)
    with pytest.raises(Blocked):
        policy.reserve(key(evidence), "worker")


def test_final_offer_stays_blocked(chain):
    policy, evidence, _, config, _, _ = chain
    config[0] = Config(False, True, True)
    assert policy.evaluate(Queue.FINAL_OFFER).reason == "third_contact_disabled"
    with pytest.raises(Blocked, match="third_contact_disabled"):
        policy.reserve(key(evidence, Queue.FINAL_OFFER), "worker")
