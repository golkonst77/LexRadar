"""Synthetic local files/processes only. No real external operations."""

import multiprocessing
import os
import sqlite3
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from lexradar.contact_admission import Queue
from lexradar.contact_reservation import Blocked, Facts, ReservationStore, State
from test_contact_admission import calendar as calendar, facts as facts

NOW = datetime(2026, 11, 9, 12, tzinfo=UTC)
TTL = timedelta(minutes=5)


@pytest.fixture(autouse=True)
def no_network():
    with patch("socket.socket", side_effect=AssertionError("Network forbidden")):
        yield


@pytest.fixture
def env(tmp_path, facts, calendar):
    time = [NOW]
    store = ReservationStore(tmp_path / "synthetic.sqlite3", clock=lambda: time[0])
    store.initialize()
    facts.checked_at = NOW
    data = Facts(facts, calendar, set(), False)
    return store, data, time


def reserve(store, data, owner="worker-1"):
    key = data.snapshot.organization_id, data.snapshot.proposal_cycle, Queue.LEGAL_RED_TEAM
    return store.reserve(key, owner, lambda: data)


def _compete(path, data, barrier, owner):
    with patch("socket.socket", side_effect=AssertionError("Network forbidden")):
        barrier.wait(timeout=15)
        try:
            reserve(ReservationStore(path, clock=lambda: NOW), data, owner)
        except Blocked as exc:
            if str(exc) != "contact_occupied_RESERVED":
                raise
            raise SystemExit(7)


def _crash(path, data, stage):
    with patch("socket.socket", side_effect=AssertionError("Network forbidden")):
        store = ReservationStore(path, clock=lambda: NOW)
        ticket = reserve(store, data)
        if stage == "uncommitted_intent":
            event = store._event

            def crash_before_commit(db, row, **kwargs):
                event(db, row, **kwargs)
                os._exit(23)

            store._event = crash_before_commit
        if stage != "reserved":
            ticket = store.start(ticket, lambda: data)
        if stage == "confirmed":
            store.finish(ticket, "effect_confirmed")
        if stage == "effect_without_ack":
            # Synthetic external sink: proves effect occurred without ledger confirmation.
            with open(str(path) + ".effect", "xb") as sink:
                sink.write(b"synthetic-effect")
                sink.flush()
                os.fsync(sink.fileno())
        os._exit(23)


def run_process(target, *args):
    process = multiprocessing.get_context("spawn").Process(target=target, args=args)
    process.start()
    process.join(20)
    if process.is_alive():
        process.kill()
        process.join()
        pytest.fail("Child process timed out")
    return process.exitcode


def test_reserve_duplicate_restart_and_audit(env):
    store, data, _ = env
    ticket = reserve(store, data)
    assert ticket.state == State.RESERVED
    assert ticket.owner == "worker-1" and ticket.attempt
    assert datetime.fromisoformat(ticket.created_at).utcoffset() == timedelta(0)
    with pytest.raises(Blocked, match="occupied"):
        reserve(store, data)
    restarted = ReservationStore(store.path)
    assert restarted.get(ticket.id) == ticket
    assert restarted.history(ticket.id)[0]["reason"] == "admitted"
    assert store.path.stat().st_mode & 0o777 == 0o600


def test_concurrent_processes_have_one_winner(env):
    store, data, _ = env
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(6)
    processes = [ctx.Process(target=_compete, args=(store.path, data, barrier, f"worker-{i}"))
                 for i in range(6)]
    try:
        for process in processes:
            process.start()
        for process in processes:
            process.join(20)
        assert sorted(p.exitcode for p in processes) == [0, 7, 7, 7, 7, 7]
    finally:
        for process in processes:
            if process.is_alive():
                process.kill()
                process.join()
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT count(*) FROM reservations").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM events").fetchone()[0] == 6
        assert db.execute("SELECT count(*) FROM events WHERE reason='admitted'").fetchone()[0] == 1


