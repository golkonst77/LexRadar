"""Generate an internal P0.7.2 stress test from a saved dossier or demo JSON."""

import argparse
import fcntl
import hashlib
import json
import os
import re
from datetime import date, datetime, timezone
from http.client import HTTPException
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from urllib.parse import unquote, urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

APPROVED_TEMPLATE = (
    Path(__file__).resolve().parents[2] / "approved-templates" / "Legal_Red_Team_v1.2.html"
)
APPROVED_SHA256 = "3aefba98454d9d2e652b41c4d0d763c30849c609ff6e05a523bab5583c0aab40"
CHECKLIST_TEMPLATE = APPROVED_TEMPLATE.with_name("Checklist_v1.0.html")

NOTICE = "Демонстрационный сценарий. Реального заявителя нет. Обращение не подавалось"
INTERNAL = "Не утверждено · для внутренней проверки"
SCOPE = "Наблюдение относится к дате фиксации. Текущая работа сайта не проверялась."
TITLE = "Моделирование потребительского конфликта"

COMPLAINT_NOTICE = "Демонстрационный сценарий. Реального заявителя нет. Жалоба не подавалась."

REQUESTS_HEADING = "НА ОСНОВАНИИ ИЗЛОЖЕННОГО ТРЕБУЮ:"

REQUESTS = (
    "Провести всестороннюю проверку деятельности организации по каждому изложенному обстоятельству.",
    "Дать правовую оценку каждому обнаруженному недостатку.",
    "При подтверждении нарушений выдать организации предписание об их устранении с установлением "
    "конкретных сроков исполнения.",
    "Рассмотреть вопрос о привлечении организации и виновных должностных лиц к административной "
    "ответственности по всем применимым статьям и частям КоАП РФ.",
    "При выявлении незаконной обработки персональных данных принять меры к ее прекращению, включая "
    "прекращение незаконной передачи третьим лицам.",
    "Проверить соблюдение требований к хранению и защите персональных данных граждан РФ.",
    "Обеспечить контроль за фактическим устранением нарушений и исполнением выданных предписаний.",
    "Предоставить мотивированный письменный ответ по каждому эпизоду жалобы с указанием результатов "
    "проверки и принятых мер.",
    "При необходимости направить материалы проверки в прокуратуру и другие компетентные органы.",
)

REQUESTS_CLOSING = (
    "Дополнительно сообщаю, что в случае подтверждения нарушения моих прав оставляю за собой право "
    "обратиться в суд с требованиями о компенсации морального вреда, возмещении причиненных убытков "
    "и судебных расходов."
)

