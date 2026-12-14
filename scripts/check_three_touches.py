"""Rehearse STANDARD pilot attachments and slots locally, without CRM or mail access."""

import argparse
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path

from playwright.sync_api import Error as ChromiumError
from pypdf import PdfReader

from control_followup import sent_time
from control_mail_health import read
from control_mailing import load_settings
from control_results import read_file
from control_second_touch import (
    APPROVED_COVER, Blocked, CRM_REPORT, DOSSIER_REPORT, PILOTS, Queue,
    artifact, cover_letter, dated_coupon, digest, published_med_review,
    render_reviewed_pdf, repeat_slots, simulate_schedule, simulate_technical_transfer,
)
from src.lexradar.contact_admission import MOSCOW, ContactSnapshot, assess_contact
from src.lexradar.contact_materials import COUPON_CONTRACT_TERMS, coupon_expiry
from src.lexradar.pdf_export import write_html_pdf


def check_slots(now, settings, original_sent):
    second_slots = list(repeat_slots(now, settings, Queue.LEGAL_RED_TEAM))
    third_slots = list(repeat_slots(now, settings, Queue.FINAL_OFFER))
    assert second_slots and third_slots and set(second_slots).isdisjoint(third_slots)
    assert all(len({slot.astimezone(MOSCOW).date() for slot in slots}) == 2
               for slots in (second_slots, third_slots))
    assert {slot.minute % 15 for slot in second_slots} == {5}
    assert {slot.minute % 15 for slot in third_slots} == {10}
    row = dict(email_id="pilot", account_id="pilot", recipient="pilot@example.invalid",
               status="READY", business_state="sent_1", stage=Queue.LEGAL_RED_TEAM,
               evidence_valid_until=(now + timedelta(minutes=10)).isoformat(), token="pilot",
               original_sent_at=original_sent.isoformat(), attach_original=True)
    report = dict(occupied=[second_slots[0].isoformat()], repeat_occupied=[], rows=[row],
                  primary_scope_verified=True)
    result = simulate_schedule(report, {}, settings, now)
    assignment = result["assignments"]["pilot:legal_red_team"]
    assert assignment["slot"] == second_slots[1].isoformat()
    report["rows"].append(dict(row, email_id="duplicate"))
    assert simulate_schedule(report, result, settings, now)["assignments"] == result["assignments"]
    report["rows"] = [dict(row, business_state="STOP", status="HOLD")]
    assert simulate_schedule(report, result, settings, now)["assignments"][
        "pilot:legal_red_team"]["status"] == "CANCELLED"
    third = dict(row, stage=Queue.FINAL_OFFER, business_state="sent_2")
    report["rows"] = [third]
    assert simulate_schedule(report, {}, settings, now)["assignments"][
        "pilot:final_offer"]["slot"] == third_slots[0].isoformat()
    return second_slots[1], third_slots[0]


def check_intervals(now, original_sent):
    snapshot = ContactSnapshot(
        organization_id="pilot", proposal_cycle="pilot", checked_at=now,
        valid_until=now + timedelta(minutes=10), proposal_sent_at=original_sent,
        lawful_contact=True, permission_evidence="offline rehearsal", replied=False, refused=False,
        consent_withdrawn=False, negotiating=False, contracted=False, undeliverable=False,
        prohibited=False, hold=False, legacy_followup_active=False, binding_verified=True,
        original_proposal_verified=True, materials_validated=True, history_reconciled=True,
    )
    second = assess_contact(snapshot, Queue.LEGAL_RED_TEAM, now=now, occupied=set(), paused=False)
    assert second.allowed and second.attach_original_proposal
    for days in (4, 5, 14, 15):
        case = snapshot.model_copy(update={"proposal_sent_at": now - timedelta(days=days)})
        second = assess_contact(case, Queue.LEGAL_RED_TEAM, now=now, occupied=set(), paused=False)
        assert second.allowed == (days >= 5)
        assert second.attach_original_proposal == (days >= 15)
    for days in (None, 4, 5):
        case = snapshot.model_copy(update={"second_sent_at": now - timedelta(days=days) if days else None})
        third = assess_contact(case, Queue.FINAL_OFFER, now=now, occupied=set(), paused=False,
                               simulate_final_offer=True)
        assert third.allowed == (days == 5)
        if days == 5:
            for flag in ("replied", "refused", "undeliverable", "hold", "negotiating", "contracted"):
                stopped = assess_contact(case.model_copy(update={flag: True}), Queue.FINAL_OFFER,
                                         now=now, occupied=set(), paused=False, simulate_final_offer=True)
                assert not stopped.allowed and stopped.reason == flag


