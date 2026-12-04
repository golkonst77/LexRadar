"""Isolated local reservation ledger. No transport or production callers."""

import json
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import astuple, dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from uuid import uuid4

from .contact_admission import ContactKey, ContactSnapshot, Queue, assess_contact


class State(StrEnum):
    RESERVED = "RESERVED"
    PROCESSING = "PROCESSING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"
    CANCELLED = "CANCELLED"


class Blocked(RuntimeError):
    """No permission to perform an external operation (including storage failure)."""


TOUCH_NUMBER = {Queue.LEGAL_RED_TEAM: 2, Queue.FINAL_OFFER: 3}


@dataclass(frozen=True)
class Facts:
    snapshot: ContactSnapshot
    occupied: set[ContactKey] | None
    paused: bool = True


@dataclass(frozen=True)
class Reservation:
    id: str
    organization_id: str
    proposal_cycle: str
    queue: str
    owner: str
    attempt: str
    revision: int
    state: str
    created_at: str
    updated_at: str
    expires_at: str
    reason: str
    attach_original_proposal: int

    @property
    def key(self):
        return self.organization_id, self.proposal_cycle, Queue(self.queue)


def _utcnow():
    return datetime.now(UTC)


def _identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value):
        raise ValueError("Opaque identifier required")
    return value