COMPLAINT_TEMPLATES = {
    "policy-1-operator": (
        "Из текста политики на сайте организации ({name}) я не смогла понять, какая именно организация отвечает за мои данные. "
        "Перед тем как оставить свои сведения, я хочу знать, к кому смогу обратиться по поводу их использования. "
        "Прошу установить, кто отвечает за данные, и проверить, достаточно ли ясно это указано для посетителей."
    ),
    "policy-1-purposes": (
        "В политике на сайте организации ({name}) я не нашла конкретного объяснения, зачем организации нужны данные посетителей. "
        "Я хотела бы заранее понимать, для чего могут использовать сведения, которые я оставлю. "
        "Прошу выяснить, для каких целей их используют на деле и соблюдены ли требования закона к описанию этих целей."
    ),
    "policy-1-data": (
        "Я прочитала сохранённую политику, опубликованную на сайте организации ({name}), и не нашла списка персональных данных, которые могут собирать. "
        "Мне важно понимать, какие сведения понадобятся организации и зачем ей каждый из этих видов данных. "
        "Прошу проверить, какие данные собирают на самом деле, предусмотрен ли такой сбор законом и соответствует ли он заявленным целям."
    ),
    "policy-1-retention": (
        "В политике на сайте организации ({name}) я не нашла сведений о сроках хранения моих данных. "
        "Я хотела бы знать, как долго организация может хранить сведения после того, как они перестанут быть нужны для моего обращения. "
        "Прошу выяснить, какие сроки применяются на практике и соблюдает ли организация требования закона к хранению."
    ),
    "policy-1-deletion": (
        "В политике на сайте организации ({name}) я не нашла объяснения, как прекращается использование данных и когда их уничтожают. "
        "Мне важно знать, куда обратиться, если я захочу попросить об удалении своих сведений. "
        "Прошу проверить, как организация рассматривает такие просьбы и соблюдает ли установленные законом условия и сроки уничтожения данных."
    ),
    "policy-1-not_found_on_checked_pages": (
        "На сохранённых страницах, опубликованных на сайте организации ({name}), я увидела форму для личных данных, но не нашла политики их обработки. "
        "Мне нужно иметь возможность прочитать её до того, как я решу оставить свои сведения. "
        "Прошу установить, где опубликована политика и обеспечен ли к ней доступ по закону."
    ),
    "policy-1-policy_access_link_not_found": (
        "Политика, опубликованная на сайте организации ({name}), есть в сохранённых материалах, но на проверенных основных страницах я не нашла ссылки на неё. "
        "Как посетительница я хотела бы без долгих поисков узнать, как будут использовать мои данные. "
        "Прошу проверить, как посетитель может открыть этот документ и соответствует ли такой доступ требованиям закона."
    ),
    "policy-7-vague_purposes": (
        "В политике на сайте организации ({name}) меня насторожила оговорка об иных целях обработки, которые в этом положении не названы. "
        "Из неё я не смогла понять, для чего ещё могут использовать мои сведения. "
        "Прошу выяснить, какие цели имеются в виду и соблюдает ли организация требования закона к их определению."
    ),
    "policy-7-indefinite_retention": (
        "Из политики на сайте организации ({name}) я не смогла понять, когда закончится хранение моих сведений. "
        "{detail} "
        "Прошу проверить, чем организация на практике определяет момент окончания хранения и соблюдаются ли при этом требования закона."
    ),
    "policy-7-advertising_consent": (
        "В политике на сайте организации ({name}) я нашла упоминание рекламы, но не увидела объяснения, как отдельно дают предварительное согласие на её получение. "
        "Я хотела бы сама решать, получать ли рекламные сообщения на оставленный мной номер или адрес. "
        "Прошу выяснить, используется ли контактная информация для рекламы и как в таком случае организация получает предусмотренное законом согласие."
    ),
    "policy-7-third_party_conflict": (
        "В политике на сайте организации ({name}) я увидела два разных условия: одно исключает передачу данных третьим лицам, другое описывает передачу стороннему получателю. "
        "По этим формулировкам я не смогла понять, кто может получить мои данные и в каких случаях. "
        "Прошу установить, передаются ли данные сторонним получателям, и проверить, есть ли для этого законное основание."
    ),
    "policy-7-health_processing": (
        "В политике на сайте организации ({name}) я увидела сведения о здоровье среди перечисленных данных, но не нашла ясного объяснения, для каких медицинских целей они нужны и на каком основании их обрабатывают. "
        "Я хотела бы знать, зачем организации могут понадобиться такие личные сведения. "
        "Прошу выяснить, собирают ли их на самом деле и выполняет ли организация особые требования закона к обращению с ними."
    ),
    "policy-operator-conflict": (
        "В сохранённых документах, опубликованных на сайте организации ({name}), я увидела разные налоговые номера{detail} при одном регистрационном номере организации. "
        "Из-за этого я не смогла понять, чьи сведения верны и к кому обращаться по поводу моих данных. "
        "Прошу сверить реквизиты и проверить, правильно ли сайт указывает организацию, которая отвечает за обработку данных."
    ),
    "form-health-field": (
        "В сохранённой форме на сайте организации ({name}) я увидела поле, в котором можно указать причину обращения или описать жалобы{detail}. "
        "Я обеспокоена тем, что через такое поле посетительница может сообщить сведения о своём здоровье. "
        "Прошу установить, получает ли организация такие данные через форму и на каком предусмотренном законом основании их использует."
    ),
    "form-information": (
        "{detail} "
        "Прежде чем сообщить свои сведения, я хотела бы получить ясное объяснение о том, как с ними будут обращаться. "
        "Прошу проверить, что организация сообщает посетителям до отправки формы и достаточно ли этого по закону."
    ),
    "form-policy-link-http-error": (
        "По сохранённым результатам проверки формы на сайте организации ({name}) я увидела, что документ о данных по ссылке рядом с формой тогда был недоступен. "
        "Для меня важно иметь возможность прочитать условия до отправки сведений. "
        "Прошу выяснить, могла ли посетительница ознакомиться с документом и были ли соблюдены требования закона к предоставлению этой информации."
    ),
    "form-consent-link-targets-policy": (
        "В сохранённой форме на сайте организации ({name}) я увидела ссылку «Согласие», которая вела к политике обработки данных. "
        "Я хотела бы ясно понимать, где прочитать условия согласия и что именно я могу подтвердить. "
        "Прошу проверить, какой текст был доступен посетителям и как организация оформляла согласие, если оно служило основанием для использования данных."
    ),
    "form-consent-default-checked": (
        "В сохранённой форме на сайте организации ({name}) я заметила, что отметка о согласии уже стояла. "
        "Меня беспокоит, могли ли принять такую отметку за мой выбор без моего действия. "
        "Прошу проверить, могла ли посетительница снять отметку и каким действием она давала согласие, если оно требовалось по закону."
    ),
    "cookie": (
        "{detail} "
        "Я хотела бы заранее знать, какие сведения о моём посещении может получить организация. "
        "Прошу установить, собираются ли сведения, по которым можно узнать посетителя, и проверить, как о сборе предупреждают и получают согласие, когда этого требует закон."
    ),
    "cross-border": (
        "Из сохранённых материалов я не смогла понять, куда могут поступать сведения, собранные на сайте организации ({name}). "
        "{detail} "
        "Мне важно знать, кто получает эти сведения и в какой стране они хранятся при сборе. "
        "Прошу отдельно проверить, где находятся базы при сборе данных граждан России, и было ли подано обязательное уведомление, если организация намеревалась передавать данные за рубеж."
    ),
}

ANALYTICS_LABELS = {
    "yandex_metrika": "Яндекс Метрика",
    "google_analytics": "Google Analytics",
    "google_tag_manager": "Google Tag Manager",
}


def complaint_reasoning(record, name):
    kind = record["fact_type"]
    evidence = record["evidence"]
    detail = ""
    if kind == "policy-7-indefinite_retention":
        detail = (
            "Окончание хранения привязано к достижению целей, среди которых есть и неназванные."
            if record["observation"].startswith("Хранение связано")
            else "По тексту срок не ограничен или не определён, и я не нашла условия окончания хранения."
        )
    elif kind == "policy-operator-conflict":
        numbers = dict.fromkeys(
            number for proof in evidence
            for number in re.findall(r"\bИНН\s*:?\s*(\d{10}|\d{12})\b", proof["quote"] or "", re.I)
        )
        if numbers:
            detail = f" ({', '.join(numbers)})"
    elif kind == "form-health-field":
        labels = dict.fromkeys(
            " ".join(proof["quote"].split()).rstrip(".!?") for proof in evidence if proof["quote"]
        )
        if labels:
            detail = f" («{'», «'.join(labels)}»)"
    elif kind == "form-information":
        if record["observation"].startswith("Текст отрицает"):
            detail = (f"Рядом с полями для личных сведений на сайте организации ({name}) я увидела текст о том, "
                      "что персональные данные не собирают или не обрабатывают.")
        else:
            detail = f"В сохранённой форме на сайте организации ({name}) я не нашла пояснения о том, как используют личные сведения."
    elif kind == "cookie":
        services = dict.fromkeys(
            ANALYTICS_LABELS[proof["quote"]] for proof in evidence
            if proof["pointer"] == "static_analytics_hints" and proof["quote"] in ANALYTICS_LABELS
        )
        has_analytics = any(proof["pointer"] == "static_analytics_hints" for proof in evidence)
        has_cookie = any(proof["pointer"] != "static_analytics_hints" for proof in evidence)
        observations = []
        if has_cookie:
            observations.append("упоминания файлов cookie")
        if has_analytics:
            observations.append(
                f"признаки подключения {', '.join(services)}" if services else "признаки сбора статистики"
            )
        detail = (f"При изучении сохранённых материалов я заметила на сайте организации ({name}) {' и '.join(observations)}."
                  if observations else
                  f"По сохранённым материалам я не смогла понять, ведётся ли учёт посещений на сайте организации ({name}).")
    elif kind == "cross-border":
        if any(proof["pointer"] == "static_analytics_hints" and proof["quote"] == "google_analytics"
               for proof in evidence):
            detail = "В сохранённой разметке есть статический признак Google Analytics. "
        detail += (
            "По этим материалам нельзя установить факт передачи данных за рубеж, получателя "
            "или место нахождения баз данных."
        )
    return COMPLAINT_TEMPLATES[kind].format(name=name, detail=detail)


