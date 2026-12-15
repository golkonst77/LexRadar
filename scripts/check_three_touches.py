"""Rehearse STANDARD pilot attachments and slots locally, without CRM or mail access."""

import argparse
import json
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from html import unescape
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from jinja2 import Environment, StrictUndefined
from playwright.sync_api import Error as ChromiumError
from pypdf import PdfReader

from control_followup import sent_time
from control_mail_health import read
from control_mailing import load_settings
from control_results import read_file
from control_sales_dry_run import key_for
from control_second_touch import (
    CRM_REPORT, DOSSIER_REPORT, PILOTS, Queue, COUPON_TEMPLATE, COUPON_TEMPLATE_SHA256,
    artifact, coupon_price, digest, published_industry_review,
    technical_preview, repeat_slots, simulate_schedule, simulate_technical_transfer,
)
from src.lexradar.contact_admission import MOSCOW, ContactSnapshot, assess_contact
from src.lexradar.contact_materials import coupon_expiry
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


def pilot_coupon(original, organization, domain, sent, code, slot):
    """The three v2.5 PDFs have a single total, with an expired 25% promotion."""
    text = " ".join(" ".join(page.extract_text() for page in PdfReader(original).pages).split())
    assert domain in text and "КП v2.5" in text
    addressee = text.split("Кому:")[1].split("Сайт:")[0].split("„")[1].split("“")[0]
    assert addressee.replace("«", '"').replace("»", '"') in organization.replace("«", '"').replace("»", '"')
    assert "Стандартная стоимость: 45 000 ₽ Скидка 25%" in text
    total, = re.findall(r"ИТОГО ПО ПРЕДЛОЖЕНИЮ ([\d ]+) ₽", text)
    amount = Decimal(total.replace(" ", ""))
    savings = amount * Decimal("0.15")
    assert amount == 33750 and amount - savings == Decimal("28687.50")
    phone, address = re.search(r"(\+7 [\d -]+) (\S+@\S+) golwebstudio.ru", text).groups()
    template = COUPON_TEMPLATE.read_bytes()
    assert digest(template) == COUPON_TEMPLATE_SHA256
    expiry = coupon_expiry(slot).strftime("%d.%m.%Y")
    html = Environment(undefined=StrictUndefined, autoescape=True).from_string(template.decode()).render(
        demo=True, organization=organization, website="https://" + domain,
        source_proposal=sent.astimezone(MOSCOW).strftime("%d.%m.%Y"),
        contact_name="Голубев Константин Анатольевич", contact_phone=phone, contact_email=address,
        discount_percent=15, code=code, valid_through=expiry,
        basic_original_price=coupon_price(amount), basic_price=coupon_price(amount - savings),
        basic_savings=coupon_price(savings), extended_original_price="", extended_price="", extended_savings="")
    html = html.replace("Базовый тариф", "Итого по КП")
    return html, (organization, phone, address, code, expiry, "15%", "33 750,00 руб.", "28 687,50 руб.", "5 062,50 руб.",
                  "Голубев Константин Анатольевич", sent.astimezone(MOSCOW).strftime("%d.%m.%Y"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="empty private output directory")
    parser.add_argument("--state-dir", type=Path, default=Path(".control-center-state"))
    args = parser.parse_args()
    state, output = args.state_dir.resolve(), args.output.resolve()
    if not output.is_dir() or any(output.iterdir()) or output.is_relative_to(state):
        parser.error("output must be an empty directory outside the source state")

    if not __debug__:
        parser.error("checks require Python without -O")
    report = read(state / CRM_REPORT)
    materials = {row["email_id"]: row["materials"] for row in report["technical_admission"]}
    batch = read(state / "second-touch-batch.json")["rows"]
    rows = {row["email_id"]: row for row in report["rows"]}
    pilots = {row["domain"]: (eid, row) for eid, row in read(state / DOSSIER_REPORT)["rows"].items()
              if row["domain"] in PILOTS}
    assert pilots.keys() == PILOTS
    now = datetime.now(UTC)
    settings = load_settings(state / "mailing-settings.json")
    review, review_pdf = published_industry_review({"industry": "MED"}, state_dir=state)
    codes = set()
    files = []
    style = (COUPON_TEMPLATE.parent / "Checklist_v1.0.html").read_text().split("<style>")[1].split("</style>")[0]
    for domain, (eid, pilot) in sorted(pilots.items()):
        saved = rows[eid]
        original_sent = sent_time(saved["original_sent_at"])
        check_intervals(now, original_sent)
        _, slot3 = check_slots(now, settings, original_sent)
        root = output / domain
        root.mkdir(mode=0o700)
        bundle = pilot["bundle"]
        original = attachment(root, "sent_proposal", "Original-proposal.pdf",
                              artifact(state, pilot["original"], "pdf"))
        assert materials[eid]["sent_proposal"] == pilot["original"]
        assert pilot["original"]["account_id"] == saved["account_id"]
        organization = materials[eid]["variables"]["organization_name"]
        checklist_html = artifact(state, bundle["checklist_html"], "template").decode()
        sources = json.loads(read_file(state, bundle["sources"], 1_000_000))
        validation = json.loads(read_file(state, bundle["validation"], 1_000_000))
        assert sources["original_proposal_sha256"] == original["sha256"]
        assert sources["account_name"] == organization
        assert validation["checklist_html_sha256"] == bundle["checklist_html"]["sha256"]
        assert organization + " · https://" + domain in unescape(checklist_html)
        assert organization.strip().casefold() not in ("", "none", "null")
        files.append(root / original["filename"])
        if domain == "sun-clinic.ru":
            assert batch[eid]["reason"] == "dsn_permanent" and batch[eid]["status"] == "ineligible"
            print(f"{domain}: HOLD dsn_permanent, рабочего второго PDF нет.")
        else:
            preview = technical_preview(state, eid, crm_only=True)
            record, sent_pdf = preview["attachments"]
            assert record["role"] == "stress_test_pdf" and record["sha256"] == batch[eid]["sha256"]
            assert sent_pdf["sha256"] == original["sha256"]
            scenario = attachment(root, "stress_test_pdf", "Stress-test.pdf", artifact(state, record, "pdf"))
            files.append(root / scenario["filename"])
            assert simulate_technical_transfer(state, preview) == 2

        code = key_for(saved["account_id"], eid, Queue.FINAL_OFFER)[:12].upper()
        assert code not in codes
        codes.add(code)
        coupons = [pilot_coupon(root / original["filename"], organization, domain, original_sent,
                                code, slot3 + timedelta(days=day)) for day in (0, 1)]
        for day, (_, expected) in enumerate(coupons):
            assert expected[4] == (slot3.astimezone(MOSCOW).date() + timedelta(days=7 + day)).strftime("%d.%m.%Y")
        checklist = root / "Checklist.pdf"
        html = re.sub(r"<style>.*?</style>", "<style>" + style + "</style>", checklist_html, count=1, flags=re.S)
        write_html_pdf(html, checklist, proposal_print_style=False)
        pages = PdfReader(checklist).pages
        assert len(pages) == (2 if domain == "sun-clinic.ru" else 1)
        assert "После выполнения работ" in pages[-1].extract_text() and "Голубев" in pages[-1].extract_text()
        third = [attachment(root, "industry_review_pdf", f"MED-v{review['version']}.pdf", review_pdf),
                 attachment(root, "checklist_pdf", checklist.name, checklist.read_bytes())]
        files.extend(root / item["filename"] for item in third)
        for day, (html, expected) in enumerate(coupons):
            path = root / ("Coupon.pdf" if not day else "Coupon-plus1.pdf")
            write_html_pdf(html, path, proposal_print_style=False)
            page, = PdfReader(path).pages
            assert all(abs(float(size) * 25.4 / 72 - mm) < 0.5
                       for size, mm in zip((page.mediabox.width, page.mediabox.height), (210, 99)))
            text = " ".join(page.extract_text().split())
            assert all(value in text for value in expected), domain
            assert not re.search(r"\b(None|null)\b|example\.invalid", text, re.I)
            files.append(path)
            if not day:
                third.append(attachment(root, "coupon_pdf", path.name, path.read_bytes()))
        package = dict(account_id="pilot", recipient="pilot@example.invalid", subject="Проверка",
                       body="<p>Техническая проверка</p>", key="technical-third", token="technical-third",
                       attachments=third, evidence_valid_until=(now + timedelta(minutes=10)).isoformat())
        assert simulate_technical_transfer(root, package, slot=slot3) == 3
        print(f"{domain}: три PDF, две даты. В купоне один тариф.")
    assert len(set(files)) == len(files) == 17
    archive = output / "LexRadar-visual-HOLD.zip"
    with ZipFile(archive, "x", ZIP_DEFLATED) as z:
        for path in files:
            z.write(path, path.relative_to(output))
    with ZipFile(archive) as z:
        assert z.testzip() is None
        for path in files:
            data = z.read(str(path.relative_to(output)))
            assert data == path.read_bytes() and all(page.extract_text().strip() for page in PdfReader(BytesIO(data)).pages)
    print(archive)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ChromiumError:
        print("Chromium недоступен. Запустите в рабочем терминале.")
        raise SystemExit(2) from None
