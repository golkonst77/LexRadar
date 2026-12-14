"""Generate second-touch PDFs locally from the saved CRM-only reconciliation."""
import argparse
import fcntl
import json
import shutil
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from sqlite3 import Error as SQLiteError
from tempfile import mkdtemp

from control_followup import check_local_call_action
from control_second_touch import (
    CRM_REPORT, ID, INHERITED_COMPLAINT_VERSION, MOSCOW, RENDERED, SETTINGS_PATH,
    Blocked, Queue, artifact, digest, inherited_complaint_html, render_inputs,
    render_prepared, save, saved_admission,
)

JOURNAL = "second-touch-batch.json"
PILOT_SIZE = 10
PENDING_REASONS = {
    "stress_test_not_generated", "stress_test_render_failed", "individual_stage_review_unconfirmed",
}


def load(path):
    return json.loads(path.read_text()) if path.exists() else {}


def snapshot(state):
    report, admission = saved_admission(state, crm_only=True)
    if report.get("refresh_failed"):
        raise Blocked("saved_reconciliation_failed")
    candidates = {row["email_id"]: row for row in report["rows"]}
    packages = {row["email_id"]: row for row in admission["rows"]}
    if len(candidates) != len(report["rows"]) or len(packages) != len(admission["rows"]):
        raise Blocked("saved_admission_snapshot_ambiguous")
    accounts = Counter(row["account_id"] for row in candidates.values())
    return candidates, packages, accounts


def eligible(state, candidate, package, accounts):
    eid, aid, address = (candidate[field] for field in ("email_id", "account_id", "recipient"))
    if (candidate.get("business_state") == "STOP" or candidate.get("reason") not in PENDING_REASONS
            or candidate.get("last_sent") != 1 or candidate.get("crm_status") != "Sent"
            or candidate.get("crm_send_at") or accounts[aid] != 1):
        return False
    materials = package.get("materials", {})
    original = materials.get("sent_proposal", {})
    if (not ID.fullmatch(eid) or not ID.fullmatch(aid) or not address
            or package.get("stage") != Queue.LEGAL_RED_TEAM or package.get("dossier_status") != "matched"
            or materials.get("complaint_basis") != INHERITED_COMPLAINT_VERSION
            or original.get("attachment_bound") is not True or original.get("email_id") != eid
            or original.get("account_id") != aid or package.get("account_id") != aid
            or package.get("recipient") != address or not package.get("recipient_id")
            or original.get("recipient_id") != package["recipient_id"]):
        return False
    try:
        check_local_call_action(state, eid, aid)
    except ValueError:
        return False
    permission = load(state / "mailing-permissions.json").get(eid, {})
    if isinstance(permission, dict) and permission.get("refused") is True:
        return False
    for name in ("crm-inbound-stops.json", "inbound-reconciliation.json"):
        for event in load(state / name).get("stop_events", []):
            if (event["recipient"] == address and event["reason"] in {"dsn_permanent", "dsn_temporary"}
                    or event["account_id"] == aid and (event["original_email_id"] == eid
                    or event["recipient"] == address or event["reason"] == "refusal")):
                return False
    sent = datetime.fromisoformat(materials["variables"]["proposal_sent_date"]).date()
    return (datetime.now(MOSCOW).date() - sent).days >= 5


def current_pdf(state, materials, previous, html=None):
    validation = previous.get("legal_validation", {})
    if (previous.get("root") != str(state) or previous.get("inputs_sha256") != render_inputs(materials)
            or validation.get("status") != "INHERITED"):
        return None
    if html is None:
        html = inherited_complaint_html(state, materials)
    if validation.get("html_sha256") != digest(html.encode()):
        return None
    record = previous["stress_test_pdf"]
    if validation.get("artifact_sha256") != record.get("sha256"):
        raise Blocked("saved_pdf_binding_unconfirmed")
    artifact(state, record, "pdf")
    return record


def backup(state):
    target = Path(mkdtemp(prefix="second-touch-batch-backup.", dir=state))
    for name in (CRM_REPORT, RENDERED, JOURNAL):
        if (state / name).is_file():
            shutil.copy2(state / name, target / name)
    artifacts = state / "inbound-admission-artifacts"
    if artifacts.is_dir():
        shutil.copytree(artifacts, target / artifacts.name)
    return target.name


