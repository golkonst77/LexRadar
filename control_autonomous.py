"""One P0.7 reconciliation per invocation, or a periodic Control Center preview."""

import argparse
import fcntl
import json
import threading
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

import control_mail_health as mail_health
from control_followup import JOURNALS, control_bindings
from control_mailing import SETTINGS_PATH
from control_sales_live_read import diagnose
from control_second_touch import OPERATOR_EVIDENCE, RepeatPreviewAPI, load_reconciliation_bundle
from src.lexradar.espo_export import save

INTERVAL = timedelta(minutes=5)
INBOUND_INTERVAL = timedelta(minutes=4)
REPORT = "autonomous-preview.json"
WRITE_BLOCKERS = ("sender_interlock_unverified", "live_inbound_contract_unaccepted",
                  "live_attachment_and_draft_contract_unverified")


def cycle(state, evidence=None, mode="read-only", *, api_factory=RepeatPreviewAPI):
    if mode not in {"read-only", "dry-run", "work"}:
        raise ValueError("invalid autonomous mode")
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state / "autonomous.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"status": "BUSY", "mode": mode}
        previous = mail_health.read(state / REPORT)
        result = {"mode": mode, "status": "HOLD", "write_enabled": False,
                  "write_blockers": WRITE_BLOCKERS,
                  "crm_checked_at": previous.get("crm_checked_at"),
                  "attempted_at": datetime.now(UTC).isoformat()}
        try:
            source = evidence or state / OPERATOR_EVIDENCE
            batch = load_reconciliation_bundle(source, optional=evidence is None)
            bindings, warnings = control_bindings(state, JOURNALS)
            health = mail_health.read(state / "mail-health.json")
            with TemporaryDirectory(prefix="lexradar-autonomous-") as directory:
                report = diagnose(api_factory(), bindings, warnings, state, batch,
                                  source.resolve().parent,
                                  Path(directory), lambda *_: None,
                                  autonomous=mode != "read-only", mail=health)
            decisions = report.pop("decisions", [])
            holds = (report["holds"] if mode == "read-only" else
                     dict(Counter(d["reason"] for d in decisions if d["status"] in {"HOLD", "EXCLUDED"})))
            result.update(status="HOLD" if mode == "work" else "OK",
                          crm_checked_at=report["as_of_moscow"], counts=report["counts"],
                          holds=holds, saved_permission_due=report["saved_permission_due"],
                          ready={stage: sum(d["status"] == "PLAN" and d["stage"] == stage for d in decisions)
                                 for stage in ("legal_red_team", "final_offer")} if mode != "read-only" else {},
                          materials_ready=sum(d.get("materials_ready") is True for d in decisions),
                          actions=[d for d in decisions if d["status"] == "PLAN"],
                          operator_actions=report.get("operator_actions", []))
        except Exception:
            # API errors may include response payloads or internal paths.
            result["holds"] = {"reconciliation_unavailable": 1}
        result["next_check_at"] = (datetime.now(UTC) + INTERVAL).isoformat()
        save(state / REPORT, result)
        return result


def start(state, evidence, stop, *, recheck, preview=False):
    if preview:
        from control_second_touch import refresh_live_preview

    def poll_inbound():
        while not stop.is_set():
            recheck.request()
            stop.wait(INBOUND_INTERVAL.total_seconds())

    def work():
        mode = "dry-run" if evidence else "read-only"
        interval = INTERVAL.total_seconds()
        while not stop.is_set():
            started = monotonic()
            try:
                cycle(state, evidence, mode)
                if preview:
                    refresh_live_preview(state, evidence)
            except OSError:
                pass
            stop.wait(interval - (monotonic() - started) % interval)

    if not preview:
        threading.Thread(target=poll_inbound, daemon=True, name="autonomous-inbound").start()
    threading.Thread(target=work, daemon=True, name="autonomous-preview").start()


class InboundRecheck:
    def __init__(self, state):
        self.state = state
        self.lock = threading.Lock()
        self.progress = None
        self.pending = False

    def request(self):
        with self.lock:
            if self.progress == ("running", None):
                self.pending = True
                return
            self.progress = ("running", None)
            threading.Thread(target=self.run, daemon=True, name="inbound-recheck").start()

    def run(self):
        from control_inbound import reconcile_mailbox

        while True:
            try:
                progress = ("done", reconcile_mailbox(self.state, wait=True))
            except Exception:
                # API errors can include internal paths or response payloads.
                progress = ("failed", None)
            with self.lock:
                if not self.pending:
                    self.progress = progress
                    return
                self.pending = False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=SETTINGS_PATH.parent)
    parser.add_argument("--evidence", type=Path)
    parser.add_argument("--mode", choices=("read-only", "dry-run", "work"), default="read-only")
    parser.add_argument("--confirm-work", action="store_true")
    args = parser.parse_args()
    if args.mode == "work" and not args.confirm_work:
        parser.error("--mode work requires --confirm-work")
    result = cycle(args.state_dir, args.evidence, args.mode)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["status"] == "OK" else 2


if __name__ == "__main__":
    raise SystemExit(main())
