"""Read-only INBOX reconciliation against EspoCRM Email and Mail Health 1.1.0."""

import fcntl
import hashlib
import imaplib
import json
import os
import re
import socket
import ssl
import stat
import subprocess
import sys
from collections import Counter
from contextlib import contextmanager
from datetime import UTC, datetime
from html import unescape
from zoneinfo import ZoneInfo
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from getpass import getuser

from control_mail_health import read
from src.lexradar.contact_inbound import (
    FRESH, MESSAGE_ID, archived_before_checkpoint, coverage, live_import_gaps, stamp, verified_items,
)
from src.lexradar.contact_reservation import Blocked
from src.lexradar.espo_export import ADDRESS, APIError, Hold, save

CONFIG = "inbound-config.json"
SNAPSHOT = "inbound-reconciliation.json"
DECISIONS = "inbound-operator-decisions.json"
CACHE_VERSION = 3
EMAIL_FIELDS = "messageId,from,repliedId,isAutoReply"
DELIVERY_SENDER = re.compile(r"mailer-daemon|postmaster", re.I)
DELIVERY_SUBJECT = re.compile(
    r"undeliver|delivery (?:status|fail)|mail delivery|недостав|достав.{0,12}не удалось", re.I,
)
REFUSAL_HINT = re.compile(
    r"unsubscribe|отпиш|отпис|не (?:пиш|писать|присыла|отправля|рассыла)|stop (?:sending|email)", re.I,
)
REFUSAL = re.compile(r"(?:прошу|просим) (?:больше )?не (?:писать|присылать (?:мне |нам )?письма)[.!]?|"
                     r"unsubscribe[.!]?|отпишите (?:меня|нас)[.!]?", re.I)


def check_config_location(path):
    path = path.parent.resolve() / path.name
    directory = next(parent for parent in path.parents if parent.is_dir())
    options = dict(capture_output=True, env={**os.environ, "LC_ALL": "C"})
    repo = subprocess.run(["git", "-C", str(directory), "rev-parse", "--show-toplevel"], **options)
    if repo.returncode:
        if repo.stderr.startswith(b"fatal: not a git repository"):
            return
        raise Blocked("inbound_configuration_git_check_failed")
    tracked = subprocess.run(["git", "-C", str(directory), "ls-files", "-z", "--", str(path)], **options)
    ignored = subprocess.run(["git", "-C", str(directory), "check-ignore", "-q", "--", str(path)], **options)
    if tracked.returncode or ignored.returncode not in (0, 1):
        raise Blocked("inbound_configuration_git_check_failed")
    if tracked.stdout or ignored.returncode:
        raise Blocked("inbound_configuration_not_excluded_from_git")


def validate_config(settings):
    if (not isinstance(settings, dict)
            or any(not isinstance(settings.get(key), str) or not settings[key]
                   for key in ("crm_url", "mail_account_id", "host", "user", "password"))
            or not settings["crm_url"].startswith("https://")
            or type(settings.get("port")) is not int or not 0 < settings["port"] <= 65535
            or any(char in settings[key] for key in ("user", "password") for char in "\r\n\0")):
        raise Blocked("inbound_configuration_invalid")


