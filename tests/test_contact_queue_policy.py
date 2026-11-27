"""Synthetic policy checks; no external transport."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from itertools import product
from unittest.mock import patch

import pytest

from lexradar.contact_admission import Queue
from lexradar.contact_queue_policy import Config, QueuePolicy
from lexradar.contact_reservation import Blocked, Facts, ReservationStore, State
from test_contact_admission import calendar as calendar, facts as facts

NOW = datetime(2026, 11, 9, 12, tzinfo=UTC)


@pytest.fixture
def env(tmp_path, facts, calendar):
    facts.checked_at = NOW
    data = Facts(facts, calendar, set(), False)
    store = ReservationStore(tmp_path / "ledger.sqlite", clock=lambda: NOW)
    store.initialize()
    config = [Config(False, True, False)]
    policy = QueuePolicy(store, lambda: config[0], lambda: data, clock=lambda: NOW)
    return policy, data, config


def key(data, queue=Queue.LEGAL_RED_TEAM):
    return data.snapshot.organization_id, data.snapshot.proposal_cycle, queue


@pytest.mark.parametrize("paused,legal,final", list(product((False, True), repeat=3)))
def test_flags_and_hard_blocks(env, paused, legal, final):
    policy, data, config = env
    config[0] = Config(paused, legal, final)
    assert policy.evaluate(Queue.LEGAL_RED_TEAM).allowed == (not paused and legal)
    assert policy.evaluate(Queue.FINAL_OFFER).reason == "third_contact_disabled"
    assert policy.evaluate(Queue.PROPOSAL).reason == "primary_queue_unmanaged"
    assert policy.evaluate("other").reason == "unknown_queue"


def test_defaults_invalid_and_unavailable(env):
    policy, data, config = env
    config[0] = Config()
    assert policy.evaluate(Queue.LEGAL_RED_TEAM).reason == "global_paused"
    for invalid in (None, Config(False, 1, False), {}):
        config[0] = invalid
        assert not policy.evaluate(Queue.LEGAL_RED_TEAM).allowed
    policy.config = lambda: 1 / 0
    assert policy.evaluate(Queue.LEGAL_RED_TEAM).reason == "config_or_facts_unavailable"
    with pytest.raises(Blocked):
        policy.reserve(key(data), "worker")


def test_dry_run_and_restart(env):
    policy, data, _ = env
    with patch("socket.socket", side_effect=AssertionError("network forbidden")):
        assert policy.evaluate(Queue.LEGAL_RED_TEAM).allowed
        assert policy.evaluate(Queue.LEGAL_RED_TEAM).allowed
        ticket = policy.reserve(key(data), "worker")
        restarted = ReservationStore(policy.store.path, clock=lambda: NOW)
        assert restarted.get(ticket.id) == ticket
        with pytest.raises(Blocked, match="occupied"):
            policy.reserve(key(data), "other")
    assert policy.counts[("allowed", "eligible")] == 2
    assert all(data.snapshot.organization_id not in str(k) for k in policy.counts)


def test_pause_and_fact_change_before_start(env):
    policy, data, config = env
    ticket = policy.reserve(key(data), "worker")
    config[0] = Config()
    with pytest.raises(Blocked, match="global_paused"):
        policy.start(ticket)
    assert policy.store.get(ticket.id).state == State.RESERVED
    config[0] = Config(False, True, False)
    data.snapshot.replied = True
    with pytest.raises(Blocked, match="replied"):
        policy.start(ticket)
    assert policy.store.get(ticket.id).state == State.CANCELLED


def test_pause_after_intent_requires_reconciliation(env):
    policy, data, config = env
    running = policy.start(policy.reserve(key(data), "worker"))
    config[0] = Config()
    with pytest.raises(Blocked, match="reconciliation"):
        policy.check_processing(running)
    assert policy.store.get(running.id).state == State.UNKNOWN
    with pytest.raises(Blocked):
        policy.reserve(key(data), "other")


def test_unknown_history_and_time(env):
    policy, data, _ = env
    policy.facts = lambda: replace(data, occupied=None)
    assert policy.evaluate(Queue.LEGAL_RED_TEAM).reason == "unknown_contact_history"
    policy.facts = lambda: data
    policy.clock = lambda: None
    assert policy.evaluate(Queue.LEGAL_RED_TEAM).reason == "unknown_time_zone"


def test_concurrent_reservations(env):
    policy, data, _ = env

    def attempt(owner):
        try:
            return policy.reserve(key(data), owner).state
        except Blocked:
            return "blocked"

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(attempt, ("worker-1", "worker-2", "worker-3", "worker-4")))
    assert results.count(State.RESERVED) == 1
    assert results.count("blocked") == 3


def test_fact_error_does_not_enter_audit(env):
    policy, _, _ = env
    def broken():
        raise Blocked("private synthetic details")
    policy.facts = broken
    assert policy.evaluate(Queue.LEGAL_RED_TEAM).reason == "facts_unavailable"
    assert "private" not in str(policy.counts)
