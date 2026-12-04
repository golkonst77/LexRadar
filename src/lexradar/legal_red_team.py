"""Generate an internal P0.7.2 stress test from a saved dossier or demo JSON."""

import argparse
import hashlib
import json
import re
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from uuid import uuid4

APPROVED_TEMPLATE = (
    Path(__file__).resolve().parents[2] / "approved-templates" / "Legal_Red_Team_v1.2.html"
)
APPROVED_SHA256 = "3aefba98454d9d2e652b41c4d0d763c30849c609ff6e05a523bab5583c0aab40"

NOTICE = "Демонстрационный сценарий. Реального заявителя нет. Обращение не подавалось"
INTERNAL = "Не утверждено · для внутренней проверки"
LEGAL = "Требуется юридическая проверка применимой нормы, состава КоАП и санкции."
SCOPE = "Наблюдение относится к дате фиксации. Текущая работа сайта не проверялась."
TITLE = "Моделирование потребительского конфликта"


def host(url):
    parsed = urlsplit(str(url))
    if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username:
        raise ValueError("Expected HTTP(S) URL without credentials")
    return parsed.hostname.lower().rstrip(".").removeprefix("www.")


def episodes(packet, domain):
    from .proposal_rules import evaluate_rules

    items = {item.id: item for item in packet.data.evidence}
    pages = {page.evidence_id: page for page in packet.data.pages}
    materials = {**pages, **{doc.evidence_id: doc for doc in packet.data.documents}}
    result = []
    for rule in evaluate_rules(packet):
        if rule["rule_id"] in {1, 7}:
            for proof in rule["evidence"]:
                if not proof.get("complete_readable_text"):
                    continue
                material = materials[proof["evidence_id"]]
                url = proof.get("source") or proof["url"]
                if (host(url) != domain or host(material.requested_url) != domain
                        or material.reading.provenance != "reproduced"):
                    continue
                check = proof.get("check") or proof["policy_check"]
                quotes = proof.get("quotes") or [{"quote": None}]
                result.append(dict(
                    id=f'policy-{rule["rule_id"]}-{check}-{material.evidence_id}',
                    title=proof.get("label") or "Полнота сведений в опубликованной политике",
                    observation=proof.get("explanation") or proof["checked"],
                    evidence=[dict(url=url,
                                   captured_at=items[material.evidence_id].captured_at.isoformat(),
                                   quote=quote["quote"], evidence_id=material.evidence_id,
                                   pointer=(f'text/{quote["start"]}:{quote["end"]}'
                                            if quote["quote"] else "text"),
                                   artifacts=proof["artifacts"]) for quote in quotes],
                    legal_assessment=("Для оценки условий политики нужно сопоставить "
                                      "её формулировки с фактической обработкой данных."),
                    legal_status="unverified", applicable_norm=None, koap=None, sanction=None,
                    limits="Сохранённый текст описывает условия политики на дату фиксации.",
                    authority="Роскомнадзор, при подтверждении компетенции",
                    question="Сопоставить указанные положения политики с документами и практикой оператора.",
                ))
            continue
        if rule["rule_id"] not in {2, 3}:
            continue
        proof = rule["evidence"][0]
        page = pages[proof["evidence_id"]]
        if (page.reading.provenance != "reproduced" or page.http_status != 200
                or not any(a.kind == "html" for a in items[page.evidence_id].artifacts)):
            continue
        citations = [proof]
        if rule["rule_id"] == 2 and "response" in proof:
            citations.append(proof["response"])
            title = "Недоступная ссылка на документ рядом с формой"
            limits = "Единичный HTTP-ответ не доказывает отсутствия документа или согласия."
            question = ("Установить, был ли документ доступен пользователю до отправки формы "
                        "и какие сведения о работе с данными ему предоставлялись.")
        elif rule["rule_id"] == 2 and proof.get("form_check") == "consent_link_targets_policy":
            citations.append(proof["document"])
            title = "Ссылка на согласие ведёт к политике обработки данных"
            limits = "Назначение связанного документа установлено по сохранённому тексту."
            question = ("Установить, какой документ видел пользователь и как оператор "
                        "информировал его об условиях обработки.")
        elif rule["rule_id"] == 3 and proof.get("field", {}).get("checked") is True:
            if "document" in proof:
                citations.append(proof["document"])
            title = "Исходная отметка в поле согласия"
            limits = ("Разметка не устанавливает, мог ли пользователь снять отметку, "
                      "отправлялись ли данные и на каком основании их обрабатывали.")
            question = ("Установить, как работало поле в браузере и как оператор получал "
                        "и фиксировал волеизъявление пользователя.")
        else:
            continue
        if any(host(c["url"]) != domain
               or host(pages[c["evidence_id"]].requested_url) != domain for c in citations):
            continue
        result.append(dict(
            id=f"form-rule-{rule['rule_id']}", title=title,
            observation=(proof["checked"] if rule["rule_id"] == 2 else
                         "В сохранённой форме поле согласия уже отмечено."),
            evidence=[dict(url=c["url"], captured_at=items[c["evidence_id"]].captured_at.isoformat(),
                           quote=c["quote"], evidence_id=c["evidence_id"],
                           pointer=c["manifest_pointer"], artifacts=c["artifacts"])
                      for c in citations],
            legal_assessment=(
                "Если через форму собирались персональные данные, для правовой оценки "
                "важно установить, мог ли пользователь ознакомиться с условиями обработки."
                if rule["rule_id"] == 2 else
                "Если оператор опирался на согласие, для правовой оценки важно установить, "
                "какое действие пользователя выражало волю на обработку данных."
            ),
            legal_status="unverified", applicable_norm=None, koap=None, sanction=None,
            limits=limits, authority="Роскомнадзор, при подтверждении компетенции",
            question=question,
        ))
    return result


