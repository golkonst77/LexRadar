"""Isolated repeat-contact controls; no transport or production integration."""

from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime

from .contact_admission import Queue, assess_contact
from .contact_reservation import Blocked, Facts, State


@dataclass(frozen=True)
class Config:
    paused: bool = True
    legal_red_team: bool = False
    final_offer: bool = False


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str


class QueuePolicy:
    """Config and facts are read afresh; counters contain no contact identifiers."""

    def __init__(self, store, config, facts, *, clock):
        self.store, self.config, self.facts, self.clock = store, config, facts, clock
        self.counts = Counter()

    def _record(self, allowed, reason):
        self.counts[("allowed" if allowed else "blocked", reason)] += 1
        return Decision(allowed, reason)

    def _queue(self, queue):
        try:
            queue = Queue(queue)
        except (ValueError, TypeError):
            raise Blocked("unknown_queue") from None
        if queue == Queue.PROPOSAL:
            raise Blocked("primary_queue_unmanaged")
        if queue == Queue.FINAL_OFFER:
            raise Blocked("third_contact_disabled")
        return queue

    def _fresh(self):
        try:
            config = self.config()
            if (not isinstance(config, Config) or type(config.paused) is not bool
                    or type(config.legal_red_team) is not bool
                    or type(config.final_offer) is not bool):
                raise Blocked("invalid_config")
            if config.paused:
                raise Blocked("global_paused")
            if not config.legal_red_team:
                raise Blocked("queue_disabled")
            try:
                facts = self.facts()
            except Exception:
                raise Blocked("facts_unavailable") from None
            if not isinstance(facts, Facts) or facts.paused is not False:
                raise Blocked("facts_unavailable_or_paused")
            return replace(facts, paused=False)
        except Blocked:
            raise
        except Exception:
            raise Blocked("config_or_facts_unavailable") from None

    def evaluate(self, queue):
        """Dry-run admission; never reserves and does not authorize an operation."""
        try:
            queue = self._queue(queue)
            facts = self._fresh()
            now = self.clock()
            if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
                raise Blocked("unknown_time_zone")
            result = assess_contact(facts.snapshot, queue, now=now, calendar=facts.calendar,
                                    occupied=facts.occupied, paused=False)
            return self._record(result.allowed, result.reason)
        except Blocked as exc:
            return self._record(False, str(exc))
        except Exception:
            return self._record(False, "assessment_unavailable")

    def reserve(self, key, owner):
        try:
            queue = self._queue(key[2])
            result = self.store.reserve((key[0], key[1], queue), owner, self._fresh)
        except Blocked as exc:
            self._record(False, str(exc))
            raise
        except Exception:
            self._record(False, "reservation_unavailable")
            raise Blocked("reservation_unavailable") from None
        self._record(True, "reserved")
        return result

    def start(self, reservation):
        try:
            self._queue(reservation.queue)
            result = self.store.start(reservation, self._fresh)
        except Blocked as exc:
            self._record(False, str(exc))
            raise
        except Exception:
            self._record(False, "start_unavailable")
            raise Blocked("start_unavailable") from None
        self._record(True, "processing")
        return result

    def check_processing(self, reservation):
        """On a stop after intent, conservatively require reconciliation."""
        try:
            self._queue(reservation.queue)
            self._fresh()
            current = self.store.get(reservation.id)
            if current != reservation or current.state != State.PROCESSING:
                raise Blocked("stale_owner_or_revision")
        except Exception:
            try:
                self.store.finish(reservation, "uncertain")
            except Exception:
                pass
            self._record(False, "processing_requires_reconciliation")
            raise Blocked("processing_requires_reconciliation") from None
        return self._record(True, "processing_checked")
