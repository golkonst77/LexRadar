"""Reconcile reviewed mailbox items against a live IMAP watermark and CRM Email rows."""

import hashlib
import re
from collections import Counter
from datetime import UTC, datetime, timedelta

from .contact_crm_adapter import bind_inbound
from .contact_reservation import Blocked

FRESH = timedelta(minutes=5)
WATERMARK_CLOCK_SKEW = timedelta(seconds=60)
MESSAGE_ID = re.compile(r"<[^<>\s@]+@[^<>\s@]+>")


def stamp(raw):
    value = datetime.fromisoformat(raw)
    if value.utcoffset() is None:
        raise ValueError("Timezone required")
    return value


def verified_items(review, emails, message_counts):
    """Keep positive observations independently of coverage or snapshot expiry."""
    items = review.get("items") if isinstance(review, dict) else None
    if not isinstance(items, list):
        return []
    ids = Counter(item.get("id") for item in items if isinstance(item, dict)
                  and isinstance(item.get("id"), str))
    return [item for item in items if isinstance(item, dict) and isinstance(item.get("id"), str)
            and ids[item["id"]] == 1 and isinstance(item.get("message_id"), str)
            and MESSAGE_ID.fullmatch(item["message_id"])
            and message_counts[item["message_id"]] == 1
            and emails.get(item["id"], {}).get("status") == "Archived"
            and emails[item["id"]].get("messageId") == item["message_id"]]


def archived_before_checkpoint(email, checkpoint):
    try:
        created = datetime.fromisoformat(email["createdAt"])
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)  # Espo API timestamps are UTC.
        return created < stamp(checkpoint).replace(microsecond=0)
    except (KeyError, TypeError, ValueError):
        return False


def live_import_gaps(items, archived, verified, checkpoint=None, archive_items=()):
    seen_archived = {eid for item in items for eid in item["archived_ids"]}
    verified_ids = {item["id"] for item in verified}
    classified_archive = {item["id"] for item in archive_items}
    return {
        "archived_without_inbox_match": len(archived.keys() - seen_archived),
        "unmatched_archive_outside_checkpoint": sum(
            eid not in classified_archive or not archived_before_checkpoint(archived[eid], checkpoint)
            for eid in archived.keys() - seen_archived),
        "inbox_matches_outside_archive": len(seen_archived - archived.keys()),
        "classified_without_verified_import": sum(
            item["kind"] not in {"unknown", "unrelated", "historical", "service"}
            and item["id"] not in verified_ids for item in items),
    }


def coverage(review, watermark, emails, verified, now, *, require_attestation=True, live_scoped=False, allow_initial=False, check_import=True):
    """The review comes from a trusted operator, the watermark from the fixed CRM mailbox."""
    try:
        if watermark["status"] != "OK":
            raise ValueError("watermark_status_not_ok")
        checked = stamp(watermark["checked_at"])
        reviewed = stamp(review["reviewed_at"])
        initial = allow_initial and review.get("initial_confirmed") is True
        since = stamp(review["covered_since"]) if require_attestation and not initial else reviewed
        if (not since <= reviewed <= now <= reviewed + FRESH
                or not reviewed - WATERMARK_CLOCK_SKEW <= checked <= now + WATERMARK_CLOCK_SKEW):
            raise ValueError("watermark_timestamp_outside_window")
        if require_attestation and not initial and not (review["retention_and_routing_verified"] is True and review["reviewer"].strip()):
            raise ValueError("inbound_attestation_unconfirmed")
        if not (review["mail_account_id"] == watermark["mail_account_id"]
                and review["folder"] == watermark["folder"] == "INBOX"):
            raise ValueError("watermark_mailbox_mismatch")
        items = review["items"]
        uids = sorted(item["uid"] for item in items)
        if (type(watermark["uidvalidity"]) is not int or watermark["uidvalidity"] <= 0
                or review["uidvalidity"] != watermark["uidvalidity"]
                or type(watermark["uidnext"]) is not int or watermark["uidnext"] <= 0
                or review["uidnext"] != watermark["uidnext"]
                or type(watermark["count"]) is not int or watermark["count"] != len(uids)
                or len(set(uids)) != len(uids)
                or any(type(uid) is not int or not 0 < uid < watermark["uidnext"] for uid in uids)
                or hashlib.sha256(" ".join(map(str, uids)).encode()).hexdigest() != watermark["uids_sha256"]):
            raise ValueError("watermark_inventory_mismatch")
        if not check_import:
            return since, reviewed
        archived = {eid: email for eid, email in emails.items() if email.get("status") == "Archived"}
        if live_scoped:
            gaps = live_import_gaps(items, archived, verified, review.get("archive_checkpoint"),
                                    review.get("archive_items", ()))
            if any(value for key, value in gaps.items() if key != "archived_without_inbox_match"):
                raise ValueError("inbound_crm_email_coverage_mismatch")
            if require_attestation and any(
                    item["kind"] == "unknown" and not item["scope_accounts"]
                    for item in [*items, *review.get("archive_items", ())]):
                raise ValueError("inbound_risk_scope_unconfirmed")
        else:
            ids = [item["id"] for item in items]
            if len(verified) != len(ids) or set(ids) != archived.keys():
                raise ValueError("inbound_crm_email_coverage_mismatch")
        return since, reviewed
    except (AttributeError, KeyError, TypeError, ValueError):
        raise Blocked("inbound_coverage_stale_or_unconfirmed") from None