def confirmed_send(record, domain, as_of):
    """Read an explicit local copy of a confirmed send record and bind its original PDF."""
    if record is None:
        return None, None
    data = json.loads(record.read_text(encoding="utf-8"))
    if data["status"] != "Sent" or host(data["site_url"]) != domain:
        raise ValueError("Send record must confirm Sent for the dossier domain")
    value = data["dateSent"]
    sent = date.fromisoformat(value) if len(value) == 10 else datetime.fromisoformat(value).date()
    age = (as_of - sent).days
    if age < 0:
        raise ValueError("Send date is in the future")
    if age < 15 or not data.get("attachment"):
        return sent, None
    attachment = data["attachment"]
    root = record.resolve().parent
    pdf = (root / attachment["path"]).resolve()
    if not pdf.is_relative_to(root) or pdf.suffix.lower() != ".pdf":
        raise ValueError("Unsafe sent PDF reference")
    if not pdf.is_file():
        return sent, None
    content = pdf.read_bytes()
    if not content.startswith(b"%PDF-") or hashlib.sha256(content).hexdigest() != attachment["sha256"]:
        raise ValueError("Sent PDF does not match the confirmed attachment")
    return sent, dict(kind="sent_proposal", path=pdf.as_uri(), sha256=attachment["sha256"])


def email(template, name, url, sent, previous):
    raw = template.read_text(encoding="utf-8")
    subject = raw.split("## Тема письма\n", 1)[1].split("## Текст письма", 1)[0].strip()
    body = raw.split("## Текст письма\n", 1)[1].split("\n---", 1)[0].strip()
    for key, value in {
        "organization_name": f"«{name}»", "site_url": url,
        "risk_scenario_pdf_filename": "risk_scenario.pdf",
    }.items():
        subject = subject.replace("{{" + key + "}}", value)
        body = body.replace("{{" + key + "}}", value)
    body = re.sub(r"^\{\{contact_(phone|email)\}\}[^\S\n]*\n", "", body, flags=re.M)
    if previous:
        body = body.replace(
            "\nС уважением,",
            "\nДля удобства повторно прилагаю ранее направленное коммерческое предложение.\n\n"
            "С уважением,",
        )
    if "{{" in body or "{{" in subject:
        raise ValueError("Unresolved letter template field")
    review = "Сведения о нормах и санкциях в приложении требуют утверждения."
    if sent is None:
        review += " Ранее направленное КП не подтверждено."
    return (f"# Черновик письма\n\n> {INTERNAL}. {review}\n\n"
            f"**Тема:** {subject}\n\n{body}\n")


def render(data):
    raw = APPROVED_TEMPLATE.read_bytes()
    if hashlib.sha256(raw).hexdigest() != APPROVED_SHA256:
        raise ValueError("Approved stress-test template integrity mismatch")

    from jinja2 import Environment, StrictUndefined

    environment = Environment(autoescape=True, undefined=StrictUndefined, keep_trailing_newline=True)
    return environment.from_string(raw.decode("utf-8")).render(data)


def template_data(scenario, audit_date):
    records = []
    sanctions = []
    for number, item in enumerate(scenario["episodes"], 1):
        records.append(dict(
            number=number, title=item["title"], fact=item["observation"],
            evidence=[dict(url=proof["url"],
                           date=datetime.fromisoformat(proof["captured_at"]).strftime("%d.%m.%Y"),
                           description=proof["quote"] or proof["pointer"])
                      for proof in item["evidence"]],
            reasoning=item["legal_assessment"], norm="Точная норма подлежит юридической сверке.",
            sanction="Санкция не утверждена.", limits=item["limits"],
            request=f'Прошу {item["question"][0].lower()}{item["question"][1:]}',
        ))
        sanctions.append(dict(
            episode=f'{number}. {item["title"]}', norm="Требуется сверка",
            amount="Не утверждена", conditions="Установить обстоятельства и применимость нормы",
        ))
    return dict(
        organization_name=scenario["organization_name"], audit_date=audit_date,
        website=scenario["site_url"], inn="",
        competent_authorities="Роскомнадзор — в пределах компетенции.",
        internal_review=True, currentness_note="Текущая работа сайта не проверялась.",
        sections=[dict(title="I. Персональные данные", episodes=records)] if records else [],
        sanctions=sanctions, sources=[],
    )