def read_config(path):
    check_config_location(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.geteuid():
            raise Blocked("inbound_configuration_permissions")
        settings = json.load(stream)
    validate_config(settings)
    return settings


@contextmanager
def diagnostic(enabled, stage, *, api=None, failure=None):
    if not enabled and failure is None:
        yield
        return
    try:
        yield
    except Exception as exc:
        # Server responses and arbitrary exception text may contain secrets.
        reason = "operation_failed"
        if isinstance(exc, Blocked):
            reason = re.match(r"[a-z0-9_]+", str(exc))
            reason = reason[0] if reason else "validation_failed"
            if reason == "inbound_coverage_stale_or_unconfirmed" and exc.__context__ is not None:
                cause = exc.__context__
                detail = str(cause)
                if detail in {"watermark_status_not_ok", "watermark_timestamp_outside_window",
                              "watermark_mailbox_mismatch", "watermark_inventory_mismatch",
                              "inbound_crm_email_coverage_mismatch"}:
                    reason = detail
                elif isinstance(cause, KeyError) and cause.args[0] in {
                        "checked_at", "status", "mail_account_id", "folder",
                        "uidvalidity", "uidnext", "count", "uids_sha256"}:
                    reason = f"watermark_missing_field {cause.args[0]}"
                else:
                    reason = "invalid_watermark_or_review"
        elif isinstance(exc, APIError) and api is not None and api.failures:
            api_failure = api.failures[-1]
            reason = f"CRM {api_failure['exception']}"
            if api_failure["http_status"] is not None:
                reason += f" HTTP {api_failure['http_status']}"
            elif match_error := re.match(r"CRM connection failed \(([A-Za-z_]+(?: errno=-?\d+)?)\)", str(exc)):
                reason += f" ({match_error[1]})"
        elif isinstance(exc, Hold) and str(exc) == "ESPO_API_KEY missing":
            reason = "crm_api_key_missing"
        elif isinstance(exc, ssl.SSLCertVerificationError):
            reason = f"certificate_verification_failed code={exc.verify_code}"
        elif isinstance(exc, ssl.SSLError):
            reason = "tls_handshake_failed"
        elif isinstance(exc, socket.gaierror):
            reason = f"dns_resolution_failed code={exc.errno}"
        elif isinstance(exc, TimeoutError):
            reason = "operation_timed_out"
        elif isinstance(exc, BlockingIOError):
            reason = "inbound_reconciliation_busy"
        elif isinstance(exc, FileNotFoundError) and stage.startswith("Read IMAP configuration"):
            reason = "inbound_configuration_missing"
        elif isinstance(exc, OSError):
            reason = os.strerror(exc.errno) if exc.errno else "io_failed"
        elif isinstance(exc, json.JSONDecodeError):
            reason = f"invalid_json line={exc.lineno} column={exc.colno}"
        elif isinstance(exc, UnicodeError):
            reason = "unsupported_character_encoding"
        elif isinstance(exc, imaplib.IMAP4.abort):
            reason = "imap_session_aborted"
        elif isinstance(exc, imaplib.IMAP4.error):
            reason = "imap_auth_rejected" if stage == "IMAP AUTH" else "imap_command_failed"
        if failure is not None and not failure:
            failure.update(stage=stage, reason=reason)
        if enabled:
            print(f"[inbound] {stage} FAIL {type(exc).__qualname__}: {reason}", file=sys.stderr)
        raise
    else:
        if enabled:
            print(f"[inbound] {stage} OK", file=sys.stderr)


class InboundIMAP(imaplib.IMAP4):
    def __init__(self, host, port, *, debug, failure=None):
        self.diagnostics = debug
        self.failure = failure
        super().__init__(host, port, timeout=12)

    def _create_socket(self, timeout):
        with diagnostic(self.diagnostics, "DNS", failure=self.failure):
            addresses = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
            if not addresses:
                raise Blocked("imap_dns_no_addresses")
        with diagnostic(self.diagnostics, "TCP", failure=self.failure):
            for family, kind, protocol, _, address in addresses:
                sock = None
                try:
                    sock = socket.socket(family, kind, protocol)
                    sock.settimeout(timeout)
                    sock.connect(address)
                except OSError as exc:
                    if sock is not None:
                        sock.close()
                    failure = exc
                else:
                    break
            else:
                raise failure
        with diagnostic(self.diagnostics, "TLS", failure=self.failure):
            try:
                return ssl.create_default_context().wrap_socket(sock, server_hostname=self.host)
            except BaseException:
                sock.close()
                raise

    def _connect(self):
        self.debug = 0
        with diagnostic(self.diagnostics, "IMAP greeting and capabilities", failure=self.failure):
            super()._connect()


def confirm_initial(state, expected):
    path = state / SNAPSHOT
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        snapshot = read(path)
        if snapshot.get("initial"):
            raise Blocked("inbound_initial_checkpoint_already_confirmed")
        if (not expected or snapshot.get("inventory_checked_at") != expected
                or (snapshot.get("review") or {}).get("reviewed_at") != expected
                or snapshot["checkpoint"]["broken_history"]
                or not stamp(expected) <= datetime.now(UTC) <= stamp(expected) + FRESH):
            raise Blocked("inbound_initial_snapshot_changed_or_unverified")
        snapshot["initial"] = dict(target=snapshot["target"], confirmed_at=datetime.now(UTC).isoformat(),
                                   owner_review_date="2026-12-07",
                                   uidvalidity=snapshot["checkpoint"]["uidvalidity"],
                                   uidnext=snapshot["checkpoint"]["uidnext"])
        snapshot["initial_checkpoint_confirmed"] = True
        save(path, snapshot)


RECOVERY_FIELDS = {
    "target": "Ящик или контур сверки",
    "uidvalidity": "Поколение UID (UIDVALIDITY)",
    "uidnext": "Следующий UID (UIDNEXT)",
    "inventory": "Состав или содержимое INBOX",
    "inbox": "Классификация писем INBOX или их связь с CRM",
    "archive": "Состав, классификация или привязки архива CRM",
    "coverage": "Покрытие импорта",
    "risk": "Область общего HOLD",
    "stops": "Журнал отказов и недоставок",
    "history": "История разрывов или восстановлений",
}


class RecoveryChanged(Blocked):
    def __init__(self, fields):
        self.fields = fields
        super().__init__("inbound_recovery_material_changed")


def recovery_version(snapshot):
    proposal = snapshot["recovery_preview"]
    baseline = proposal["baseline"]
    review = snapshot["review"]
    evidence = dict(
        target=baseline["target"], uidvalidity=baseline["uidvalidity"], uidnext=baseline["uidnext"],
        inventory=snapshot["checkpoint"]["items"], inbox=sorted(review["items"], key=lambda item: item["uid"]),
        archive=sorted(review["archive_items"], key=lambda item: item["id"]),
        coverage=proposal["import_coverage"], risk=proposal["unscoped_hold"],
        stops=sorted(snapshot["stop_events"], key=lambda event: (
            event.get("crm_url", ""), event["original_email_id"], event["recipient"], event["reason"])),
        history=[snapshot.get("initial"), snapshot.get("attestation"),
                 snapshot.get("discontinuities", []), snapshot.get("recovery_history", [])],
    )
    summaries = dict(uidvalidity=baseline["uidvalidity"], uidnext=baseline["uidnext"],
                     inventory=len(evidence["inventory"]),
                     inbox=proposal["counts"], archive=proposal["archive_counts"],
                     coverage=proposal["import_coverage"], stops=len(evidence["stops"]),
                     risk="общий HOLD" if proposal["unscoped_hold"] else "по организациям")
    versions = {}
    for key, value in evidence.items():
        summary = summaries.get(key, "")
        if isinstance(summary, dict):
            summary = " · ".join(f"{name} {count}" for name, count in sorted(summary.items()))
        versions[key] = [hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest(), str(summary)]
    return versions


def confirm_recovery(state, version, operator):
    """Advance the observed baseline without attesting to missing history."""
    path = state / SNAPSHOT
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        snapshot = json.loads(path.read_text())
        proposal = snapshot.get("recovery_preview")
        checkpoint = snapshot["checkpoint"]
        now = datetime.now(UTC)
        if (not proposal or not checkpoint["broken_history"] or not operator.strip()
                or snapshot["reason"] != "inbound_history_discontinuity"
                or proposal["checked_at"] != snapshot["last_success"]):
            raise Blocked("inbound_recovery_snapshot_changed_or_unverified")
        if not stamp(proposal["checked_at"]) <= now <= stamp(proposal["checked_at"]) + FRESH:
            raise Blocked("inbound_recovery_snapshot_expired")
        current = recovery_version(snapshot)
        changed = []
        for key, (digest, after) in current.items():
            old_digest, before = version[key]
            if old_digest != digest:
                details = f" ({before} → {after})" if before and before != after else ""
                changed.append(RECOVERY_FIELDS[key] + details)
        if changed:
            raise RecoveryChanged(changed)
        snapshot.setdefault("recovery_history", []).append(dict(
            **proposal, operator=operator, accepted_at=now.isoformat(),
            initial=snapshot.get("initial"), prior_attestation=snapshot.get("attestation"),
            checkpoint={**checkpoint},
        ))
        snapshot.pop("recovery_preview")
        checkpoint["broken_history"] = False
        snapshot["attestation"] = None
        snapshot["history_verified"] = False
        snapshot["reason"] = "inbound_recovery_pending_recheck"
        save(path, snapshot)


def headers(message, key):
    return [str(value).strip() for value in message.get_all(key, ())]


def parse_message(raw):
    message = BytesParser(policy=policy.default).parsebytes(raw)
    ids = headers(message, "Message-ID")
    result = {"message_id": ids[0] if len(ids) == 1 else "", "kind": "unknown",
              "original_message_ids": [], "correspondent": ""}
    result["parsed_kind"] = "unknown"
    result["parse_reason"] = "message_type_unconfirmed"
    try:
        dates = headers(message, "Date")
        date = parsedate_to_datetime(dates[0]) if len(dates) == 1 else None
        result["message_date"] = date.astimezone(UTC).isoformat() if date and date.utcoffset() is not None else None
    except (ValueError, TypeError, OverflowError):
        result["message_date"] = None
    reply_headers, thread_headers = headers(message, "In-Reply-To"), headers(message, "References")
    refs = MESSAGE_ID.findall(" ".join(reply_headers))
    thread = MESSAGE_ID.findall(" ".join(thread_headers))
    result["scope_refs"] = list(dict.fromkeys([*refs, *thread]))
    sender = message.get_all("From", ())
    addresses = sender[0].addresses if len(sender) == 1 else ()
    if len(addresses) == 1 and ADDRESS.fullmatch(addresses[0].addr_spec):
        result["correspondent"] = addresses[0].addr_spec.casefold()
    is_dsn = message.get_content_type() == "multipart/report" and message.get_param("report-type") == "delivery-status"
    if is_dsn:
        result.update(parsed_kind="dsn", parse_reason="dsn_structure_unconfirmed", correspondent="")
    if any(part.defects for part in message.walk()):
        result["parse_reason"] = "mime_defects"
        return result
    refs = list(dict.fromkeys(refs or thread[-1:]))
    if refs and thread and refs[-1] != thread[-1]:
        result["parse_reason"] = "reply_headers_conflict"
        return result
    if is_dsn:
        parts = list(message.iter_parts())
        reports = [part for part in parts if part.get_content_type() == "message/delivery-status"]
        originals = [part for part in parts if part.get_content_type() in ("message/rfc822", "text/rfc822-headers")]
        if len(reports) == len(originals) == 1 and len(reports[0].get_payload()) == 2:
            envelope, delivery = reports[0].get_payload()
            original = originals[0].get_payload()
            if isinstance(original, str):
                original = [BytesParser(policy=policy.default).parsebytes(original.encode())]
            refs = headers(original[0], "Message-ID") if len(original) == 1 else []
            result["scope_refs"].extend(ref for ref in refs if MESSAGE_ID.fullmatch(ref))
            addresses = headers(delivery, "Final-Recipient")
            action, status = headers(delivery, "Action"), headers(delivery, "Status")
            original_addresses = headers(delivery, "Original-Recipient")
            if (not envelope.defects and not delivery.defects
                    and len(refs) == len(addresses) == len(action) == len(status) == 1
                    and MESSAGE_ID.fullmatch(refs[0])
                    and (not original_addresses or original_addresses == addresses)):
                kind, _, address = addresses[0].partition(";")
                if (kind.strip().casefold() == "rfc822" and ADDRESS.fullmatch(address.strip())
                        and re.fullmatch(r"[45]\.[0-9]{1,3}\.[0-9]{1,3}", status[0])
                        and (action[0] == "failed" or action[0] == "delayed" and status[0].startswith("4."))):
                    result.update(kind="dsn", original_message_ids=refs, correspondent=address.strip().casefold(),
                                  dsn_action=action[0], dsn_status=status[0])
        return result
    if reply_headers and not refs or thread_headers and not thread:
        return result
    if not result["correspondent"]:
        result["parse_reason"] = "sender_unconfirmed"
        return result
    result.update(original_message_ids=refs)
    result["delivery_suspect"] = (
        any(name in message for name in ("X-Failed-Recipients", "Final-Recipient", "Diagnostic-Code"))
        or headers(message, "Return-Path") == ["<>"]
        or DELIVERY_SENDER.search(result["correspondent"]) is not None
        or DELIVERY_SUBJECT.search(str(message.get("Subject", ""))) is not None
    )
    auto = headers(message, "Auto-Submitted")
    if len(auto) > 1 or message.get_content_type() == "multipart/report":
        return result
    if auto and auto[0].casefold() != "no":
        auto_kind = auto[0].split(";", 1)[0].strip().casefold()
        if auto_kind == "auto-replied" and not result["delivery_suspect"]:
            result["kind"] = "auto_reply"
        elif auto_kind == "auto-generated" and not result["delivery_suspect"]:
            result.update(kind="auto_reply", parsed_kind="automatic_notification",
                          parse_reason="automatic_origin_header")
        return result
    if headers(message, "List-Id") or any(
            value.casefold() in {"bulk", "list", "junk"} for value in headers(message, "Precedence")):
        result["parsed_kind"] = "bulk_or_list"
        return result
    body = message.get_body(preferencelist=("plain", "html"))
    if body and not body.defects:
        lines = [line.strip() for line in body.get_content(errors="replace").splitlines() if line.strip()]
        result["refusal_suspect"] = any(REFUSAL_HINT.search(line) for line in lines if not line.startswith(">"))
        if lines and body.get_content_type() == "text/plain" and REFUSAL.fullmatch(lines[0]):
            result["kind"] = "refusal"
        elif lines:
            result["kind"] = "human_reply"
    return result


def imap_result(response):
    status, data = response
    if status != "OK" or not data or data[0] is None:
        raise Blocked("imap_read_incomplete")
    return data


def inventory(connection):
    # EXAMINE and SEARCH observe the entire folder, even when all MIME data is cached.
    count = int(imap_result(connection.select("INBOX", readonly=True))[0])
    uid_fields = {}
    for field in ("UIDVALIDITY", "UIDNEXT"):
        data = connection.response(field)[1]
        if not data or not isinstance(data[-1], bytes) or not data[-1].isdigit():
            raise Blocked(f"imap_invalid_{field.lower()}")
        uid_fields[field] = int(data[-1])
    validity, next_uid = uid_fields["UIDVALIDITY"], uid_fields["UIDNEXT"]
    uids = sorted(map(int, imap_result(connection.uid("SEARCH", None, "ALL"))[0].split()))
    if (count != len(uids) or count != len(set(uids)) or validity < 1 or next_uid < 1
            or any(not 0 < uid < next_uid for uid in uids)):
        raise Blocked("imap_inventory_inconsistent")
    return validity, next_uid, uids


def fetch(connection, uid):
    limit = 2 * 1024 * 1024
    data = imap_result(connection.uid("FETCH", str(uid), f"(UID RFC822.SIZE INTERNALDATE BODY.PEEK[]<0.{limit}>)"))
    literals = [item for item in data if isinstance(item, tuple)]
    if len(literals) != 1 or not re.search(rb"\bUID " + str(uid).encode() + rb"\b", literals[0][0]):
        raise Blocked("imap_uid_fetch_inconsistent")
    metadata, raw = literals[0]
    size = re.search(rb"\bRFC822.SIZE (\d+)\b", metadata)
    if not size or len(raw) != min(int(size[1]), limit):
        raise Blocked("imap_literal_inconsistent")
    try:
        if len(raw) < limit:
            internal = re.search(rb'INTERNALDATE "([^"]+)"', metadata)
            arrival = (parsedate_to_datetime(internal[1].decode("ascii").strip())
                       if internal else None)
            return dict(parse_message(raw), fingerprint=hashlib.sha256(raw).hexdigest(),
                        mailbox_date=arrival.astimezone(ZoneInfo("Europe/Moscow")).date().isoformat()
                        if arrival else None)
        item = parse_message(raw.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n")
        return dict(item, kind="unknown", parse_reason="message_size_limit")
    except (LookupError, UnicodeError, ValueError, TypeError, AttributeError, IndexError, OverflowError):
        return {"message_id": "", "kind": "unknown", "original_message_ids": [], "correspondent": "",
                "parse_reason": "message_parse_failed"}


def match(items, emails):
    by_message = {}
    sent_by_address = {}
    for email in emails.values():
        by_message.setdefault(email.get("messageId"), []).append(email)
        if email.get("status") == "Sent":
            sent_by_address.setdefault(str(email.get("to") or "").strip().casefold(), []).append(email)
    result = []
    counts = Counter(item["message_id"] for item in items.values())
    for uid, item in items.items():
        mid = item["message_id"]
        hits = by_message.get(mid, ())
        live = (hits[0] if len(hits) == counts[mid] == 1 and MESSAGE_ID.fullmatch(mid)
                and hits[0].get("status") == "Archived" else {})
        entry = dict(item, uid=int(uid), id=live.get("id"), kind="unknown", source_kind=item["kind"])
        refs = item["original_message_ids"]
        reply = emails.get(live.get("repliedId"), {})
        native_ref = reply.get("messageId")
        if not refs and isinstance(native_ref, str) and MESSAGE_ID.fullmatch(native_ref) and item["kind"] != "dsn":
            refs = [native_ref]
        matches = by_message.get(refs[0], ()) if len(refs) == 1 else ()
        sent = matches[0] if len(matches) == 1 and matches[0].get("status") == "Sent" else {}
        address = item["correspondent"]
        referenced = [row for ref in {*item.get("scope_refs", ()), *refs}
                      for row in by_message.get(ref, ()) if row.get("status") == "Sent"]
        incoming = [row for row in hits if row.get("status") == "Archived"]
        replied = [emails.get(row.get("repliedId"), {}) for row in incoming if row.get("repliedId")]
        linked = referenced + replied
        correspondents = {address, *(str(row.get("from") or "").strip().casefold() for row in incoming)}
        possible = linked + [row for addr in correspondents if addr for row in sent_by_address.get(addr, ())]
        accounts = {row["parentId"] for row in possible + incoming
                    if row.get("parentType") == "Account" and row.get("parentId")}
        # Partial matches without an Account cannot narrow the risk.
        scoped = accounts and all(row.get("parentType") == "Account" and row.get("parentId") for row in possible)
        if item["kind"] == "unknown":
            detail = item.get("parse_reason")
        elif sent:
            detail = "outgoing_link_conflicts_or_import_unconfirmed"
        else:
            detail = "outgoing_email_not_found" if refs else "outgoing_reference_missing"
        import_status = "matched"
        if not live:
            if not MESSAGE_ID.fullmatch(mid):
                import_status = "message_id_unconfirmed"
            elif len(hits) > 1 or counts[mid] > 1:
                import_status = "duplicate_message_id"
            else:
                import_status = "no_archived_email"
        entry.update(scope_accounts=sorted(accounts) if scoped else [],
                     archived_ids=sorted(row["id"] for row in incoming if MESSAGE_ID.fullmatch(mid)),
                     has_explicit_crm_link=bool(linked), has_possible_account_link=bool(possible or accounts),
                     import_status=import_status,
                     outbound_link="possible" if possible or accounts or refs or item.get("scope_refs")
                     else "none_found",
                     reason=("inbound_not_imported_or_duplicate" if not live else
                             "inbound_classification_unconfirmed"),
                     detail=detail)
        imap_only = (not hits and import_status == "no_archived_email" and item.get("fingerprint")
                     and set(item.get("scope_refs", ())).issubset(refs))
        if (item["kind"] != "unknown" and (live or imap_only) and sent and sent.get("parentType") == "Account"
                and sent.get("parentId") and address and str(sent.get("to") or "").strip().casefold() == address
                and live.get("repliedId") in (None, "", sent["id"])
                and (not live.get("parentId") or live.get("parentType") == "Account"
                     and live["parentId"] == sent["parentId"])
                and (imap_only or item["kind"] == "dsn" or str(live.get("from") or "").strip().casefold() == address)
                and (imap_only or item["kind"] not in {"human_reply", "refusal"} or live.get("isAutoReply") is False)
                and (imap_only or item["kind"] != "auto_reply" or live.get("isAutoReply") is True)):
            entry.update(kind=item["kind"], original_message_ids=refs, outbound_link="confirmed",
                         bound_account=sent["parentId"], bound_email=sent["id"])
        elif (imap_only and item["kind"] == "auto_reply" and not item.get("delivery_suspect")
              and sent.get("parentType") == "Account" and entry["scope_accounts"] == [sent.get("parentId")]):
            # A notification from a different mailbox is not a verified client response.
            entry.update(kind="service", bound_account=sent["parentId"], bound_email=sent["id"])
        result.append(entry)
    return result


def classify_unbound(item, initial):
    if (item["kind"] != "unknown" or item["import_status"] not in {"matched", "no_archived_email"}
            or not item.get("fingerprint") or not item.get("correspondent")
            or item.get("delivery_suspect") or item.get("refusal_suspect")):
        return
    if item["outbound_link"] == "none_found" and item.get("source_kind") == "auto_reply":
        item["kind"] = "service"
    elif item["outbound_link"] == "none_found" and item.get("parsed_kind") == "bulk_or_list":
        item["kind"] = "unrelated"
    elif (initial and item["uid"] < initial["uidnext"] and item.get("mailbox_date")
          and item["mailbox_date"] <= initial["owner_review_date"] and item["source_kind"] == "human_reply"
          and not item["has_explicit_crm_link"] and not item["scope_accounts"]
          and not item["has_possible_account_link"]):
        item.update(kind="historical", initial_history=True)


def stop_event(item):
    kind = item["kind"]
    if kind == "dsn":
        kind = "dsn_permanent" if item["dsn_status"].startswith("5.") else "dsn_temporary"
    if kind not in {"refusal", "human_reply", "dsn_permanent", "dsn_temporary"}:
        return None
    if item.get("outbound_link") != "confirmed":
        return None
    return dict(account_id=item["bound_account"], original_email_id=item["bound_email"],
                recipient=item["correspondent"], reason=kind)


def classify_archive(api, archived, items, emails, cutoff=None):
    seen = {eid for item in items for eid in item["archived_ids"]}
    sent_by_address, sent_by_message = {}, {}
    for outbound in emails.values():
        if outbound["status"] == "Sent":
            sent_by_address.setdefault(str(outbound.get("to") or "").strip().casefold(), []).append(outbound)
            sent_by_message.setdefault(outbound.get("messageId"), []).append(outbound)
    message_counts = Counter(row.get("messageId") for row in emails.values())
    for eid in sorted(archived.keys() - seen):
        row = archived[eid]
        if cutoff is not None and not archived_before_checkpoint(row, cutoff):
            continue
        detail = api.get("Email", eid)
        fields = ("status", "createdAt", "messageId", "repliedId", "from", "parentId", "parentType", "isAutoReply")
        if detail.get("id") != eid or any(detail.get(key) != row.get(key) for key in fields):
            raise Blocked("inbound_archive_changed_during_reconciliation")
        body = str(detail.get("bodyPlain") or detail.get("body") or "")
        plain = unescape(re.sub(r"<(?:br\b[^>]*|/p|/div)>", "\n", body, flags=re.I))
        plain = plain.replace("\r\n", "\n").replace("\r", "\n")
        authored = re.split(r"<blockquote\b", plain, maxsplit=1, flags=re.I)[0]
        plain = re.sub(r"</?[A-Za-z][A-Za-z0-9]*(?:\s+[^<>]*?)?>", "", plain)
        authored = re.sub(r"</?[A-Za-z][A-Za-z0-9]*(?:\s+[^<>]*?)?>", "", authored)
        first_line = next((line.strip() for line in authored.splitlines() if line.strip()), "")
        sender = str(row.get("from") or "").strip().casefold()
        delivery = bool(DELIVERY_SENDER.search(sender) or DELIVERY_SUBJECT.search(str(detail.get("name") or ""))
                        or re.search(r"^(?:Final-Recipient|Diagnostic-Code):", plain, re.M | re.I))
        outgoing = emails.get(row.get("repliedId"), {})
        address = sender
        kind = "unknown"
        if delivery:
            recipients = re.findall(r"^Final-Recipient:[ \t]*rfc822;[ \t]*(\S+)[ \t]*$", plain, re.M | re.I)
            actions = re.findall(r"^Action:[ \t]*(\w+)[ \t]*$", plain, re.M | re.I)
            statuses = re.findall(r"^Status:[ \t]*([45]\.\d{1,3}\.\d{1,3})[ \t]*$", plain, re.M | re.I)
            refs = MESSAGE_ID.findall(" ".join(re.findall(r"^Message-ID:[ \t]*(.+)$", plain, re.M | re.I)))
            address = recipients[0].casefold() if len(recipients) == 1 else ""
            linked = [original for ref in set(refs) for original in sent_by_message.get(ref, ())]
            if not row.get("repliedId") and len(linked) == 1 and len(refs) == 1 and message_counts[refs[0]] == 1:
                outgoing = linked[0]
            if (len(statuses) == 1 and len(refs) == 1 and message_counts[refs[0]] == 1
                    and refs[0] == outgoing.get("messageId")
                    and (actions == ["failed"] or actions == ["delayed"] and statuses[0].startswith("4."))):
                kind = "dsn"
        else:
            linked = []
            if row.get("isAutoReply") is False:
                if REFUSAL.fullmatch(first_line):
                    kind = "refusal"
                elif not REFUSAL_HINT.search(first_line):
                    kind = "human_reply"
            elif row.get("isAutoReply") is True and not REFUSAL_HINT.search(first_line):
                kind = "auto_reply"

        candidates = linked + list(sent_by_address.get(address, ())) if address else linked.copy()
        if cutoff is None and delivery and len(recipients) != 1:
            for target in recipients:
                candidates.extend(sent_by_address.get(target.casefold(), ()))
        if outgoing.get("status") == "Sent":
            candidates.append(outgoing)
        account = outgoing.get("parentId")
        item = dict(id=eid, kind="unknown", scope_accounts=[])
        if (kind != "unknown" and outgoing.get("status") == "Sent" and outgoing.get("parentType") == "Account"
                and account and ADDRESS.fullmatch(address)
                and str(outgoing.get("to") or "").strip().casefold() == address
                and (not row.get("parentId") or row.get("parentType") == "Account" and row["parentId"] == account)):
            item.update(kind=kind, outbound_link="confirmed", bound_account=account, bound_email=outgoing["id"],
                        correspondent=address)
            if kind == "dsn":
                item["dsn_status"] = statuses[0]
        elif kind == "auto_reply" and not row.get("repliedId") and len({
                original.get("parentId") for original in candidates + [row] if original.get("parentId")
        }) <= 1:
            item["kind"] = "service"
        elif (not candidates and not row.get("repliedId") and row.get("parentType") != "Account"
                and (not delivery and not REFUSAL_HINT.search(first_line)
                     or cutoff is None and delivery and ADDRESS.fullmatch(address))):
            item["kind"] = "historical"
        else:
            scopes = candidates + ([row] if row.get("parentType") == "Account" else [])
            if cutoff is None:
                scopes.append(outgoing)
                item["scope_accounts"] = sorted({original["parentId"] for original in scopes
                                                 if original.get("parentType") == "Account"
                                                 and original.get("parentId")})
            elif not delivery or outgoing.get("status") == "Sent" or address or linked:
                if all(original.get("parentType") == "Account" and original.get("parentId") for original in scopes):
                    item["scope_accounts"] = sorted({original["parentId"] for original in scopes})
        if cutoff is None and item["kind"] in {"unknown", "historical"}:
            if delivery and kind == "unknown":
                item["reason"] = "inbound_dsn_details_unconfirmed"
            elif not item["scope_accounts"] and not candidates and not row.get("repliedId"):
                item["reason"] = "inbound_no_client_match"
            elif outgoing.get("status") != "Sent":
                item["reason"] = "inbound_original_not_confirmed"
            elif kind == "unknown":
                item["reason"] = "inbound_message_kind_unconfirmed"
            else:
                item["reason"] = "inbound_binding_conflict"
        yield item


def operator_item(item):
    return {"uid": item["uid"], "email_id": item["id"], "message_date": item.get("message_date"),
            "type": item.get("parsed_kind") if item.get("parsed_kind") not in (None, "unknown")
            else ("human_message" if item["kind"] == "unknown" and item.get("source_kind") == "human_reply"
                  else item.get("source_kind", "unknown")),
            "classification": item["kind"], "outbound_link": item.get("outbound_link"),
            "crm_import": item.get("import_status"),
            "affected_accounts": len(item.get("scope_accounts", ())),
            "reason": item.get("reason"), "detail": item.get("detail")}


def resolve(state, uid):
    """Record an operator decision about the exact reconciled UID."""
    if not sys.stdin.isatty():
        raise Blocked("inbound_operator_decision_requires_terminal")
    path = state / SNAPSHOT
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        snapshot = read(path)
        review = snapshot.get("review") or {}
        matches = [item for item in review.get("items", ()) if item["uid"] == uid]
        if len(matches) != 1:
            raise Blocked("inbound_uid_not_in_snapshot")
        item = matches[0]
        if not item.get("fingerprint"):
            raise Blocked("inbound_uid_requires_complete_message")
        if item["kind"] not in {"unknown", "human_reply"}:
            raise Blocked("inbound_item_already_classified")
        print(json.dumps(operator_item(item), ensure_ascii=False))
        operator = getuser()
        decision = input("After checking this UID in INBOX and CRM, enter unrelated, historical or refusal: ").strip()
        if not operator or not applicable_decision(item, decision):
            raise Blocked("inbound_operator_decision_invalid")
        confirmation = {
            "unrelated": "Verified independent conversation with no possible client reply or DSN? [yes]: ",
            "historical": "Verified chronology from a reliable source and no possible client reply or DSN? [yes]: ",
            "refusal": "Confirmed request to stop contact in the bound reply? [yes]: ",
        }
        if input(confirmation[decision]).strip() != "yes":
            raise Blocked("inbound_operator_decision_unconfirmed")
        evidence = input("Evidence source (local reference without message content): ").strip()
        if not evidence:
            raise Blocked("inbound_operator_evidence_required")
        decisions_path = state / DECISIONS
        decisions = json.loads(decisions_path.read_text()) if decisions_path.exists() else {}
        if not isinstance(decisions, dict):
            raise Blocked("inbound_operator_decisions_invalid")
        key = str(uid)
        decisions[key] = dict(target=snapshot["target"], uidvalidity=review["uidvalidity"],
                              item=item, decision=decision, operator=operator, evidence_source=evidence,
                              checked_at=datetime.now(UTC).isoformat())
        save(decisions_path, decisions)


def applicable_decision(item, decision):
    if not item.get("fingerprint"):
        return False
    if decision == "refusal":
        return item["kind"] == "human_reply"
    return (decision in {"unrelated", "historical"} and item["kind"] == "unknown"
            and item.get("has_explicit_crm_link") is False)


def reconcile(api, state, emails, *, attestation=None, debug=False, wait=False, mail=None, config=None):
    """Update the local cache atomically. CRM and IMAP operations are reads."""
    import control_mail_health as mail_health

    config = config or state / CONFIG
    snapshot = state / SNAPSHOT
    with snapshot.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        previous = json.loads(snapshot.read_text()) if snapshot.exists() else {}
        if not isinstance(previous, dict):
            raise Blocked("inbound_checkpoint_invalid")
        result = {"last_success": previous.get("last_success"), "counts": {}, "status": "HOLD",
                  "reason": "inbound_configuration_missing", "initial": previous.get("initial"),
                  "stop_events": previous.get("stop_events", []),
                  "target": previous.get("target"), "checkpoint": previous.get("checkpoint", {}),
                  "attestation": previous.get("attestation"),
                  "last_review": previous.get("review") or previous.get("last_review"),
                  "recovery_history": previous.get("recovery_history", []),
                  "discontinuities": previous.get("discontinuities", [])}
        review = None
        failure = {}
        try:
            with diagnostic(debug, "Read IMAP configuration for reconciliation", failure=failure):
                settings = read_config(config)
                if settings["crm_url"] != api.base_url:
                    raise Blocked("inbound_crm_origin_mismatch")
            target = [api.base_url, settings["mail_account_id"], settings["host"], settings["port"],
                      settings["user"], hashlib.sha256(api.key.encode()).hexdigest()]
            same_target = previous.get("target") == target
            cache = previous.get("checkpoint", {}) if same_target else {}
            if not same_target:
                result["last_success"] = None
            retained = attestation if attestation is not None else previous.get("attestation") if cache else None
            previous_origin = (previous.get("target") or [None])[0]
            result["stop_events"] = [
                {**event, "crm_url": event.get("crm_url", previous_origin) or ""}
                for event in result["stop_events"]]
            other_stops = [event for event in result["stop_events"]
                           if event["crm_url"] != api.base_url]
            stops = {(event["original_email_id"], event["recipient"], event["reason"]): event
                     for event in result["stop_events"] if event["crm_url"] == api.base_url}
            if callable(emails):
                with diagnostic(debug, "CRM Email", api=api, failure=failure):
                    emails = emails()
            # Preserve events positively bound by the pre-ledger reconciler.
            if same_target:
                message_counts = Counter(row.get("messageId") for row in emails.values())
                sent_by_message = {row["messageId"]: row for row in emails.values()
                                   if row.get("status") == "Sent" and row.get("messageId")
                                   and message_counts[row["messageId"]] == 1}
                for old in (result["last_review"] or {}).get("items", ()):
                    refs = old.get("original_message_ids", [])
                    outgoing = sent_by_message.get(refs[0], {}) if len(refs) == 1 else {}
                    if (old.get("outbound_link") == "confirmed" and outgoing.get("parentType") == "Account"
                            and outgoing.get("parentId") and
                            str(outgoing.get("to") or "").strip().casefold() == old.get("correspondent")
                            and (not old.get("bound_account") or old["bound_account"] == outgoing["parentId"])):
                        if event := stop_event(dict(old, bound_account=outgoing["parentId"], bound_email=outgoing["id"])):
                            stops[(event["original_email_id"], event["recipient"], event["reason"])] = dict(
                                event, crm_url=api.base_url)
            result["stop_events"] = other_stops + list(stops.values())
            with InboundIMAP(settings["host"], settings["port"], debug=debug, failure=failure) as connection:
                with diagnostic(debug, "IMAP AUTH", failure=failure):
                    imap_result(connection.login(connection._quote(settings["user"]), settings["password"]))
                with diagnostic(debug, "EXAMINE INBOX", failure=failure):
                    validity, uidnext, uids = inventory(connection)
                with diagnostic(debug, "IMAP fetch and parse", failure=failure):
                    unchanged = validity == cache.get("uidvalidity")
                    stored = cache.get("items", {}) if unchanged else {}
                    parsed = {str(uid): fetch(connection, uid) for uid in uids}
                with diagnostic(debug, "EXAMINE INBOX recheck", failure=failure):
                    if inventory(connection) != (validity, uidnext, uids):
                        raise Blocked("imap_inventory_changed")
            # RFC 9051 §2.3.1.1 permits gaps between assigned UIDs.
            # Keep unresolved risks across deletions. Confirmed stops already have a durable ledger.
            prior = result["last_review"] or {}
            reviewed = {str(item["uid"]): item for item in prior.get("items", ())
                        if prior.get("uidvalidity") == validity and item.get("fingerprint")
                        and item["fingerprint"] == stored.get(str(item["uid"]), {}).get("fingerprint")}
            removed = stored.keys() - parsed.keys()
            pending = dict(cache.get("pending", {}))
            for key in removed & reviewed.keys():
                old = reviewed[key]
                if old["kind"] == "unknown":
                    pending[f"imap:{validity}:{key}"] = old["scope_accounts"]
            lost = bool(previous.get("checkpoint") and not same_target or
                         cache and (not unchanged or uidnext < cache["uidnext"] or removed - reviewed.keys()
                                   or any(int(key) < cache["uidnext"] for key in parsed.keys() - stored.keys())
                                   or any(stored[key]["fingerprint"] != parsed[key].get("fingerprint")
                                          if stored[key].get("fingerprint")
                                          else cache.get("version") == CACHE_VERSION and stored[key] != parsed[key]
                                          for key in stored.keys() & parsed.keys())))
            broken_history = lost or cache.get("broken_history", False)
            checked = datetime.now(UTC)
            checkpoint = dict(version=CACHE_VERSION, uidvalidity=validity, uidnext=uidnext,
                              items=parsed, broken_history=broken_history, pending=pending)
            result.update(target=target, checkpoint=checkpoint,
                          attestation=previous.get("attestation") if cache else None)
            if lost and not cache.get("broken_history"):
                result["discontinuities"].append(dict(
                    target=previous["target"], detected_at=checked.isoformat(),
                    checkpoint=previous["checkpoint"]))
            recovered = next((entry for entry in reversed(result["recovery_history"])
                              if entry["baseline"]["target"] == target
                              and entry["baseline"]["uidvalidity"] == validity), None)
            recovery_baseline = dict(target=target, uidvalidity=validity, uidnext=uidnext,
                                     confirmed_at=checked.isoformat(),
                                     owner_review_date=checked.astimezone(
                                         ZoneInfo("Europe/Moscow")).date().isoformat())
            with diagnostic(debug, "Message matching", failure=failure):
                items = match(parsed, emails)
                decisions = read(state / DECISIONS)
                initial = result["initial"]
                baseline = (initial if initial and initial["target"] == target
                            and initial["uidvalidity"] == validity else None)
                if recovered:
                    baseline = recovered["baseline"]
                import_baseline = baseline
                if broken_history:
                    baseline = recovery_baseline
                for item in items:
                    decision = decisions.get(str(item["uid"]), {})
                    if (decision.get("target") == target and decision.get("uidvalidity") == validity
                            and isinstance(decision.get("item"), dict)
                            and all(item.get(key) == value for key, value in decision["item"].items())
                            and decision.get("operator")
                            and decision.get("evidence_source")
                            and applicable_decision(item, decision.get("decision"))):
                        item["kind"] = decision["decision"]
                    if event := stop_event(item):
                        stops[(event["original_email_id"], event["recipient"], event["reason"])] = dict(
                            event, crm_url=api.base_url)
                    classify_unbound(item, baseline)
                result["stop_events"] = other_stops + list(stops.values())
                counts = Counter(
                    ("permanent" if item["dsn_status"].startswith("5.") else "temporary")
                    if item["kind"] == "dsn" else item["kind"] for item in items
                )
            archived = {eid: row for eid, row in emails.items() if row.get("status") == "Archived"}
            cutoff = baseline["confirmed_at"] if baseline else None
            prior_safe = {old["id"]: old for old in [*reviewed.values(), *prior.get("archive_items", ())]
                          if same_target and old.get("id") and old.get("message_id")
                          and old["kind"] in {"unrelated", "service", "auto_reply"}}
            for eid in archived:
                pending.pop(eid, None)
            for old in prior.get("archive_items", ()):
                if same_target and old["kind"] == "unknown" and old["id"] not in archived:
                    pending[old["id"]] = old["scope_accounts"]
            archive_items = [dict(id=key, kind="unknown", scope_accounts=scope)
                             for key, scope in pending.items() if key not in archived]
            with diagnostic(debug, "Classify unmatched CRM Email", api=api, failure=failure):
                for item in classify_archive(api, archived, items, emails):
                    old = prior_safe.get(item["id"])
                    row = archived[item["id"]]
                    if (old and old["message_id"] == row.get("messageId")
                            and item.get("reason") == "inbound_no_client_match"):
                        item.update(kind=old["kind"], message_id=old["message_id"])
                    # Only the confirmed historical window can exempt an unmatched human letter.
                    if (item["kind"] == "historical" and not archived_before_checkpoint(row, cutoff)
                            and (row.get("isAutoReply") is not True
                                 or item.get("reason") == "inbound_dsn_details_unconfirmed")):
                        item["kind"] = "unknown"
                    archive_items.append(item)
                    if event := stop_event(item):
                        stops[(event["original_email_id"], event["recipient"], event["reason"])] = dict(
                            event, crm_url=api.base_url)
                        result["stop_events"] = other_stops + list(stops.values())
            result["archive_counts"] = dict(Counter(
                ("dsn_permanent" if item["dsn_status"].startswith("5.") else "dsn_temporary")
                if item["kind"] == "dsn" else item["kind"] for item in archive_items
            ), processed=len(archive_items))
            result["archive_unresolved"] = [dict(email_id=item["id"], affected_accounts=len(item["scope_accounts"]))
                                            for item in archive_items if item["kind"] == "unknown"]
            result["permanent_stop_addresses"] = len({event["recipient"] for event in stops.values()
                                                      if event["reason"] == "dsn_permanent"})
            with diagnostic(debug, "Inbound Watermark API", api=api, failure=failure):
                watermark = api.request("GET", "LexRadarInboundWatermark")
            candidate = dict(retained or {}, items=items, archive_items=archive_items, archive_checkpoint=cutoff,
                             mail_account_id=settings["mail_account_id"],
                             folder="INBOX", uidnext=uidnext, uidvalidity=validity,
                             reviewed_at=checked.isoformat(), initial_confirmed=bool(baseline))
            result.update(checkpoint=checkpoint, counts=dict(counts, processed=len(items)),
                          review=candidate, reason="inbound_import_incomplete")
            if broken_history:
                candidate["retention_and_routing_verified"] = False
                candidate["initial_confirmed"] = False
            verified = verified_items(candidate, emails, Counter(row.get("messageId") for row in emails.values()))
            with diagnostic(debug, "Inbound Watermark and import coverage", failure=failure):
                covered_at = datetime.now(UTC)
                coverage(candidate, watermark, emails, verified, covered_at,
                         require_attestation=False, check_import=False)
                result["inventory_checked_at"] = checked.isoformat()
                result["import_coverage"] = live_import_gaps(items, archived, verified, cutoff, archive_items)
                result["import_coverage"]["new_inbox_without_import"] = sum(
                    item["import_status"] != "matched" and (
                        item["has_possible_account_link"] or item["has_explicit_crm_link"]
                        or import_baseline is not None and item["uid"] >= import_baseline["uidnext"])
                    for item in items)
            mail = mail if mail is not None else mail_health.live_observations(api)
            if any(mail_health.status(mail, protocol, datetime.now(UTC)) != "OK"
                   for protocol in ("imap", "smtp")):
                raise Blocked("inbound_mail_health_unavailable")
            if attestation is not None and (broken_history or stamp(attestation["covered_since"]) > checked):
                raise Blocked("inbound_history_attestation_invalid")
            result["attestation"] = retained
            result.update(last_success=checked.isoformat(), status="OK",
                          reason="inbound_coverage_reconciled")
            unscoped = any(item["kind"] == "unknown" and not item["scope_accounts"]
                           for item in [*items, *archive_items])
            if not broken_history and unscoped:
                result.update(status="HOLD", reason="inbound_risk_scope_unconfirmed")
            elif not broken_history and not baseline and not (retained or {}).get("retention_and_routing_verified"):
                result.update(status="HOLD", reason="inbound_history_attestation_required")
            elif broken_history:
                result.update(status="HOLD", reason="inbound_history_discontinuity",
                              recovery_preview=dict(
                                  checked_at=checked.isoformat(), baseline=recovery_baseline,
                                  import_coverage=result["import_coverage"],
                                  archive_counts=result["archive_counts"],
                                  counts=result["counts"], unscoped_hold=unscoped,
                                  permanent_stop_addresses=result["permanent_stop_addresses"]))
            elif counts["unknown"] or result["archive_unresolved"]:
                result["reason"] = "inbound_candidate_holds"
            review = candidate
            result.pop("last_review", None)
        except (FileNotFoundError, Blocked, Hold, OSError, imaplib.IMAP4.error,
                KeyError, ValueError, TypeError, IndexError, AttributeError) as exc:
            if isinstance(exc, Blocked):
                result["reason"] = str(exc)
            elif not isinstance(exc, FileNotFoundError):
                result["reason"] = "inbound_sources_unavailable"
            review = result.get("review")
            if review:
                review["retention_and_routing_verified"] = False
                review["initial_confirmed"] = False
            if failure:
                result["failure"] = failure
        result["operator_items"] = [operator_item(item) for item in (review or {}).get("items", ())
                                    if item["kind"] == "unknown"]
        result["history_verified"] = bool((review or {}).get("retention_and_routing_verified"))
        result["initial_checkpoint_confirmed"] = bool(result["initial"])
        save(snapshot, result)
    return review, {key: result[key] for key in (
        "counts", "last_success", "status", "reason", "operator_items", "history_verified",
        "initial_checkpoint_confirmed", "import_coverage", "archive_counts", "archive_unresolved",
        "permanent_stop_addresses", "failure"
    ) if key in result} | {"stop_events": [
        event for event in result["stop_events"]
        if event.get("crm_url", (previous.get("target") or [None])[0]) == api.base_url]}


def reconcile_mailbox(state, *, debug=False, wait=False):
    from control_sales_live_read import read_rows
    from src.lexradar.espo_export import API

    failure = {}
    try:
        with diagnostic(debug, "Read IMAP configuration", failure=failure):
            settings = read_config(state / CONFIG)
        with diagnostic(debug, "CRM API credentials", failure=failure):
            api = API(base_url=settings["crm_url"])

        def emails():
            return {row["id"]: row for row in read_rows(
                api, "Email", "id,status,createdAt,parentType,parentId,to," + EMAIL_FIELDS)}

        with diagnostic(False, "Reconciliation", failure=failure):
            _, result = reconcile(api, state, emails, debug=debug, wait=wait)
    except Exception:
        return {"status": "HOLD", "reason": failure["reason"], "failure": failure}
    return result