@pytest.mark.parametrize("field", ["organization_id", "proposal_cycle"])
def test_independent_keys(env, field):
    store, data, _ = env
    first = reserve(store, data)
    other = replace(data, snapshot=data.snapshot.model_copy(update={field: "synthetic-other"}))
    second = reserve(store, other)
    assert first.id != second.id and first.key != second.key


@pytest.mark.parametrize(("queue", "reason"), [
    (Queue.PROPOSAL, "primary_queue_unmanaged"),
    (Queue.FINAL_OFFER, "third_contact_disabled"),
])
def test_other_queues_never_bypass_admission(env, queue, reason):
    store, data, _ = env
    first = reserve(store, data)
    with pytest.raises(Blocked, match=reason):
        store.reserve((*first.key[:2], queue), "worker-2", lambda: data)
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT count(*) FROM reservations").fetchone()[0] == 1
        assert db.execute("SELECT reason FROM events ORDER BY sequence DESC").fetchone()[0] == reason


@pytest.mark.parametrize("stage", ["reserved", "uncommitted_intent", "intent",
                                  "effect_without_ack", "confirmed"])
def test_actual_process_crash_boundaries(env, stage):
    store, data, time = env
    assert run_process(_crash, store.path, data, stage) == 23
    with sqlite3.connect(store.path) as db:
        identifier = db.execute("SELECT id FROM reservations").fetchone()[0]
    ticket = store.get(identifier)
    time[0] += TTL
    if stage == "confirmed":
        assert ticket.state == State.COMPLETED
        with pytest.raises(Blocked):
            store.expire(ticket)
    else:
        expired = store.expire(ticket)
        if stage in ("reserved", "uncommitted_intent"):
            assert expired.state == State.CANCELLED
            assert reserve(store, data, "worker-new").attempt != ticket.attempt
            with pytest.raises(Blocked, match="stale"):
                store.start(ticket, lambda: data)
        else:
            assert expired.state == State.UNKNOWN
            with pytest.raises(Blocked, match="occupied_UNKNOWN"):
                reserve(store, data, "worker-new")
            with pytest.raises(Blocked):
                store.finish(ticket, "effect_confirmed")
    if stage == "effect_without_ack":
        assert store.path.with_suffix(".sqlite3.effect").read_bytes() == b"synthetic-effect"


@pytest.mark.parametrize("field", ["replied", "refused", "consent_withdrawn", "prohibited"])
def test_stop_after_reservation(env, field):
    store, data, _ = env
    ticket = reserve(store, data)
    setattr(data.snapshot, field, True)
    with pytest.raises(Blocked, match=field):
        store.start(ticket, lambda: data)
    assert store.get(ticket.id).state == State.CANCELLED
    assert store.history(ticket.id)[-1]["reason"] == field
    with pytest.raises(Blocked, match=field):
        reserve(store, data)


@pytest.mark.parametrize("change", ["pause", "history", "occupied", "stale", "old_snapshot"])
def test_recheck_current_facts(env, change):
    store, data, time = env
    ticket = reserve(store, data)
    if change == "pause":
        data = replace(data, paused=True)
    elif change == "history":
        data = replace(data, occupied=None)
    elif change == "occupied":
        data = replace(data, occupied={ticket.key})
    elif change == "stale":
        data.snapshot.valid_until = NOW - timedelta(seconds=1)
    else:
        data.snapshot.checked_at = NOW - timedelta(seconds=1)
    calls = []

    def fresh():
        calls.append(True)
        return data

    with pytest.raises(Blocked):
        store.start(ticket, fresh)
    assert calls == [True] and store.get(ticket.id).state == State.CANCELLED


def test_original_attachment_reassessed_at_day_fifteen(env):
    store, data, time = env
    time[0] = datetime(2026, 11, 16, 20, 59, tzinfo=UTC)
    ticket = reserve(store, data)
    assert not ticket.attach_original_proposal
    time[0] += timedelta(minutes=1)
    data.snapshot.checked_at = time[0]
    running = store.start(ticket, lambda: data)
    assert running.attach_original_proposal