def render_markdown(scenario):
    records = scenario["episodes"]
    intro = [
        ("Объект анализа", f'{scenario["organization_name"]} · {scenario["site_url"]}'),
        ("Возможный адресат", "Территориальный орган Роскомнадзора в пределах компетенции"),
    ]
    premise = ("В рамках гипотетического потребительского конфликта юрист изучает сайт "
               "и документы организации. Причина конфликта может быть не связана с сайтом. "
               "Ниже приведены обстоятельства, которые он мог бы вынести на правовую оценку.")
    markdown = [
        f"# Правовой стресс-тест\n\n## {TITLE}\n\n> {NOTICE}.\n\n**{INTERNAL}**",
        *[f"**{label}.** {value}" for label, value in intro],
        f"## Модель юридически мотивированного заявления\n\n{premise}\n\n{SCOPE}",
    ]
    if records:
        markdown.append("## I. Персональные данные")
    for number, item in enumerate(records, 1):
        title = f'{number}. {item["title"]}'
        rows = [("Фактические обстоятельства", item["observation"])]
        for evidence in item["evidence"]:
            captured = datetime.fromisoformat(evidence["captured_at"]).strftime("%d.%m.%Y")
            quote = f' · «{evidence["quote"]}»' if evidence["quote"] else ""
            rows.append(("Доказательство", f'{evidence["url"]} · {captured}{quote}'))
        question = item["question"]
        rows.extend([
            ("Правовая оценка", item["legal_assessment"] + " " + LEGAL),
            ("Пределы вывода", item["limits"]),
            ("Модель требования заявителя", "Прошу дать правовую оценку обстоятельствам. "
             f"Прошу {question[0].lower()}{question[1:]}"),
        ])
        markdown.append(f'### {title}\n\n' + "\n\n".join(
            f"**{label}.** {value}" for label, value in rows))
    if not records:
        markdown.append("В сохранённых материалах нет наблюдений для моделирования заявления.")
    requests = [
        "Рассмотреть каждый изложенный эпизод в пределах компетенции.",
        "При наличии законных оснований установить обстоятельства и исследовать документы.",
        "При подтверждении нарушений принять предусмотренные законом меры реагирования.",
        "Предоставить мотивированный ответ по результатам рассмотрения.",
    ] if records else []
    if requests:
        heading = "II. Модель итоговых требований заявителя"
        markdown.append(f"## {heading}\n\n" + "\n".join(
            f"{n}. {r}" for n, r in enumerate(requests, 1)))
    closing = ("Санкции зависят от доказанности состава и применимости ответственности. "
               "Штрафы не суммируются автоматически.")
    markdown.append("## Сводка возможных санкций\n\n"
                    "| Эпизод | Норма и КоАП | Санкция | Условия |\n"
                    "|---|---|---|---|\n" + ("\n".join(
                        f'| {i["title"]} | Требуется проверка | Не подтверждена | '
                        "Установить обстоятельства и применимость нормы |" for i in records
                    ) or "| Нет эпизодов для оценки | — | — | — |") + f"\n\n{closing}")
    return "\n\n".join(markdown) + "\n"