def run(state, mode, shared_lock):
    path = state / JOURNAL
    journal = load(path)
    pilot = journal.setdefault("pilot", [])
    verified = journal.setdefault("pilot_verified", {})
    results = journal.setdefault("rows", {})
    counts = Counter(generated=0, current=0, errors=0, ineligible=0, pending=0)
    fcntl.flock(shared_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        candidates, packages, accounts = snapshot(state)
        version = (state / CRM_REPORT).stat().st_ino
        rendered = load(state / RENDERED)
        if mode != "plan":
            for eid, record in list(verified.items()):
                try:
                    artifact(state, record, "pdf")
                except Blocked:
                    if mode == "all":
                        raise Blocked("pilot_pdf_missing_or_changed") from None
                    del verified[eid]
            if mode == "all" and (len(pilot) != PILOT_SIZE or set(pilot) != verified.keys()):
                raise Blocked("pilot_requires_ten_completed_pdfs")
        if mode != "plan":
            journal["backup"] = backup(state)
            save(path, journal)
    finally:
        fcntl.flock(shared_lock, fcntl.LOCK_UN)

    # Resume reserved pilot work before considering any additional organizations.
    for eid in dict.fromkeys([*pilot, *candidates] if mode == "pilot" else candidates):
        if mode == "pilot" and len(verified) == PILOT_SIZE:
            break
        if mode == "pilot" and eid in verified:
            continue
        fcntl.flock(shared_lock, fcntl.LOCK_EX)
        try:
            revision = (state / CRM_REPORT).stat().st_ino
            if revision != version:
                candidates, packages, accounts = snapshot(state)
                version = revision
            candidate = candidates.get(eid)
            package = packages.get(eid, {})
            entry = {"account_id": candidate.get("account_id") if candidate else None}
            fatal = False
            try:
                if not candidate or not eligible(state, candidate, package, accounts):
                    status = "ineligible"
                    entry["reason"] = candidate.get("reason") if candidate else "candidate_missing"
                else:
                    materials = package["materials"]
                    previous = load(state / RENDERED).get(eid, {}) if mode != "plan" else rendered.get(eid, {})
                    html = inherited_complaint_html(state, materials) if mode == "plan" else None
                    existing = current_pdf(state, materials, previous, html)
                    if existing:
                        status = "current"
                        entry.update(existing)
                    elif mode == "plan":
                        status = "pending"
                    elif mode == "pilot" and eid not in pilot and len(pilot) == PILOT_SIZE:
                        continue
                    else:
                        if mode == "pilot" and eid not in pilot:
                            pilot.append(eid)
                            save(path, journal)
                        render_prepared(state, eid, row=package)
                        entry.update(load(state / RENDERED)[eid]["stress_test_pdf"])
                        status = "generated"
            except (Blocked, OSError, ValueError, TypeError, KeyError, SQLiteError) as exc:
                status = "errors"
                entry["reason"] = str(exc) if isinstance(exc, Blocked) else type(exc).__name__
                fatal = entry["reason"] == "chromium_render_unavailable"
            counts[status] += 1
            if mode != "plan":
                if mode == "pilot" and eid in pilot:
                    if status in {"generated", "current"}:
                        verified[eid] = {"path": entry["path"], "sha256": entry["sha256"]}
                    elif not fatal:
                        pilot.remove(eid)
                results[eid] = {**entry, "status": status, "at": datetime.now(MOSCOW).isoformat()}
                save(path, journal)
            if fatal:
                counts["halted"] = entry["reason"]
                break
        finally:
            fcntl.flock(shared_lock, fcntl.LOCK_UN)
    summary = dict(counts)
    summary["pilot_completed"] = len(verified)
    if mode != "plan":
        summary["backup"] = journal["backup"]
        journal["last_run"] = {"mode": mode, **summary}
        save(path, journal)
    print(json.dumps(summary, ensure_ascii=False))
    return int(bool(counts["errors"]) or mode == "pilot" and summary["pilot_completed"] != PILOT_SIZE)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("plan", "pilot", "all"))
    parser.add_argument("--state-dir", type=Path, default=SETTINGS_PATH.parent)
    args = parser.parse_args()
    state = args.state_dir.resolve(strict=True)
    try:
        with ((state / "second-touch-batch.lock").open("a") as batch_lock,
              (state / "second-touch.lock").open("a") as shared_lock):
            fcntl.flock(batch_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return run(state, args.mode, shared_lock)
    except BlockingIOError:
        print("second_touch_locked", file=sys.stderr)
    except Blocked as exc:
        print(str(exc), file=sys.stderr)
    except KeyboardInterrupt:
        print("interrupted: rerun the same command", file=sys.stderr)
        return 130
    return 1


if __name__ == "__main__":
    sys.exit(main())