def test_callback_exception_and_key_mismatch_fail_closed(env):
    store, data, _ = env
    ticket = reserve(store, data)

    def broken():
        raise RuntimeError("synthetic failure")

    with pytest.raises(RuntimeError):
        store.start(ticket, broken)
    other = replace(data, snapshot=data.snapshot.model_copy(update={"organization_id": "other"}))
    with pytest.raises(Blocked, match="key_mismatch"):
        store.start(ticket, lambda: other)
    assert store.get(ticket.id) == ticket


def unknown(store, data):
    return store.finish(store.start(reserve(store, data), lambda: data), "uncertain")


@pytest.mark.parametrize(("outcome", "state"), [
    ("no_effect_confirmed", State.FAILED),
    ("effect_confirmed", State.COMPLETED),
    ("uncertain", State.UNKNOWN),
])
def test_documented_reconciliation_and_retry(env, outcome, state):
    store, data, _ = env
    ticket = unknown(store, data)
    with pytest.raises(Blocked):
        reserve(store, data)
    with pytest.raises(Blocked):
        store.cancel(ticket)
    if outcome == "no_effect_confirmed":
        with pytest.raises(Blocked, match="not_confirmed_stopped"):
            store.reconcile(ticket, outcome=outcome, reviewer="operator-1",
                            evidence_sha256="a" * 64)
    result = store.reconcile(ticket, outcome=outcome, reviewer="operator-1",
                             evidence_sha256="a" * 64, attempt_stopped=True)
    assert result.state == state
    event = store.history(ticket.id)[-1]
    assert (event["reviewer"], event["evidence_sha256"], event["outcome"]) == (
        "operator-1", "a" * 64, outcome)
    with pytest.raises(Blocked, match="stale"):
        store.reconcile(ticket, outcome=outcome, reviewer="operator-1",
                        evidence_sha256="a" * 64, attempt_stopped=True)
    if state == State.FAILED:
        data.snapshot.replied = True
        with pytest.raises(Blocked, match="replied"):
            reserve(store, data, "worker-2")
        data.snapshot.replied = False
        next_attempt = reserve(store, data, "worker-2")
        assert next_attempt.id == ticket.id and next_attempt.attempt != ticket.attempt
        with pytest.raises(Blocked, match="stale"):
            store.finish(ticket, "effect_confirmed")
    else:
        with pytest.raises(Blocked):
            reserve(store, data)


def test_completed_is_terminal_and_invalid_transitions(env):
    store, data, _ = env
    ticket = reserve(store, data)
    with pytest.raises(Blocked, match="invalid_transition"):
        store.finish(ticket, "effect_confirmed")
    with pytest.raises(Blocked):
        store.reconcile(ticket, outcome="no_effect_confirmed", reviewer="op",
                        evidence_sha256="a" * 64, attempt_stopped=True)
    running = store.start(ticket, lambda: data)
    with pytest.raises(Blocked):
        store.start(running, lambda: data)
    with pytest.raises(Blocked):
        store.cancel(running)
    with pytest.raises(ValueError):
        store.finish(running, "no_effect_confirmed")
    done = store.finish(running, "effect_confirmed")
    for operation in [lambda: reserve(store, data), lambda: store.cancel(done),
                      lambda: store.finish(done, "uncertain"), lambda: store.expire(done),
                      lambda: store.reconcile(done, outcome="no_effect_confirmed",
                                              reviewer="op", evidence_sha256="a" * 64,
                                              attempt_stopped=True)]:
        with pytest.raises(Blocked):
            operation()


def test_expiry_never_turns_processing_into_retry(env):
    store, data, time = env
    ticket = reserve(store, data)
    with pytest.raises(Blocked, match="not_expired"):
        store.expire(ticket)
    running = store.start(ticket, lambda: data)
    time[0] += TTL
    with pytest.raises(Blocked, match="processing_expired"):
        store.finish(running, "effect_confirmed")
    assert store.get(ticket.id).state == State.UNKNOWN
    with pytest.raises(Blocked):
        reserve(store, data)