def generate(dossier, site, cover, registry_path, output, as_of, sent_record):
    from .auditors.evidence import load_packet
    from .auditors.evidence_limits import MAX_PACKET_BYTES
    from .verifier.registry import load_registry

    dossier = dossier.resolve()
    packet = load_packet(dossier, MAX_PACKET_BYTES)
    url = str(packet.data.target_url)
    domain = host(site)
    if host(url) != domain:
        raise ValueError("Selected domain does not match the saved dossier")
    name = next((
        page.title.split("|", 1)[0].strip()
        for page in packet.data.pages if page.title and page.http_status == 200
        and str(page.requested_url) == url and page.final_url and host(page.final_url) == domain
        and page.reading.provenance == "reproduced"
    ), domain) or domain
    records = episodes(packet, domain)
    registry, registry_hash = load_registry(registry_path)
    sent, previous = confirmed_send(sent_record, domain, as_of)
    scenario = dict(schema_version="1.1", dossier_id="/".join(dossier.parts[-5:-1]) if dossier.parent.parent.name == "sites"
                    else dossier.parent.name,
                    manifest_sha256=packet.manifest_sha256, site_url=url,
                    organization_name=name, organization_name_basis="saved_site_title_or_domain",
                    operator_identity_verified=False, notice=NOTICE, status=INTERNAL,
                    episodes=records)
    html = render(template_data(scenario, packet.data.started_at.strftime("%d.%m.%Y")))
    draft = email(cover, name, url, sent, previous)
    gaps = [dict(episode_id=item["id"], status="unverified",
                 needed=["применимое положение о персональных данных", "часть и статья КоАП",
                         "условия состава и субъект ответственности", "санкция для субъекта",
                         "дата проверки и ссылка на актуальный правовой источник"])
            for item in records]
    blockers = ["operator_identity_unverified", "operator_approval_required",
                "contact_eligibility_unverified"]
    if gaps:
        blockers.append("applicable_law_and_sanctions_unverified")
    if not records:
        blockers.append("no_supported_episodes")
    if sent is None:
        blockers.append("previous_send_unconfirmed")
    elif (as_of - sent).days >= 15 and previous is None:
        blockers.append("original_sent_proposal_unavailable")
    validation = dict(status="HOLD", mockup_ready=False, supported_episodes=len(records),
                      client_release_allowed=False, operator_approval=None, blockers=blockers,
                      legal_registry=dict(schema_version=registry.schema_version,
                                          sha256=registry_hash, gaps=gaps),
                      previous_send_confirmed=sent is not None,
                      previous_send_date=sent.isoformat() if sent else None,
                      as_of=as_of.isoformat(), contact_eligibility="unverified",
                      pdf_renderer="html", attachments=[previous] if previous else [])
    return publish(output, html, scenario, validation, {
        "risk_scenario.md": render_markdown(scenario),
        "followup_email.md": draft,
    })


def publish(output, html, scenario, validation, extra_files):
    output.mkdir(parents=True, exist_ok=True)
    # Publish a complete snapshot, with the HTML proof available if Chromium fails.
    destination = output / f"legal-red-team-{uuid4().hex}"
    with TemporaryDirectory(prefix=".legal-red-team-", dir=output) as temp:
        staging = Path(temp)
        (staging / "risk_scenario.html").write_text(html, encoding="utf-8")
        for name, content in extra_files.items():
            (staging / name).write_text(content, encoding="utf-8")
        pdf = staging / "risk_scenario.pdf"
        try:
            from playwright.sync_api import Error as PDFError
            from .pdf_export import write_html_pdf

            try:
                write_html_pdf(html, pdf, proposal_print_style=False)
            except PDFError as exc:
                raise RuntimeError(str(exc)) from exc
        except (ImportError, OSError, RuntimeError) as exc:
            pdf.unlink(missing_ok=True)
            validation["blockers"].append("html_pdf_render_failed")
            validation["pdf_error"] = str(exc).splitlines()[0]
        else:
            validation["mockup_ready"] = True
            validation["attachments"].insert(0, dict(kind="scenario", path=pdf.name, approved=False))
        for filename, payload in (("risk_scenario.json", scenario), ("validation.json", validation)):
            (staging / filename).write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
        staging.rename(destination)
    return destination


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--dossier", type=Path, help="Saved dossier directory")
    inputs.add_argument("--demo-data", type=Path, help="Local v1.2 demonstration JSON")
    parser.add_argument("--site", required=True, help="Expected website URL")
    parser.add_argument("--cover", type=Path, help="Cover_Letter_v1.1.md")
    parser.add_argument("--registry", type=Path, help="Existing legal registry")
    parser.add_argument("--output", type=Path, required=True, help="Parent for a new bundle")
    parser.add_argument("--as-of", type=date.fromisoformat, default=date.today())
    parser.add_argument("--sent-record", type=Path, help=(
        "Optional confirmed local JSON record: status=Sent, site_url, dateSent, "
        "attachment {path relative to record, sha256} for the original sent PDF"
    ))
    args = parser.parse_args()
    if args.demo_data:
        data = json.loads(args.demo_data.read_text(encoding="utf-8"))
        if host(data["website"]) != host(args.site):
            parser.error("Selected domain does not match the demonstration data")
        if data["internal_review"] is not True:
            parser.error("Demonstration data requires internal_review=true")
        validation = dict(status="HOLD", mockup_ready=False, client_release_allowed=False,
                          blockers=["demo_data", "operator_approval_required"],
                          pdf_renderer="html", attachments=[])
        destination = publish(args.output, render(data), data, validation, {})
    else:
        if not args.cover or not args.registry:
            parser.error("--dossier requires --cover and --registry")
        destination = generate(args.dossier, args.site, args.cover, args.registry,
                               args.output, args.as_of, args.sent_record)
    print(destination, flush=True)
    if not (destination / "risk_scenario.pdf").is_file():
        parser.exit(1, "Не удалось сформировать PDF. HTML и статус проверки сохранены.\n")


if __name__ == "__main__":
    main()