def disposition(items, originals, emails, sent_by_message):
    """Positive events stop the cycle; unresolved events hold its release."""
    reasons = set()
    for item in items:
        live = emails[item["id"]]
        parent = live.get("parentId")
        kind = item.get("kind")
        refs = item.get("original_message_ids")
        if not isinstance(refs, list) or any(not isinstance(ref, str) or not MESSAGE_ID.fullmatch(ref)
                                              for ref in refs):
            reasons.add("inbound_classification_unconfirmed")
            continue
        matches = [original for original in originals if original["message_id"] in refs]
        if not matches and kind == "unrelated" and not any(
                live.get("repliedId") == original["id"] or parent == original["account_id"] or
                str(item.get("correspondent", "")).casefold() == original["recipient"]
                for original in originals):
            continue
        if not matches and len(refs) == 1 and kind in {"human_reply", "refusal", "dsn", "auto_reply"}:
            foreign = sent_by_message.get(refs[0], {})
            if (foreign.get("parentType") == "Account" and foreign.get("parentId")
                    and foreign["parentId"] != originals[0]["account_id"]
                    and live.get("repliedId") in (None, "", foreign["id"])
                    and (not parent or parent == foreign["parentId"] and live.get("parentType") == "Account")
                    and str(foreign.get("to") or "").strip().casefold()
                    == str(item.get("correspondent") or "").strip().casefold()
                    and str(item.get("correspondent") or "").strip().casefold() != originals[0]["recipient"]):
                continue
        if (len(matches) != 1 or kind not in {"human_reply", "refusal", "dsn", "auto_reply"}
                or parent and (live.get("parentType") != "Account" or parent != matches[0]["account_id"])
                or live.get("repliedId") not in (None, "", matches[0]["id"])
                or not isinstance(item.get("correspondent"), str)
                or kind in {"human_reply", "refusal"} and live.get("isAutoReply") is True
                or kind != "dsn" and item["correspondent"].casefold()
                != str(live.get("from") or "").strip().casefold()):
            reasons.add("inbound_classification_unconfirmed")
            continue
        inbound, delivery = bind_inbound({**item, "account_id": matches[0]["account_id"]}, originals)
        if not inbound.binding_verified:
            reasons.add("inbound_classification_unconfirmed")
        elif kind in {"human_reply", "refusal"}:
            reasons.add(kind)
        elif kind == "dsn":
            action = item.get("dsn_action")
            if delivery in {"invalid", "permanent", "policy"} and action == "failed":
                reasons.add("dsn_permanent")
            elif delivery == "temporary" and action in {"failed", "delayed"}:
                reasons.add("dsn_temporary")
            else:
                reasons.add("inbound_classification_unconfirmed")
    return next((reason for reason in ("refusal", "dsn_permanent", "human_reply", "dsn_temporary",
                                       "inbound_classification_unconfirmed") if reason in reasons), None)
