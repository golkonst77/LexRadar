"""Offline, explicitly approved production calendar adapter."""

import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from .contact_admission import MOSCOW, ProductionCalendar


@dataclass(frozen=True)
class CalendarResult:
    calendar: ProductionCalendar | None
    reason: str


def _date(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("invalid date")
    return date.fromisoformat(value)


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def load_calendar(path: str | Path | bytes, *, now: datetime, sent_at: datetime,
                  approved: set[tuple[str, str]]) -> CalendarResult:
    """Load a local calendar only for the supplied time and approved source/version."""
    def blocked(reason):
        return CalendarResult(None, reason)

    if (not isinstance(now, datetime) or not isinstance(sent_at, datetime)
            or now.tzinfo is None or now.utcoffset() is None
            or sent_at.tzinfo is None or sent_at.utcoffset() is None):
        return blocked("unknown_time_zone")
    if sent_at > now:
        return blocked("future_send")
    try:
        raw = path if isinstance(path, bytes) else Path(path).read_bytes()
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_object)
        if not isinstance(data, dict) or set(data) != {
            "source", "version", "valid_from", "valid_until", "coverage_start", "coverage_end", "days"
        }:
            raise ValueError("invalid fields")
        source, version = data["source"], data["version"]
        if (not isinstance(source, str) or not source.strip() or source != source.strip()
                or not isinstance(version, str) or not version.strip() or version != version.strip()):
            raise ValueError("invalid source")
        valid_from, valid_until = _date(data["valid_from"]), _date(data["valid_until"])
        start, end = _date(data["coverage_start"]), _date(data["coverage_end"])
        if valid_from > valid_until or start > end or not isinstance(data["days"], dict):
            raise ValueError("invalid range")
        days = {_date(day): working for day, working in data["days"].items()}
        if any(type(working) is not bool or not start <= day <= end
               for day, working in days.items()):
            raise ValueError("invalid days")
        if len(days) != (end - start).days + 1:
            return blocked("incomplete_calendar")
    except (OSError, UnicodeError, ValueError, TypeError, OverflowError, RecursionError):
        return blocked("invalid_calendar")
    if (source, version) not in approved:
        return blocked("unknown_source")
    today = now.astimezone(MOSCOW).date()
    sent_day = sent_at.astimezone(MOSCOW).date()
    if not valid_from <= today <= valid_until:
        return blocked("calendar_not_current")
    if not start <= sent_day <= today <= end:
        return blocked("insufficient_coverage")
    return CalendarResult(ProductionCalendar(source=f"{source} ({version})", days=days), "ok")