def provision(card):
    act = "КоАП РФ" if card["law"] == "195-ФЗ" else card["law"]
    point = f'п. {card["point"]} ' if card.get("point") else ""
    return f'{point}ч. {card["part"]} ст. {card["article"]} {act}'


def sanction_text(cards):
    return " ".join(
        f'{provision(card)} — {card["amount"]} {card["conditions"]}.' for card in cards
    ) or "Размер штрафа по подтверждённому источнику не установлен."


def host(url):
    parsed = urlsplit(str(url))
    if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username:
        raise ValueError("Expected HTTP(S) URL without credentials")
    return parsed.hostname.lower().rstrip(".").removeprefix("www.")


def episodes(packet, domain, *, legacy=False, approved_findings=None):
    from .proposal_rules import evaluate_rules

    items = {item.id: item for item in packet.data.evidence}
    pages = {page.evidence_id: page for page in packet.data.pages}
    materials = {**pages, **{doc.evidence_id: doc for doc in packet.data.documents}}
    result = []
    exhaustive = not legacy
    rules = (evaluate_rules(packet, all_observations=exhaustive)
             if approved_findings is None else approved_findings)
    for rule in rules:
        if rule["rule_id"] in {1, 7}:
            for proof in rule["evidence"]:
                check = proof.get("check") or proof.get("policy_check")
                access_observation = check in {"not_found_on_checked_pages", "policy_access_link_not_found"}
                if not proof.get("complete_readable_text") and not (exhaustive and access_observation):
                    continue
                material = materials[proof["evidence_id"]]
                url = proof.get("source") or proof["url"]
                if (host(url) != domain or host(material.requested_url) != domain
                        or material.reading.provenance != "reproduced"):
                    continue
                quotes = proof.get("quotes") or [{"quote": None}]
                if access_observation:
                    quotes = [{"quote": proof["quote"], "pointer": proof["manifest_pointer"]}]
                fact_type = f'policy-{rule["rule_id"]}-{check}'
                result.append(dict(
                    id=(f"{fact_type}-{len(result)}" if exhaustive else f'{fact_type}-{material.evidence_id}'),
                    fact_type=fact_type,
                    title=proof.get("label") or "Полнота сведений в опубликованной политике",
                    observation=proof.get("explanation") or proof["checked"],
                    scope=[{field: proof[field] for field in (
                        "evidence_id", "examined_sources", "policy_sources", "document_scope",
                        "full_text_sha256", "examined_chars", "complete_readable_text",
                    ) if field in proof}],
                    evidence=[dict(url=url,
                                   captured_at=items[material.evidence_id].captured_at.isoformat(),
                                   quote=quote["quote"], evidence_id=material.evidence_id,
                                   pointer=quote["pointer"] if "pointer" in quote else (
                                       f'text/{quote["start"]}:{quote["end"]}' if quote["quote"] else "text"),
                                   artifacts=proof["artifacts"]) for quote in quotes],
                    legal_assessment=("Для оценки условий политики нужно сопоставить "
                                      "её формулировки с фактической обработкой данных."),
                    legal_status="unverified", applicable_norm=None, koap=None, sanction=None,
                    limits=(proof["scope"] if access_observation else
                            "Сохранённый текст описывает условия политики на дату фиксации."),
                    authority="Роскомнадзор, при подтверждении компетенции",
                    question="Сопоставить указанные положения политики с документами и практикой оператора.",
                ))
            continue
        if rule["rule_id"] not in ({2, 3, 5, 6} if exhaustive else {2, 3}):
            continue
        for proof in rule["evidence"]:
            page = pages[proof["evidence_id"]]
            if (page.reading.provenance != "reproduced" or page.http_status != 200
                    or not any(a.kind == "html" for a in items[page.evidence_id].artifacts)):
                continue
            citations = [proof]
            if rule["rule_id"] == 2 and "response" in proof:
                fact_type = "form-policy-link-http-error"
                citations.append(proof["response"])
                title = "Недоступная ссылка на документ рядом с формой"
                limits = "Единичный HTTP-ответ не доказывает отсутствия документа или согласия."
                question = ("Установить, был ли документ доступен пользователю до отправки формы "
                            "и какие сведения о работе с данными ему предоставлялись.")
            elif rule["rule_id"] == 2 and proof.get("form_check") == "consent_link_targets_policy":
                fact_type = "form-consent-link-targets-policy"
                citations.append(proof["document"])
                title = "Ссылка на согласие ведёт к политике обработки данных"
                limits = "Назначение связанного документа установлено по сохранённому тексту."
                question = ("Установить, какой документ видел пользователь и как оператор "
                            "информировал его об условиях обработки.")
            elif rule["rule_id"] == 3 and proof.get("field", {}).get("checked") is True:
                fact_type = "form-consent-default-checked"
                if "document" in proof:
                    citations.append(proof["document"])
                title = "Исходная отметка в поле согласия"
                limits = ("Разметка не устанавливает, мог ли пользователь снять отметку, "
                          "отправлялись ли данные и на каком основании их обрабатывали.")
                question = ("Установить, как работало поле в браузере и как оператор получал "
                            "и фиксировал волеизъявление пользователя.")
            elif rule["rule_id"] == 5:
                fact_type = "policy-operator-conflict"
                citations.append(proof["compared_with"])
                title = "Расхождение сведений об операторе"
                limits = "Сведения реестра и фактический оператор не проверялись."
                question = "Сверить реквизиты и определить, кто фактически обрабатывал данные."
            elif rule["rule_id"] == 6:
                fact_type = "form-health-field"
                title = "Поле для сведений о здоровье"
                limits = "Содержание отправленных форм и основание обработки не установлены."
                question = "Установить, собирались ли сведения о здоровье и на каком основании."
            else:
                continue
            if any(host(c["url"]) != domain
                   or host(materials[c["evidence_id"]].requested_url) != domain for c in citations):
                continue
            result.append(dict(
                id=(f"{fact_type}-{len(result)}" if exhaustive else f"form-rule-{rule['rule_id']}"),
                fact_type=fact_type, title=title,
                observation=(proof["checked"] if rule["rule_id"] != 3 else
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
    if exhaustive and approved_findings is None:
        from .proposal_rules import inspect_form_signals

        cookie, analytics = [], []
        for page in pages.values():
            if (not items[page.evidence_id].available or page.reading.provenance != "reproduced"
                    or host(page.requested_url) != domain or not page.final_url
                    or host(page.final_url) != domain):
                continue
            for proofs, values, field in (
                (cookie, ["Зафиксирован текст о cookie"] if page.cookie_text_observed else [],
                 "cookie_text_observed"),
                (analytics, page.static_analytics_hints, "static_analytics_hints"),
            ):
                for value in values:
                    proofs.append(dict(evidence_id=page.evidence_id, url=str(page.final_url),
                                       captured_at=items[page.evidence_id].captured_at.isoformat(),
                                       quote=value, pointer=field,
                                       artifacts=[a.model_dump(mode="json") for a in items[page.evidence_id].artifacts]))
        for proof in inspect_form_signals(packet):
            evidence_id = proof.get("evidence_id")
            if evidence_id not in pages or pages[evidence_id].reading.provenance != "reproduced" or (
                    host(proof["url"]) != domain or host(pages[evidence_id].requested_url) != domain):
                continue
            if proof.get("consent_kind") == "cookie" and proof["status"] != "НЕ ОБНАРУЖЕНО":
                cookie.append(dict(evidence_id=evidence_id, url=proof["url"],
                                   captured_at=items[evidence_id].captured_at.isoformat(),
                                   quote=proof["quote"], pointer=proof["manifest_pointer"],
                                   artifacts=proof["artifacts"]))
            elif (proof["signal"] in {"form_information", "form_information_contradiction"}
                  and proof["status"] == "НА РУЧНУЮ ПРОВЕРКУ" and proof["quote"]):
                fact_type = "form-information"
                result.append(dict(
                    id=f"{fact_type}-{len(result)}", fact_type=fact_type,
                    title="Информирование при заполнении формы", observation=proof["reason"],
                    limits="Вывод ограничен сохранённой формой.",
                    question="Установить, какую информацию получал пользователь до передачи данных.",
                    evidence=[dict(evidence_id=evidence_id, url=proof["url"],
                                   captured_at=items[evidence_id].captured_at.isoformat(),
                                   quote=proof["quote"], pointer=proof["manifest_pointer"],
                                   artifacts=proof["artifacts"])],
                ))
        google = any(proof["quote"] == "google_analytics" for proof in analytics)
        cookie_facts = []
        if cookie:
            cookie_facts.append("В сохранённых материалах зафиксированы признаки использования cookie.")
        services = list(dict.fromkeys(ANALYTICS_LABELS[proof["quote"]] for proof in analytics
                                     if proof["quote"] in ANALYTICS_LABELS))
        if services:
            cookie_facts.append(f'В сохранённой разметке найдены статические признаки: {", ".join(services)}.')
        elif analytics:
            cookie_facts.append("В сохранённой разметке есть статические признаки аналитики.")
        for key, title, proofs, fact, question in (
            ("cookie", "Cookie, аналитика и обработка персональных данных", cookie + analytics,
             " ".join(cookie_facts) or "В сохранённых материалах не зафиксированы признаки cookie или аналитики.",
             "Проверить назначение cookie и аналитики, информирование посетителей, основание обработки "
             "персональных данных и порядок получения согласия, когда оно необходимо."),
            ("cross-border", "Хранение данных и возможная передача за рубеж", analytics,
             "В сохранённой разметке обнаружен статический признак Google Analytics." if google else
             "В сохранённой разметке есть признаки аналитики. Иностранный получатель данных не установлен."
             if analytics else "Использование иностранных сервисов по сохранённым материалам не установлено.",
             "Установить получателей и проверить предварительное уведомление Роскомнадзора, если оператор "
             "намеревался передавать данные за рубеж. Отдельно проверить базы данных при сборе данных граждан РФ."),
        ):
            result.append(dict(
                id=key, fact_type=key, title=title, evidence=proofs, observation=fact,
                limits="Досье не подтверждает фактическую обработку или передачу данных в браузере.",
                question=question,
            ))
    if exhaustive:
        policy_facts = {
            "operator": ("Недостаточная идентификация оператора", "сведения, позволяющие однозначно определить оператора"),
            "data": ("Не раскрыт перечень обрабатываемых данных", "перечень обрабатываемых персональных данных"),
            "retention": ("Не раскрыты сроки хранения данных", "сроки хранения персональных данных"),
            "deletion": ("Не раскрыт порядок прекращения обработки и уничтожения данных",
                         "порядок прекращения обработки и уничтожения персональных данных"),
            "purposes": ("Не раскрыты цели обработки данных", "конкретные цели обработки персональных данных"),
        }
        for record in result:
            fact = policy_facts.get(record["fact_type"].removeprefix("policy-1-"))
            if fact:
                record["title"], details = fact
                record["document_observation"] = f"В полном сохранённом тексте политики не удалось найти {details}."
        merged = {}
        for record in result:
            key = tuple(record[field] for field in ("fact_type", "observation", "limits", "question"))
            if key not in merged:
                merged[key] = record
            else:
                proofs = merged[key]["evidence"]
                proofs.extend(proof for proof in record["evidence"] if proof not in proofs)
                if "scope" in record:
                    merged[key]["scope"].extend(scope for scope in record["scope"]
                                                if scope not in merged[key]["scope"])
        return list(merged.values())
    return result


def confirmed_send(record, domain, as_of):
    """Read an explicit local copy of a confirmed send record and bind its original PDF."""
    if record is None:
        return None, None
    data = json.loads(record.read_text(encoding="utf-8"))
    if data["status"] != "Sent" or host(data["site_url"]) != domain:
        raise ValueError("Send record must confirm Sent for the dossier domain")
    value = data["dateSent"]
    if len(value) == 10:
        sent = date.fromisoformat(value)
    else:
        timestamp = datetime.fromisoformat(value)
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
        sent = timestamp.astimezone(ZoneInfo("Europe/Moscow")).date()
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


APPROVED_COVER = APPROVED_TEMPLATE.with_name("Cover_Letter_v1.1.md")
COVER_SHA256 = "41b000acb3342df82cb193cd46ec254f36b25e6c9d5104c3c21dabfc2a613b07"


def cover_text(raw, name, url, filenames, *, phone="", address=""):
    """Fill the approved letter; keep the list in attachment order."""
    if hashlib.sha256(raw).hexdigest() != COVER_SHA256 or len(filenames) not in (1, 2):
        raise ValueError("Approved letter or attachment count mismatch")
    text = raw.decode("utf-8")
    subject = text.split("## Тема письма\n", 1)[1].split("## Текст письма", 1)[0].strip()
    body = text.split("## Текст письма\n", 1)[1].split("\n---", 1)[0].strip()
    if len(filenames) == 2:
        body = body.replace("\nС уважением,", "\nДля удобства повторно прилагаю ранее "
                            "направленное коммерческое предложение.\n\nС уважением,", 1)
        body = body.replace("Приложение: ", "Приложения: ", 1)
    body = re.sub(r"^\{\{contact_(phone|email)\}\}[^\S\n]*\n",
                  lambda m: m[0] if (phone if m[1] == "phone" else address) else "",
                  body, flags=re.M)
    values = {"organization_name": f"«{name}»", "site_url": url,
              "risk_scenario_pdf_filename": ", ".join(filenames),
              "contact_phone": phone, "contact_email": address}
    def substitute(text):
        return re.sub(r"\{\{([a-z_]+)\}\}", lambda match: values[match[1]], text)

    return substitute(subject), substitute(body)


def cover_letter(raw, name, url, filenames, *, phone="", address=""):
    from html import escape

    subject, body = cover_text(raw, name, url, filenames, phone=phone, address=address)
    paragraphs = []
    for paragraph in body.split("\n\n"):
        if paragraph.startswith("# "):
            paragraphs.append('<p><strong style="font-size:20px">' + escape(paragraph[2:]) + '</strong></p>')
        else:
            paragraphs.append("<p>" + "<br>".join(escape(line.rstrip()) for line in paragraph.splitlines()) + "</p>")
    return subject, "".join(paragraphs)


def episode_digest(item):
    return hashlib.sha256(json.dumps(item["evidence"], sort_keys=True,
                                    ensure_ascii=False).encode()).hexdigest()


def evidence_days(item):
    return {datetime.fromisoformat(proof["captured_at"]).astimezone(
        ZoneInfo("Europe/Moscow")).date() for proof in item["evidence"]}


def evidence_gaps(item):
    proofs = item["evidence"]
    gaps = []
    if not proofs or any(not proof["pointer"] or not proof["artifacts"] for proof in proofs):
        gaps.append("insufficient_saved_evidence")
    if len(evidence_days(item)) > 1:
        gaps.append("multiple_evidence_dates")
    if item["fact_type"] in {"cookie", "cross-border"}:
        gaps.append("actual_processing_not_observed")
    return gaps


def email(template, name, url, sent, previous):
    filenames = ["risk_scenario.pdf"]
    if previous:
        filenames.append(previous.get("filename") or Path(unquote(urlsplit(previous["path"]).path)).name)
    subject, body = cover_text(template.read_bytes(), name, url, filenames)
    review = "Моделируемая жалоба подготовлена по данным исходного обследования."
    if sent is None:
        review += " Ранее направленное КП не подтверждено."
    return (f"# Черновик письма\n\n> {INTERNAL}. {review}\n\n"
            f"**Тема:** {subject}\n\n{body}\n")


def render(data, *, complaint=False):
    raw = APPROVED_TEMPLATE.read_bytes()
    if hashlib.sha256(raw).hexdigest() != APPROVED_SHA256:
        raise ValueError("Approved stress-test template integrity mismatch")

    from jinja2 import Environment, StrictUndefined

    environment = Environment(autoescape=True, undefined=StrictUndefined, keep_trailing_newline=True)
    template = raw.decode("utf-8")
    if complaint:
        template = APPROVED_TEMPLATE.with_name("Legal_Complaint_Visual_v3.html").read_text(
            encoding="utf-8")
        lower = upper = 0
        has_fine_range = False
        for row in data["sanctions"]:
            for entry in row["entries"]:
                bounds = re.fullmatch(r"([0-9]+(?: [0-9]{3})*)–([0-9]+(?: [0-9]{3})*) руб\.",
                                      entry["amount"])
                if not bounds:
                    continue
                low, high = (int(bound.replace(" ", "")) for bound in bounds.groups())
                if low <= high:
                    lower += low
                    upper += high
                    has_fine_range = True
        fine_total = (f"{lower:,} – {upper:,} руб.".replace(",", "\u00a0")
                      if has_fine_range and data.get("show_fine_total", True) else "")
        data = dict(data, requests_heading=REQUESTS_HEADING, requests=REQUESTS,
                    requests_closing=REQUESTS_CLOSING, notice=COMPLAINT_NOTICE, title=TITLE,
                    fine_total=fine_total)
    return environment.from_string(template).render(data)


def template_data(scenario, audit_date):
    records = []
    sanctions = []
    sources = {}
    for number, item in enumerate(scenario["episodes"], 1):
        card = item.get("applicable_norm")
        norm = "Точная норма подлежит юридической сверке."
        if card:
            citation = f'ст. {card["article"]} ч. {card["part"]} {card["law"]} [{card["id"]}]'
            norm = f'{citation}. «{card["text"]}»'
            sources[(card["id"], card["source_url"])] = dict(
                title=citation, url=card["source_url"], date=audit_date)
        generated = "norms" in item
        sanction = sanction_text(item["koap"]) if generated else "Санкция не утверждена."
        if generated:
            cards = [*item["norms"], *item["koap"], *item["guidance"]]
            norm = (" ".join(f'{provision(source)}. «{source["text"]}» (ред. {source["revision"]})'
                             for source in cards) or "Точная норма по сохранённому обстоятельству не подтверждена.")
            for source in cards:
                sources[(source["id"], source["source_url"])] = dict(
                    title=provision(source), url=source["source_url"], date=scenario["simulation_date"])
        records.append(dict(
            number=number, title=item["title"], fact=item["observation"],
            evidence=[dict(url=proof["url"],
                           date=datetime.fromisoformat(proof["captured_at"]).strftime("%d.%m.%Y"),
                           description=(f'[{proof["evidence_id"]}] ' if card or generated else "")
                           + (proof["quote"] or proof["pointer"]))
                      for proof in item["evidence"]],
            reasoning=item.get("legal_assessment", ""), norm=norm,
            sanction=sanction, limits=item["limits"],
            request=f'Прошу {item["question"][0].lower()}{item["question"][1:]}',
        ))
        sanctions.append(dict(
            episode=f'{number}. {item["title"]}',
            norm=(" / ".join(provision(source) for source in item["koap"])
                  or "Часть КоАП не подтверждена") if generated else citation if card else "Требуется сверка",
            amount=sanction if generated else "Не утверждена", conditions="Установить обстоятельства и применимость нормы",
        ))
    return dict(
        organization_name=scenario["organization_name"], audit_date=audit_date,
        website=scenario["site_url"], inn="",
        competent_authorities="Роскомнадзор — в пределах компетенции.",
        internal_review=True, currentness_note="Текущая работа сайта не проверялась.",
        sections=[dict(title="I. Персональные данные", episodes=records)] if records else [],
        sanctions=sanctions, sources=list(sources.values()),
    )



def complaint_sanction_cards(item):
    if item["fact_type"] == "cross-border":
        # This episode contains static analytics hints, which do not locate the databases.
        return [card for card in item["koap"]
                if not (card["article"] == "13.11" and card["part"] in {"8", "9"})]
    return item["koap"]


def complaint_data(scenario, *, include_unpriced=False):
    def public_text(value):
        value = re.sub(r"https?://[^\s<>»]+|\bwww\.[^\s<>»]+", "страница сайта", value, flags=re.I)
        return re.sub(r"\b(?:page|doc(?:ument)?|form|row|evidence)-[\w-]+\b|"
                      r"\b[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}\b|\b[\da-f]{32,64}\b",
                      "", value, flags=re.I).strip()

    records, sanctions = [], []
    for item in scenario["episodes"]:
        if not include_unpriced and item.get("review_reasons") != ["legal_qualification_unconfirmed"]:
            continue
        cards = complaint_sanction_cards(item)
        if not cards and not include_unpriced:
            continue
        number = len(records) + 1
        entries = []
        for card in cards:
            norm, amount = provision(card), card["amount"]
            upper = re.fullmatch(r"[\d ]+–([\d ]+) руб\.", amount)
            size = int(upper[1].replace(" ", "")) if upper else 0
            level = "crit" if size >= 1_000_000 else "high" if size >= 150_000 else (
                "med" if size > 60_000 else "base" if size else "neutral")
            entries.append(dict(norm=norm, amount=amount, size=size, level=level,
                                condition=card["conditions"].rstrip(".") + "."))
        largest = max(entries, key=lambda entry: entry["size"], default={"level": "neutral"})
        records.append(dict(
            number=number, title=public_text(item["title"]),
            reasoning=public_text(item["legal_assessment"]),
            norms=[provision(card) for card in item["norms"]]
                  or ["Применимое правовое основание требует подтверждения."],
            sanctions=entries, level=largest["level"],
        ))
        if entries:
            sanctions.append(dict(number=number, episode=records[-1]["title"], entries=entries))
    sanction_norms = [entry["norm"] for row in sanctions for entry in row["entries"]]
    return dict(organization_name=scenario["organization_name"], website=scenario["site_url"],
                episodes=records, sanctions=sanctions,
                sanction_count=len(sanction_norms),
                show_fine_total=not include_unpriced or len(sanction_norms) == len(set(sanction_norms)))


def render_markdown(scenario):
    records = scenario["episodes"]
    intro = [
        ("Дата исходного обследования", scenario["audit_date"]),
        ("Дата моделирования", scenario["simulation_date"]),
        ("Объект анализа", f'{scenario["organization_name"]} · {scenario["site_url"]}'),
        ("Возможный адресат", "Территориальный орган Роскомнадзора в пределах компетенции"),
    ]
    premise = ("В рамках гипотетического потребительского конфликта юрист изучает сайт "
               "и документы организации. Причина конфликта может быть не связана с сайтом. "
               "Ниже приведены обстоятельства, которые он мог бы вынести на правовую оценку.")
    markdown = [
        f"# Правовой стресс-тест\n\n## {TITLE}\n\n> {COMPLAINT_NOTICE}\n\n**{INTERNAL}**",
        *[f"**{label}.** {value}" for label, value in intro],
        f"## Моделируемая жалоба\n\n{premise}\n\n{SCOPE}",
    ]
    if records:
        markdown.append("## I. Персональные данные")
    for number, item in enumerate(records, 1):
        title = f'{number}. {item["title"]}'
        rows = [("Фактические обстоятельства", item["observation"])]
        for evidence in item["evidence"]:
            captured = datetime.fromisoformat(evidence["captured_at"]).strftime("%d.%m.%Y")
            quote = f' · «{evidence["quote"]}»' if evidence["quote"] else ""
            rows.append(("Доказательство", f'[{evidence["evidence_id"]}] {evidence["url"]} · {captured}{quote}'))
        question = item["question"]
        sanctions = complaint_sanction_cards(item)
        cards = [*item["norms"], *sanctions, *item["guidance"]]
        rows.extend([
            ("Правовая оценка", item["legal_assessment"]),
            ("Правовые основания", " ".join(f'{provision(card)}. «{card["text"]}» · {card["source_url"]}'
                                            for card in cards) or "Точная норма не подтверждена."),
            ("Возможная санкция", sanction_text(sanctions)),
            ("Пределы вывода", item["limits"]),
            ("Модель требования заявителя", "Прошу дать правовую оценку обстоятельствам. "
             f"Прошу {question[0].lower()}{question[1:]}"),
        ])
        markdown.append(f'### {title}\n\n' + "\n\n".join(
            f"**{label}.** {value}" for label, value in rows))
    markdown.append(f"## {REQUESTS_HEADING}\n\n" + "\n".join(
        f"{n}. {request}" for n, request in enumerate(REQUESTS, 1)))
    markdown.append(REQUESTS_CLOSING)
    closing = ("Санкции зависят от доказанности состава и применимости ответственности. "
               "Штрафы не суммируются автоматически.")
    markdown.append(closing)
    return "\n\n".join(markdown) + "\n"


def generate(dossier, site, cover, registry_path, output, as_of, sent_record, *,
             confirmed=None, sources=None, snapshot=None, rag_cache=None):
    from .auditors.evidence import load_packet
    from . import legal_rag
    from .auditors.evidence_limits import MAX_PACKET_BYTES
    from .verifier.registry import load_registry

    started = monotonic()
    dossier = dossier.resolve()
    packet = load_packet(dossier, MAX_PACKET_BYTES, allow_site_freshness=sources is not None)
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
    excluded = {}
    records = episodes(packet, domain)
    audit_day = packet.data.started_at.astimezone(ZoneInfo("Europe/Moscow")).date()
    by_day = {}
    for item in records:
        days = evidence_days(item)
        item["audit_date"] = (min(days) if len(days) == 1 else audit_day).isoformat()
        item["evidence_sha256"] = episode_digest(item)
        item["review_reasons"] = evidence_gaps(item)
        if not item["review_reasons"] and min(days) <= as_of:
            by_day.setdefault(min(days), []).append(item)
        elif any(day > as_of for day in days):
            item["review_reasons"].append("evidence_date_in_future")
    registry, registry_hash = load_registry(registry_path)
    if hashlib.sha256(cover.read_bytes()).hexdigest() != COVER_SHA256:
        raise ValueError("Approved cover template changed")
    sent, previous = confirmed if confirmed is not None else confirmed_send(sent_record, domain, as_of)
    if sources is not None and packet.manifest_sha256 != sources["dossier"]["sha256"]:
        raise ValueError("Dossier changed during generation")
    if sources is not None:
        name = sources["account_name"] or name
    protocol = dict(collection=legal_rag.COLLECTION, mode="LEGAL", as_of=as_of.isoformat(),
                    health_ok=False, searches=[], excluded=excluded, selected=[], warnings=[],
                    observations={item["id"]: dict(fact_type=item["fact_type"],
                        observation=item["observation"], limits=item["limits"],
                        evidence=item["evidence"], sha256=item["evidence_sha256"]) for item in records})
    timings = dict(rag=None, validation=None, pdf=None)
    generation = dict(generator="DETERMINISTIC", reason=None)
    candidates = []
    stage_started = monotonic()
    lock_path = f"/tmp/lexradar-complaint-{os.getuid()}-{packet.manifest_sha256}.lock"
    try:
        with open(lock_path, "a", opener=lambda path, flags: os.open(
                path, flags | os.O_NOFOLLOW, 0o600)) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            cache = {} if rag_cache is None else rag_cache
            for day, day_records in sorted(by_day.items()):
                candidates.extend(legal_rag.retrieve(day_records, day, protocol, cache))
    except (OSError, HTTPException, ValueError, TypeError, KeyError, IndexError, RecursionError) as exc:
        generation["reason"] = "rag_failed"
        protocol["error"] = str(exc) if isinstance(exc, legal_rag.RagError) else type(exc).__name__
        protocol["error_stage"] = "rag"
        if isinstance(exc, legal_rag.RagError) and exc.details:
            protocol["error_details"] = exc.details
        if isinstance(exc, OSError):
            protocol["os_errno"] = exc.errno
    if protocol["searches"] or generation["reason"]:
        timings["rag"] = round(monotonic() - stage_started, 3)

    stage_started = monotonic()
    candidates_by_id = {candidate["episode_id"]: candidate for candidate in candidates}
    for item in records:
        candidate = candidates_by_id.get(item["id"], {})
        item.update(legal_assessment=complaint_reasoning(item, name),
                    norms=candidate.get("norms", []), koap=candidate.get("koap", []),
                    guidance=candidate.get("guidance", []))
        if not item["review_reasons"]:
            if not item["norms"] or item["id"] in protocol.get("norm_gaps", {}):
                item["review_reasons"].append("norm_source_unconfirmed")
            if not item["koap"] or item["id"] in protocol.get("sanction_gaps", {}):
                item["review_reasons"].append("sanction_source_unconfirmed")
        item["review_reasons"].append("legal_qualification_unconfirmed")
        protocol["selected"].append(dict(
            episode_id=item["id"], reasoning=item["legal_assessment"],
            evidence_ids=sorted({proof["evidence_id"] for proof in item["evidence"]}),
            norm_ids=[card["id"] for card in item["norms"]],
        ))
    if records:
        timings["validation"] = round(monotonic() - stage_started, 3)
    if not by_day and not generation["reason"]:
        generation["reason"] = "no_supported_audit_episodes"
    protocol["generation"] = generation
    protocol["legal_review"] = [
        dict(episode_id=item["id"], observation_code=item["fact_type"],
             evidence_sha256=item["evidence_sha256"], evidence_date=item["audit_date"]
             if len(evidence_days(item)) == 1 else None,
             scope=item.get("scope", []), reasons=item["review_reasons"],
             question=item["question"],
             norm_coordinates=legal_rag.REFERENCES[item["fact_type"]][0],
             koap_parts=legal_rag.REFERENCES[item["fact_type"]][1])
        for item in records
    ]
    scenario = dict(schema_version="1.1", content_version="2.1", dossier_id="/".join(dossier.parts[-5:-1]) if dossier.parent.parent.name == "sites"
                    else dossier.parent.name,
                    manifest_sha256=packet.manifest_sha256, site_url=url,
                    organization_name=name, organization_name_basis=("saved_sent_account_name" if sources and sources["account_name"]
                                                                     else "saved_site_title_or_domain"),
                    operator_identity_verified=False, notice=COMPLAINT_NOTICE, status=INTERNAL,
                    episodes=records, simulation_date=as_of.isoformat())
    audit_date = audit_day.strftime("%d.%m.%Y")
    scenario["audit_date"] = audit_date
    preview = complaint_data(scenario)
    html = render(preview, complaint=True)
    gaps = [dict(episode_id=item["id"], status="sanction_unconfirmed") for item in records
            if item["id"] in protocol.get("sanction_gaps", {})]
    warnings = protocol["warnings"]
    for gap_type in ("norm_gaps", "sanction_gaps"):
        warnings.extend(dict(code=gap_type, episode_id=episode_id, details=details)
                        for episode_id, details in protocol.get(gap_type, {}).items())
    blockers = ["contact_eligibility_unverified"]
    if generation["reason"]:
        blockers.append(generation["reason"])
    if sent is None:
        blockers.append("previous_send_unconfirmed")
    elif (as_of - sent).days < 5:
        blockers.append("before_five_calendar_days")
    elif (as_of - sent).days >= 15 and previous is None:
        blockers.append("original_sent_proposal_unavailable")
    ready = bool(preview["episodes"]) and not generation["reason"]
    validation = dict(status="HOLD", content_status="READY" if ready else "HOLD",
                      pdf_status="PENDING" if ready else "NOT_TESTED", send_status="HOLD",
                      mockup_ready=False, supported_episodes=sum(map(len, by_day.values())),
                      generation=generation, warnings=warnings, rag_connected=protocol["health_ok"],
                      timings_seconds=timings,
                      program_validation="PASS" if ready else "HOLD" if records else "NOT_TESTED",
                      dsn_send_allowed=False if domain == "sun-clinic.ru" else None,
                      client_release_allowed=False, operator_approval=None, blockers=blockers,
                      legal_registry=dict(schema_version=registry.schema_version,
                                          sha256=registry_hash, gaps=gaps),
                      previous_send_confirmed=sent is not None,
                      previous_send_date=sent.isoformat() if sent else None,
                      as_of=as_of.isoformat(), contact_eligibility="unverified",
                      pdf_renderer="html", attachments=[previous] if previous else [])
    extra = {
        "legal-rag-protocol.json": json.dumps(protocol, ensure_ascii=False, indent=2) + "\n",
    }
    if records:
        extra["risk_scenario.md"] = render_markdown(scenario)
        extra["followup_email.md"] = email(cover, name, url, sent, previous)
    if sources is not None:
        extra["sources.json"] = json.dumps(sources, ensure_ascii=False, indent=2) + "\n"
        if records:
            from jinja2 import Environment, StrictUndefined

            checklist = CHECKLIST_TEMPLATE.read_bytes()
            if hashlib.sha256(checklist).hexdigest() != sources["templates"][CHECKLIST_TEMPLATE.name]:
                raise ValueError("Checklist template changed during generation")
            template = Environment(autoescape=True, undefined=StrictUndefined).from_string(checklist.decode())
            extra["checklist-internal.html"] = template.render(
                organization=name, site=url, audit_date=audit_date,
                demo=True, findings=[dict(
                    title=item["title"], observation=item["observation"], priority="На проверку",
                    source=" · ".join(dict.fromkeys(proof["url"] + " · " +
                                     datetime.fromisoformat(proof["captured_at"]).strftime("%d.%m.%Y")
                                     for proof in item["evidence"])),
                    actions=item["question"],
                    acceptance_criterion="Результат проверки зафиксирован и согласован с юристом.",
                    owner="Юрист и веб-мастер (роли для согласования)",
                ) for item in records if item["evidence"]],
            )
    return publish(output, html, scenario, validation, extra, snapshot=snapshot,
                   render_pdf=ready, started=started)


def publish(output, html, scenario, validation, extra_files, *, snapshot=None, render_pdf=True, started=None):
    output.mkdir(parents=True, exist_ok=True)
    # Publish a complete snapshot, with the HTML proof available if Chromium fails.
    with TemporaryDirectory(prefix=".legal-red-team-", dir=output) as temp:
        staging = Path(temp)
        (staging / "risk_scenario.html").write_text(html, encoding="utf-8")
        pdf = staging / "risk_scenario.pdf"
        if render_pdf:
            pdf_started = monotonic()
            try:
                from playwright.sync_api import Error as PDFError
                from .pdf_export import write_html_pdf

                try:
                    from pypdf import PdfReader
                    from pypdf.errors import PdfReadError

                    write_html_pdf(html, pdf, proposal_print_style=False, stress_test=True)
                    with pdf.open("rb") as content:
                        pages = PdfReader(content, strict=True).pages
                        page_has_text = [bool(page.extract_text().strip()) for page in pages]
                        if not any(page_has_text):
                            raise PdfReadError("Generated PDF has no readable text")
                        if not all(page_has_text):
                            validation.setdefault("warnings", []).append(dict(code="pdf_empty_page"))
                except (PDFError, PdfReadError) as exc:
                    raise RuntimeError(str(exc)) from exc
            except (ImportError, OSError, RuntimeError) as exc:
                pdf.unlink(missing_ok=True)
                validation["pdf_status"] = "HOLD"
                validation["blockers"].append("html_pdf_render_failed")
                validation["pdf_error"] = str(exc).splitlines()[0]
            else:
                validation["mockup_ready"] = True
                validation["pdf_status"] = "READY"
                validation["pdf_renderer"] = "chromium"
                validation["attachments"].insert(0, dict(kind="scenario", path=pdf.name, approved=False,
                                                         sha256=hashlib.sha256(pdf.read_bytes()).hexdigest()))
            if started is not None:
                validation["timings_seconds"]["pdf"] = round(monotonic() - pdf_started, 3)
        for name, content in extra_files.items():
            if name != "followup_email.md" or pdf.exists():
                (staging / name).write_text(content, encoding="utf-8")
        validation["html_sha256"] = hashlib.sha256(html.encode()).hexdigest()
        if "checklist-internal.html" in extra_files:
            validation["checklist_html_sha256"] = hashlib.sha256(extra_files["checklist-internal.html"].encode()).hexdigest()
        destination = output / (f"legal-red-team-{snapshot}-{'pdf' if pdf.exists() else 'html'}"
                                if snapshot else f"legal-red-team-{uuid4().hex}")
        if started is not None:
            validation["timings_seconds"]["total"] = round(monotonic() - started, 3)
        for filename, payload in (("risk_scenario.json", scenario), ("validation.json", validation)):
            (staging / filename).write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
        if snapshot and destination.exists():
            if pdf.exists():
                return destination
            destination = output / f"legal-red-team-{snapshot}-html-{uuid4().hex}"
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
    parser.add_argument("--as-of", type=date.fromisoformat,
                        default=datetime.now(ZoneInfo("Europe/Moscow")).date())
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