class ReservationStore:
    """One shared SQLite file on a local durable filesystem, explicitly initialized.

    facts() is called inside the write transaction; it must provide fresh facts,
    not perform any external mutation. Callers must fail closed on ANY exception.
    A returned PROCESSING record marks persisted intent, not exactly-once delivery.
    """

    def __init__(self, path, *, clock=_utcnow, simulate_final_offer=False):
        self.path = Path(path).absolute()
        self.clock = clock
        self.simulate_final_offer = simulate_final_offer

    def _now(self):
        value = self.clock()
        if value.tzinfo is None or value.utcoffset() is None:
            raise Blocked("unknown_time_zone")
        return value.astimezone(UTC)

    @contextmanager
    def _db(self):
        # mode=rw prevents silent creation of an empty ledger after file loss.
        db = None
        try:
            db = sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=2)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except (sqlite3.Error, OSError):
            raise Blocked("storage_unavailable") from None
        finally:
            if db is not None:
                db.close()  # Uncommitted changes are rolled back, including events.

    def initialize(self):
        """Explicit provisioning only; refuses to replace ANY existing path."""
        try:
            with self.path.open("xb"):
                self.path.chmod(0o600)
            with self._db() as db:
                db.execute("""CREATE TABLE reservations (
                    id TEXT PRIMARY KEY, organization_id TEXT NOT NULL,
                    proposal_cycle TEXT NOT NULL, queue TEXT NOT NULL
                        CHECK(queue IN ('legal_red_team', 'final_offer')),
                    owner TEXT NOT NULL, attempt TEXT NOT NULL, revision INTEGER NOT NULL,
                    state TEXT NOT NULL CHECK(state IN
                        ('RESERVED','PROCESSING','COMPLETED','FAILED','UNKNOWN','CANCELLED')),
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL, reason TEXT NOT NULL,
                    attach_original_proposal INTEGER NOT NULL,
                    UNIQUE(organization_id, proposal_cycle, queue))""")
                db.execute("""CREATE TABLE events (
                    sequence INTEGER PRIMARY KEY, reservation_id TEXT NOT NULL,
                    organization_id TEXT NOT NULL, proposal_cycle TEXT NOT NULL,
                    queue TEXT NOT NULL, at TEXT NOT NULL, state TEXT NOT NULL,
                    reason TEXT NOT NULL, owner TEXT NOT NULL, attempt TEXT NOT NULL,
                    revision INTEGER NOT NULL, reviewer TEXT, evidence_sha256 TEXT,
                    outcome TEXT)""")
                db.execute("""CREATE TABLE touch_journal (
                    organization_id TEXT NOT NULL, original_email_id TEXT NOT NULL,
                    touch_number INTEGER NOT NULL CHECK(touch_number IN (2, 3)),
                    status TEXT NOT NULL CHECK(status IN
                        ('PLAN','WAIT','HOLD','EXCLUDED','CANCEL_PENDING','SENT')),
                    planned_at TEXT CHECK(status != 'PLAN' OR planned_at IS NOT NULL),
                    sent_at TEXT CHECK(status != 'SENT' OR sent_at IS NOT NULL),
                    crm_email_id TEXT, documents TEXT NOT NULL, reason TEXT,
                    PRIMARY KEY(organization_id, original_email_id, touch_number))""")
        except OSError:
            raise Blocked("storage_unavailable") from None

    def _event(self, db, row, *, reviewer=None, evidence=None, outcome=None):
        db.execute("""INSERT INTO events(reservation_id,organization_id,proposal_cycle,
            queue,at,state,reason,owner,attempt,revision,reviewer,evidence_sha256,outcome)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (row.id, *row.key, row.updated_at, row.state, row.reason, row.owner,
                    row.attempt, row.revision, reviewer, evidence, outcome))

    def _get(self, db, identifier):
        row = db.execute("SELECT * FROM reservations WHERE id=?", (identifier,)).fetchone()
        if row is None:
            raise Blocked("reservation_missing")
        return Reservation(**row)

    def _owned(self, db, expected, states):
        row = self._get(db, expected.id)
        if ((row.owner, row.attempt, row.revision) !=
                (expected.owner, expected.attempt, expected.revision)):
            raise Blocked("stale_owner_or_revision")
        if row.state not in states:
            raise Blocked("invalid_transition")
        return row

    def _change(self, db, row, state, reason, now, *, owner=None, attempt=None,
                expires=None, attach=None, reviewer=None, evidence=None, outcome=None):
        if now < datetime.fromisoformat(row.updated_at):
            raise Blocked("clock_regressed")
        changed = db.execute("""UPDATE reservations SET state=?, reason=?, updated_at=?,
            owner=?, attempt=?, revision=revision+1, expires_at=?, attach_original_proposal=?
            WHERE id=? AND owner=? AND attempt=? AND revision=? AND state=?""",
                             (state, reason, now.isoformat(), owner or row.owner,
                              attempt or row.attempt, expires or row.expires_at,
                              row.attach_original_proposal if attach is None else int(attach),
                              row.id, row.owner, row.attempt, row.revision, row.state))
        if changed.rowcount != 1:
            raise Blocked("stale_owner_or_revision")
        result = self._get(db, row.id)
        self._event(db, result, reviewer=reviewer, evidence=evidence, outcome=outcome)
        return result

    def _assess(self, key, facts, now):
        if (facts.snapshot.organization_id, facts.snapshot.proposal_cycle) != key[:2]:
            raise Blocked("snapshot_key_mismatch")
        return assess_contact(facts.snapshot, key[2], now=now,
                              occupied=facts.occupied, paused=facts.paused,
                              simulate_final_offer=self.simulate_final_offer)

    def reserve(self, key, owner, facts, *, ttl=timedelta(minutes=5), journal=None):
        """First admission or safe retry; never steals an active/uncertain attempt."""
        owner = _identifier(owner)
        key = (key[0], key[1], Queue(key[2]))
        if ttl <= timedelta(0):
            raise ValueError("Positive ttl required")
        denial = None
        with self._db() as db:
            if journal is not None and self._touch_status(db, key) == "SENT":
                raise Blocked("journal_touch_sent")
            current = db.execute("""SELECT * FROM reservations WHERE organization_id=?
                AND proposal_cycle=? AND queue=?""", key).fetchone()
            row = Reservation(**current) if current else None
            if row and row.state not in (State.FAILED, State.CANCELLED):
                denial = "contact_occupied_" + row.state
                self._event(db, replace(row, updated_at=self._now().isoformat(),
                                        state="BLOCKED", reason=denial))
            else:
                fresh = facts()
                now = self._now()
                admission = self._assess(key, fresh, now)
                if not admission.allowed:
                    denial = admission.reason
                    # Denials carry an audit ID but create no reservation/permission.
                    denied = Reservation(row.id if row else uuid4().hex, *key, owner,
                                         uuid4().hex, row.revision if row else 0, "BLOCKED",
                                         now.isoformat(), now.isoformat(), now.isoformat(), denial, 0)
                    self._event(db, denied)
                elif row:
                    result = self._change(db, row, State.RESERVED, "readmitted", now,
                                          owner=owner, attempt=uuid4().hex,
                                          expires=(now + ttl).isoformat(),
                                          attach=admission.attach_original_proposal)
                else:
                    result = Reservation(uuid4().hex, *key, owner, uuid4().hex, 1,
                                         State.RESERVED, now.isoformat(), now.isoformat(),
                                         (now + ttl).isoformat(), "admitted",
                                         int(admission.attach_original_proposal))
                    db.execute("INSERT INTO reservations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                               astuple(result))
                    self._event(db, result)
            if denial is None and journal is not None:
                self._record_touch(db, key, status="PLAN", **journal)
        if denial:
            raise Blocked(denial)
        return result

    def _record_touch(self, db, key, *, status, planned_at=None, sent_at=None,
                      crm_email_id=None, documents=(), reason=None):
        org, original, queue = key
        number = TOUCH_NUMBER[queue]
        db.execute("""INSERT INTO touch_journal VALUES (?,?,?,?,?,?,?,?,?)
            ON CONFLICT(organization_id, original_email_id, touch_number) DO UPDATE SET
                status=excluded.status, reason=excluded.reason,
                planned_at=COALESCE(excluded.planned_at, touch_journal.planned_at),
                sent_at=COALESCE(excluded.sent_at, touch_journal.sent_at),
                crm_email_id=COALESCE(excluded.crm_email_id, touch_journal.crm_email_id),
                documents=COALESCE(NULLIF(excluded.documents, '[]'), touch_journal.documents)
            WHERE touch_journal.status != 'SENT'""",
                   (_identifier(org), _identifier(original), number, status, planned_at, sent_at,
                    crm_email_id, json.dumps(documents, ensure_ascii=False), reason))

    def record_touch(self, key, **observation):
        with self._db() as db:
            self._record_touch(db, key, **observation)

    def _touch(self, db, key):
        org, original, queue = key
        return db.execute("""SELECT * FROM touch_journal
            WHERE organization_id=? AND original_email_id=? AND touch_number=?""",
                          (org, original, TOUCH_NUMBER[queue])).fetchone()

    def touch(self, key):
        with self._db() as db:
            row = self._touch(db, key)
            return dict(row) if row else None

    def _touch_status(self, db, key):
        row = self._touch(db, key)
        return row["status"] if row else None

    def touch_status(self, key):
        with self._db() as db:
            return self._touch_status(db, key)

    def planned_slots(self):
        with self._db() as db:
            return [datetime.fromisoformat(row[0]) for row in db.execute(
                "SELECT planned_at FROM touch_journal WHERE status='PLAN'")]

    def start(self, expected, facts, *, ttl=timedelta(minutes=5)):
        """Commit intent BEFORE external IO; no send may precede successful return."""
        if ttl <= timedelta(0):
            raise ValueError("Positive ttl required")
        denial = None
        with self._db() as db:
            row = self._owned(db, expected, {State.RESERVED})
            fresh = facts()
            now = self._now()
            admission = self._assess(row.key, fresh, now)
            if now >= datetime.fromisoformat(row.expires_at):
                denial = "reservation_expired"
            elif fresh.snapshot.checked_at < datetime.fromisoformat(row.updated_at):
                denial = "recheck_snapshot_predates_reservation"
            elif not admission.allowed:
                denial = admission.reason
            result = self._change(db, row, State.CANCELLED if denial else State.PROCESSING,
                                  denial or "external_intent", now,
                                  expires=(now + ttl).isoformat(),
                                  attach=admission.attach_original_proposal)
        if denial:
            raise Blocked(denial)
        return result

    def cancel(self, expected):
        with self._db() as db:
            row = self._owned(db, expected, {State.RESERVED})
            return self._change(db, row, State.CANCELLED, "cancelled_before_intent", self._now())

    def finish(self, expected, outcome):
        """Only confirmed success or uncertainty; failure requires reviewed reconciliation."""
        if outcome not in ("effect_confirmed", "uncertain"):
            raise ValueError("Unsupported outcome")
        denial = None
        with self._db() as db:
            row = self._owned(db, expected, {State.PROCESSING})
            now = self._now()
            if now >= datetime.fromisoformat(row.expires_at):
                denial = "processing_expired"
            state = State.COMPLETED if outcome == "effect_confirmed" and not denial else State.UNKNOWN
            result = self._change(db, row, state, denial or outcome, now)
        if denial:
            raise Blocked(denial)
        return result

    def expire(self, expected):
        with self._db() as db:
            row = self._owned(db, expected, {State.RESERVED, State.PROCESSING})
            now = self._now()
            if now < datetime.fromisoformat(row.expires_at):
                raise Blocked("not_expired")
            state = State.CANCELLED if row.state == State.RESERVED else State.UNKNOWN
            return self._change(db, row, state, "lease_expired", now)

    def reconcile(self, expected, *, outcome, reviewer, evidence_sha256, attempt_stopped=False):
        """Explicit operator decision bound to this attempt AND journal revision."""
        reviewer = _identifier(reviewer)
        if not isinstance(evidence_sha256, str) or not re.fullmatch("[0-9a-f]{64}", evidence_sha256):
            raise ValueError("Evidence SHA-256 required")
        states = {"no_effect_confirmed": State.FAILED, "effect_confirmed": State.COMPLETED,
                  "uncertain": State.UNKNOWN}
        if outcome not in states:
            raise ValueError("Unsupported reconciliation")
        # A paused old worker could still execute its previously committed intent.
        if outcome == "no_effect_confirmed" and attempt_stopped is not True:
            raise Blocked("old_attempt_not_confirmed_stopped")
        with self._db() as db:
            row = self._owned(db, expected, {State.UNKNOWN})
            return self._change(db, row, states[outcome], "reviewed_" + outcome, self._now(),
                                reviewer=reviewer, evidence=evidence_sha256, outcome=outcome)

    def get(self, identifier):
        with self._db() as db:
            return self._get(db, identifier)

    def history(self, identifier):
        with self._db() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM events WHERE reservation_id=? ORDER BY sequence", (identifier,))]