def test_expired_reserved_cannot_start_and_fences_old_owner(env):
    store, data, time = env
    ticket = reserve(store, data)
    time[0] += TTL
    with pytest.raises(Blocked, match="reservation_expired"):
        store.start(ticket, lambda: data)
    next_attempt = reserve(store, data, "worker-2")
    for action in [lambda: store.cancel(ticket), lambda: store.start(ticket, lambda: data),
                   lambda: store.expire(ticket), lambda: store.finish(ticket, "effect_confirmed")]:
        with pytest.raises(Blocked, match="stale"):
            action()
    assert store.get(ticket.id) == next_attempt


@pytest.mark.parametrize("failure", ["missing", "corrupt", "locked", "read_only"])
def test_storage_unavailable_blocks_without_recreation(env, failure):
    store, data, _ = env
    ticket = reserve(store, data)
    lock = None
    if failure == "missing":
        store.path.unlink()
    elif failure == "corrupt":
        store.path.write_bytes(b"synthetic-corruption")
    elif failure == "locked":
        lock = sqlite3.connect(store.path)
        lock.execute("BEGIN EXCLUSIVE")
    else:
        # Deterministic write failure even when tests run with elevated OS privileges.
        original = sqlite3.connect

        def read_only(*args, **kwargs):
            db = original(*args, **kwargs)
            db.execute("PRAGMA query_only=ON")
            return db

    try:
        with patch("sqlite3.connect", read_only) if failure == "read_only" else nullcontext():
            with pytest.raises(Blocked, match="storage_unavailable"):
                store.start(ticket, lambda: data)
    finally:
        if lock:
            lock.close()
    if failure == "missing":
        assert not store.path.exists()


def test_event_write_failure_rolls_back_state(env):
    store, data, _ = env
    ticket = reserve(store, data)
    with sqlite3.connect(store.path) as db:
        db.execute("""CREATE TRIGGER synthetic_event_failure BEFORE INSERT ON events
            BEGIN SELECT RAISE(ABORT, 'synthetic disk failure'); END""")
    with pytest.raises(Blocked, match="storage_unavailable"):
        store.start(ticket, lambda: data)
    assert store.get(ticket.id) == ticket


def test_validation_default_pause_and_no_pii_persistence(env):
    store, data, time = env
    with pytest.raises(Blocked, match="queue_paused"):
        reserve(store, Facts(data.snapshot, data.calendar, set()))
    with pytest.raises(ValueError):
        reserve(store, data, "email@example.invalid")
    ticket = reserve(store, data)
    with pytest.raises(Blocked):
        store.initialize()
    with pytest.raises(ValueError):
        store.start(ticket, lambda: data, ttl=timedelta(0))
    with pytest.raises(Blocked, match="stale"):
        store.cancel(replace(ticket, owner="other-worker"))
    time[0] -= timedelta(seconds=1)
    with pytest.raises(Blocked, match="clock_regressed"):
        store.cancel(ticket)
    time[0] = NOW.replace(tzinfo=None)
    with pytest.raises(Blocked, match="unknown_time_zone"):
        store.start(ticket, lambda: data)
    assert b"synthetic permission record" not in store.path.read_bytes()


@pytest.mark.parametrize(("reviewer", "evidence"), [("", "a" * 64), ("op", ""),
                                                       ("op", "not-a-hash")])
def test_reconciliation_needs_evidence(env, reviewer, evidence):
    store, data, _ = env
    ticket = unknown(store, data)
    with pytest.raises(ValueError):
        store.reconcile(ticket, outcome="no_effect_confirmed", reviewer=reviewer,
                        evidence_sha256=evidence)
    assert store.get(ticket.id) == ticket