def attachment(root, role, filename, data):
    (root / filename).write_bytes(data)
    assert PdfReader(BytesIO(data)).pages
    return dict(role=role, filename=filename, path=filename, sha256=digest(data))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="empty private output directory")
    parser.add_argument("--state-dir", type=Path, default=Path(".control-center-state"))
    args = parser.parse_args()
    state, output = args.state_dir.resolve(), args.output.resolve()
    if not output.is_dir() or any(output.iterdir()) or output.is_relative_to(state):
        parser.error("output must be an empty directory outside the source state")

    report = read(state / CRM_REPORT)
    rows = {row["email_id"]: row for row in report["rows"]}
    pilots = {row["domain"]: (eid, row) for eid, row in read(state / DOSSIER_REPORT)["rows"].items()
              if row["domain"] in PILOTS}
    assert pilots.keys() == PILOTS
    now = datetime.now(UTC)
    settings = load_settings(state / "mailing-settings.json")
    review, review_pdf = published_med_review("MED", state_dir=state)
    complete = True
    for domain, (eid, pilot) in sorted(pilots.items()):
        saved = rows[eid]
        original_sent = sent_time(saved["original_sent_at"])
        check_intervals(now, original_sent)
        slot2, slot3 = check_slots(now, settings, original_sent)
        root = output / domain
        root.mkdir(mode=0o700)
        bundle = pilot["bundle"]
        original = attachment(root, "sent_proposal", "Original-proposal.pdf",
                              artifact(state, pilot["original"], "pdf"))
        scenario_file = root / "Stress-test.pdf"
        try:
            render_reviewed_pdf(artifact(state, bundle["html"], "template").decode(), scenario_file)
        except Blocked as exc:
            if str(exc) != "chromium_render_unavailable":
                raise
            print(f"{domain}: Chromium недоступен. Второе касание проверяется на сохранённом PDF.")
            complete = False
            scenario_pdf = artifact(state, bundle["pdf"], "pdf")
        else:
            scenario_pdf = scenario_file.read_bytes()
            proposal_dir = Path(pilot["dossier"]["path"]).parent.parent
            assert digest(read_file(state, proposal_dir / "proposal.pdf", 25_000_000)) == original["sha256"]
            html = read_file(state, proposal_dir / "proposal.html", 10_000_000).decode()
            rerendered = root / "Proposal-rerendered.pdf"
            write_html_pdf(html, rerendered)
            assert PdfReader(rerendered).pages
        scenario = attachment(root, "stress_test_pdf", scenario_file.name, scenario_pdf)
        attachments = [scenario, original]
        subject, body = cover_letter(APPROVED_COVER.read_bytes(), saved["organization"],
                                     f"https://{domain}", [item["filename"] for item in attachments])
        assert all(item["filename"] in body for item in attachments)
        package = dict(account_id="pilot", recipient="pilot@example.invalid",
                       subject=subject, body=body, key="technical-second", token="technical-second",
                       attachments=attachments, evidence_valid_until=(now + timedelta(minutes=10)).isoformat())
        assert simulate_technical_transfer(root, package, slot=slot2) == 2
        print(f"{domain}: сохранённые касания {saved['last_sent']}, {saved['reason']}. "
              "Первый PDF и второе письмо с двумя вложениями проверены.")

        checklist = root / "Checklist.pdf"
        try:
            write_html_pdf(artifact(state, bundle["checklist_html"], "template").decode(),
                           checklist, proposal_print_style=False)
        except ChromiumError:
            complete = False
            print(f"{domain}: третий комплект требует штатного Chromium.")
            continue
        third_files = [
            attachment(root, "industry_review_pdf", f"MED-v{review['version']}.pdf", review_pdf),
            attachment(root, "checklist_pdf", checklist.name, checklist.read_bytes()),
        ]
        coupon = dict(code=digest(domain.encode()), proposal_email_id="pilot",
                      proposal_document_id="pilot", proposal_sha256=original["sha256"],
                      currency="RUB", original_price="100", final_price="85", discount_amount="15",
                      extended_original_price="200", extended_final_price="170",
                      activation_terms=COUPON_CONTRACT_TERMS, activation_basis="contract_signed",
                      expires_at_rule="actual_third_sent_moscow_plus_7_calendar_days")
        named = dict(organization=saved["organization"], website=f"https://{domain}",
                     source_proposal=original_sent.astimezone(MOSCOW).strftime("%d.%m.%Y"),
                     contact_name="Тестовый Получатель",
                     contact_email="pilot@example.invalid", contact_phone="")
        package.update(subject="Техническая проверка третьего касания",
                       body="<p>Технический черновик.</p><p>" + COUPON_CONTRACT_TERMS + "</p>",
                       key="technical-third", token="technical-third", attachments=third_files,
                       coupon=coupon, coupon_recipient=named, coupon_binding=digest(domain.encode()))
        assert simulate_technical_transfer(root, package, slot=slot3) == 3
        for days in (0, 1):
            slot = slot3 + timedelta(days=days)
            dated_dir = root / str(days)
            dated_dir.mkdir()
            item, data = dated_coupon(package, slot, dated_dir)
            text = PdfReader(BytesIO(data)).pages[0].extract_text()
            assert coupon_expiry(slot).strftime("%d.%m.%Y") in text
            assert named["contact_name"] in " ".join(text.split())
            if days == 0:
                first_hash = item["sha256"]
            else:
                assert item["sha256"] != first_hash
        print(f"{domain}: третий технический черновик, три PDF и две даты именного купона проверены.")
    return 0 if complete else 2


if __name__ == "__main__":
    raise SystemExit(main())
