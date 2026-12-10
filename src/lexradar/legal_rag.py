"""Bounded legal retrieval for internal second-touch materials."""

import http.client
import json
import re
import ssl
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlsplit
from unicodedata import normalize
from zoneinfo import ZoneInfo

HOST = "192.168.233.159"
PORT = 8765
COLLECTION = "lexradar_legal_v2"
MAX_RESPONSE = 1_048_576

# 152-ФЗ coordinates and subject checks for confirmed RAG cards.
PRINCIPLES = {
    ("5", "2"): r"заранее определ[её]нн",
    ("5", "5"): r"соответств\w* заявленн\w* цел",
    ("5", "7"): r"хранен\w* персональн\w* данн",
    ("6", "1"): r"обработк\w* персональн\w* данн",
    ("9", "1"): r"согласи\w*",
    ("10", "1"): r"состояни\w* здоров",
    ("12", "3"): r"уведом\w*|намерени\w*",
    ("15", "1"): r"прямых контактов",
    ("18", "5"): r"баз\w* данн",
    ("18.1", "1", "2"): r"локальн\w* акт|для каждой цели обработки",
    ("18.1", "2"): r"неограниченн\w* доступ",
    ("21", "4"): r"уничтож\w*",
}
ACCESS = (("18.1", "2"),)
POLICY = (("18.1", "1", "2"),)
CONSENT = (("6", "1"), ("9", "1"))
REFERENCES = {
    "policy-1-operator": (ACCESS, ("3",)),
    "policy-1-purposes": ((("5", "2"),) + POLICY, ("1",)),
    "policy-1-data": ((("5", "2"), ("5", "5"), ("6", "1")) + POLICY, ("1",)),
    "policy-1-retention": ((("5", "7"),) + POLICY, ("1",)),
    "policy-1-deletion": ((("21", "4"),) + POLICY, ("5",)),
    "policy-1-not_found_on_checked_pages": (ACCESS, ("3",)),
    "policy-1-policy_access_link_not_found": (ACCESS, ("3",)),
    "policy-7-vague_purposes": ((("5", "2"),), ("1",)),
    "policy-7-indefinite_retention": ((("5", "7"),) + POLICY, ("1",)),
    "policy-7-advertising_consent": ((("15", "1"), ("9", "1")), ("1",)),
    "policy-7-third_party_conflict": (CONSENT, ("1",)),
    "policy-7-health_processing": ((("10", "1"),), ("2",)),
    "policy-operator-conflict": (ACCESS, ("3",)),
    "form-health-field": ((("10", "1"),), ("2",)),
    "form-information": (ACCESS, ("3",)),
    "form-policy-link-http-error": (ACCESS, ("3",)),
    "form-consent-link-targets-policy": (CONSENT, ("1",)),
    "form-consent-default-checked": (CONSENT, ("1",)),
    "cookie": (CONSENT + ACCESS, ("1", "3")),
    "cross-border": ((("12", "3"), ("18", "5")), ("8", "9")),
}
ASSESSMENT_LIMITS = {
    "policy-1-operator": "Проверить идентификацию оператора и доступность политики. "
                         "Неполные реквизиты сами по себе не подтверждают состав по КоАП.",
    "policy-1-data": "Отдельно проверить фактический состав данных, цели и основание обработки. "
                     "Пробел в публичной политике не доказывает незаконную обработку.",
    "policy-1-retention": "Проверить фактическое хранение сверх необходимого срока с учётом сроков, "
                          "установленных законом или договором.",
    "policy-1-deletion": "Проверить прекращение обработки и уничтожение при достижении цели с учётом "
                         "законных исключений. Для состава по КоАП отдельно проверить наличие и срок "
                         "исполнения квалифицирующего требования.",
    "cookie": "Установить, позволяют ли идентификаторы определить пользователя и есть ли законное "
              "основание обработки. Если основание — согласие, проверить, как оно выражено и зафиксировано.",
    "cross-border": "Досье не подтверждает передачу, получателя или место баз данных. "
                    "Раздельно проверить предварительное уведомление при наличии намерения передавать данные "
                    "за рубеж и локализацию при сборе. Повторность требует самостоятельного подтверждения.",
}

# Display ranges only when the exact confirmed text gives the same legal-entity range.
SANCTIONS = {
    "1": (
        r"несовместим\w* с цел|не предусмотренн\w* законодательств",
        (150_000, 300_000), "ста пятидесяти тысяч", "трехсот тысяч",
        "если подтвердится обработка персональных данных без законного основания либо "
        "несовместимая с целями сбора и отсутствуют признаки уголовного деяния или специального состава",
    ),
    "2": (
        r"согласи\w* в письменной форме",
        (300_000, 700_000), "трехсот тысяч", "семисот тысяч",
        "если подтвердится обработка без обязательного письменного согласия либо несоблюдение "
        "требований к его содержанию и отсутствуют признаки уголовного деяния или специального состава",
    ),
    "3": (
        r"неограниченн\w* доступ",
        (30_000, 60_000), "тридцати тысяч", "шестидесяти тысяч",
        "если подтвердится неисполнение обязанности опубликовать политику или обеспечить "
        "неограниченный доступ к ней либо к сведениям о реализуемых требованиях к защите данных",
    ),
    "5": (
        r"требовани\w*.{0,450}уничтожени\w*",
        (50_000, 90_000), "пятидесяти тысяч", "девяноста тысяч",
        "если подтвердится, что в установленный срок не исполнено требование субъекта, его представителя "
        "или Роскомнадзора об уточнении, блокировании либо уничтожении неполных, устаревших, "
        "неточных, незаконно полученных или ненужных для заявленной цели данных",
    ),
    "8": (
        r"баз\w* данн.{0,100}территори\w* Российской Федерации",
        (1_000_000, 6_000_000), "одного миллиона", "шести миллионов",
        "если при сборе данных граждан РФ подтвердится неисполнение обязанности использовать базы "
        "на территории РФ для предусмотренных законом операций и не применяется законное исключение",
    ),
    "9": (
        r"повторн\w*.{0,180}(?:частью|части) 8",
        (6_000_000, 18_000_000), "шести миллионов", "восемнадцати миллионов",
        "если подтвердится повторное совершение нарушения требований локализации по части восьмой",
    ),
}


def normalized_text(text):
    return " ".join(normalize("NFC", text).split())


PENALTY_START = r"\b(?:влеч[её]т|влекут)\s+наложение\s+административного штрафа\b"
NOTE_HEADING = re.compile(r"^примечани[ея](?:\s*[:.]|\s*$)", re.I)


def verified_amount(card):
    _, limits, low_words, high_words, _ = SANCTIONS[card["part"]]
    normalized = normalized_text(card["text"]).casefold().replace("ё", "е")
    sanction = re.split(PENALTY_START, normalized)
    if len(sanction) != 2 or not re.match(rf"^{re.escape(card['part'])}\.\s+\S", sanction[0]):
        return None
    low, high = limits
    low_digits, high_digits = (rf"\s*".join(f"{value:,}".split(",")) for value in limits)
    if not re.search(
            rf"на юридических лиц\s*[-–—:]?\s*от (?:{low_words}|{low_digits}) "
            rf"до (?:{high_words}|{high_digits}) рубл(?:ей|я|ь)\s*\.\s*$", sanction[1]):
        return None
    return f"{low:,}–{high:,} руб.".replace(",", " ")


class RagError(ValueError):
    def __init__(self, code, details=None):
        super().__init__(code)
        self.details = details


class LegalRag:
    def __init__(self):
        folder = Path.home() / ".config/gol-legal-rag"
        self.tls = ssl.create_default_context(cafile=str(folder / "lan.crt"))
        self.token = (folder / "lexradar-token").read_text(encoding="utf-8").strip()
        if not self.token or not self.token.isascii() or not self.token.isprintable():
            raise RagError("rag_credentials_invalid")

    def request(self, method, path, payload=None):
        connection = http.client.HTTPSConnection(HOST, PORT, context=self.tls, timeout=15)
        try:
            connection.request(method, path, json.dumps(payload).encode() if payload is not None else None,
                               {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
            with connection.getresponse() as response:
                if response.status != 200:
                    raise RagError("rag_http_error")
                data = response.read(MAX_RESPONSE + 1)
                if len(data) > MAX_RESPONSE:
                    raise RagError("rag_response_too_large")
                try:
                    return json.loads(data)
                except (ValueError, RecursionError):
                    raise RagError("rag_json_invalid") from None
        finally:
            connection.close()

    def search(self, filters, query, as_of):
        # The API uses different field names for request filters and returned hits.
        payload = dict(query=query, collection=COLLECTION, mode="LEGAL",
                       as_of=as_of.isoformat(), limit=3)
        payload["act_number"] = filters["law"].strip().casefold()
        for key in ("article", "part", "point", "subpoint"):
            if filters.get(key) is not None:
                payload[key] = filters[key]
        response = self.request("POST", "/search", payload)
        if not isinstance(response, dict) or not isinstance(response.get("hits"), list):
            raise RagError("rag_search_schema_invalid")
        if len(response["hits"]) > payload["limit"]:
            raise RagError("rag_result_limit_exceeded")
        cards = {}
        note_ids = set()
        sanction_lookup = (payload["act_number"] == "195-фз" and filters.get("article") == "13.11"
                           and filters.get("part") in SANCTIONS)
        for index, row in enumerate(response["hits"]):
            if not isinstance(row, dict):
                raise RagError("rag_search_schema_invalid", {"hit": index})
            act_number = row.get("act_number")
            coordinates = ("article", "part", "point", "subpoint")
            mismatches = [key for key in coordinates if
                          filters.get(key) is not None and row.get(key) != filters[key]]
            if (not isinstance(act_number, str) or
                    normalize("NFC", act_number).strip().casefold() !=
                    normalize("NFC", filters["law"]).strip().casefold()):
                mismatches.insert(0, "act_number")
            if mismatches:
                details = {"hit": index, "fields": mismatches, "coordinates": {}}
                for key in ("id", "act_number", *coordinates):
                    if key in row:
                        value = row[key]
                        details["coordinates"][key] = value[:200] if isinstance(value, str) else (
                            value if value is None or type(value) is int else type(value).__name__)
                raise RagError("rag_filter_mismatch", details)
            if (row.get("document_type") != "npa" or row.get("metadata_status") != "confirmed"
                    or row.get("source_status") != "confirmed_active"):
                raise RagError("rag_source_unconfirmed", {"hit": index})
            card = {key: row.get(key) for key in ("id", "text", "revision", "valid_from", "valid_to")}
            card["source_url"] = row.get("source")
            for key in ("id", "text", "source_url", "revision", "valid_from"):
                if not isinstance(card[key], str) or not card[key].strip():
                    raise RagError("rag_source_incomplete")
            if len(card["text"]) > 6000 or len(card["id"]) > 200:
                raise RagError("rag_source_too_large")
            if not card["id"].isascii() or not all(char.isalnum() or char in "-_.:" for char in card["id"]):
                raise RagError("rag_source_id_invalid")
            if "valid_to" not in row:
                raise RagError("rag_validity_missing")
            try:
                source = urlsplit(card["source_url"])
            except ValueError:
                raise RagError("rag_source_url_invalid") from None
            if source.scheme != "https" or not source.hostname or source.username is not None:
                raise RagError("rag_source_url_invalid")
            try:
                dates = {key: date.fromisoformat(card[key]) for key in ("revision", "valid_from", "valid_to")
                         if card[key] is not None}
            except (TypeError, ValueError):
                raise RagError("rag_validity_invalid") from None
            if any(value.isoformat() != card[key] for key, value in dates.items()):
                raise RagError("rag_validity_invalid")
            if max(dates["valid_from"], dates["revision"]) > as_of or (
                    "valid_to" in dates and dates["valid_to"] <= as_of):
                raise RagError("rag_source_inactive")
            card["law"] = filters["law"]
            card.update({key: row[key] for key in coordinates if key in row})
            if sanction_lookup:
                card["sha256"] = row.get("sha256")
            is_note = sanction_lookup and any(
                isinstance(row.get(key), str) and NOTE_HEADING.match(normalized_text(row[key]))
                for key in ("heading", "parent_context")
            )
            card_id = card["id"]
            if card_id in cards and (cards[card_id] != card or is_note != (card_id in note_ids)):
                raise RagError("rag_source_conflict")
            cards[card_id] = card
            if is_note:
                note_ids.add(card_id)
        if note_ids:
            for card_id in note_ids:
                del cards[card_id]
            if not cards:
                raise RagError("rag_sanction_notes_only", {"ids": sorted(note_ids)})
        texts = {normalized_text(card["text"]) for card in cards.values()}
        if len(texts) > 1:
            if sanction_lookup and len(texts) == 2:
                versions = {(card["source_url"], card["revision"], card["valid_from"],
                             card["valid_to"]) for card in cards.values()}
                hashes = [card["sha256"] for card in cards.values()]
                if (len(versions) == 1
                        and all(isinstance(value, str) and re.fullmatch(r"[a-fA-F0-9]{64}", value)
                                and value == hashes[0] for value in hashes)):
                    opening = rf"^{re.escape(filters['part'])}\.\s+"
                    # The statutory dash and penalty lead-in establish the order without search ranks.
                    dispositions = [card for card in cards.values()
                                    if re.match(opening, normalized_text(card["text"]))
                                    and re.search(r"[, ]\s*[-–—]$", card["text"].rstrip())
                                    and not re.search(PENALTY_START, normalized_text(card["text"]), re.I)]
                    penalties = [card for card in cards.values()
                                 if re.match(PENALTY_START, normalized_text(card["text"]), re.I)]
                    if len(dispositions) == len(penalties) == 1:
                        disposition, = dispositions
                        fine, = penalties
                        return [dict(disposition, text=f'{disposition["text"].rstrip()}\n{fine["text"].lstrip()}',
                                     fragments=[disposition, fine])]
            raise RagError("rag_source_ambiguous", {"ids": sorted(cards)})
        return list(cards.values())


def retrieve(records, as_of, protocol, cache=None):
    cache = {} if cache is None else cache
    client = cache.get("client")
    if client is None:
        client = LegalRag()
        health = client.request("GET", "/health")
        if (not isinstance(health, dict) or not health
                or health.get("status") in {"error", "unhealthy", "down"}):
            raise RagError("rag_health_invalid")
        cache["client"] = client
    protocol["health_ok"] = True

    def lookup(item, filters, purpose, subject):
        act = "КоАП РФ (195-ФЗ)" if purpose == "koap" else "Федеральный закон 152-ФЗ"
        query = f'{act}, статья {filters["article"]}, часть {filters["part"]}'
        if "point" in filters:
            query += f', пункт {filters["point"]}'
        search = dict(episode_id=item["id"], filters=filters, purpose=purpose, status="NOT_TESTED",
                      query=query, as_of=as_of.isoformat())
        protocol["searches"].append(search)
        key = (as_of, tuple(filters.items()))
        search["reused_in_run"] = key in cache
        try:
            if key not in cache:
                try:
                    cache[key] = client.search(filters, query, as_of)
                except RagError as exc:
                    if str(exc) != "rag_filter_mismatch":
                        raise
                    # Some searches return semantic fallback hits unrelated to the filters.
                    # Discard the whole batch and retry with a citation-shaped query.
                    retry = f'ч. {filters["part"]} ст. {filters["article"]} {act}'
                    if "point" in filters:
                        retry = f'п. {filters["point"]} {retry}'
                    search.update(rejected=dict(error=str(exc), details=exc.details), retry_query=retry)
                    cache[key] = client.search(filters, retry, as_of)
            cards = cache[key]
            if any(not re.search(subject, " ".join(card["text"].split()), re.I) for card in cards):
                raise RagError("rag_source_inapplicable")
        except RagError as exc:
            search.update(status="REJECTED", error=str(exc), details=exc.details)
            return []
        except (OSError, http.client.HTTPException) as exc:
            search.update(status="UNAVAILABLE", error=type(exc).__name__)
            return []
        search.update(sources=cards, status="PASS" if cards else "NO_SOURCE")
        return sorted(cards, key=lambda card: (max(card["valid_from"], card["revision"]), card["id"]))

    candidates = []
    for item in records:
        references, parts = REFERENCES[item["fact_type"]]
        audit_days = {datetime.fromisoformat(proof["captured_at"]).astimezone(
            ZoneInfo("Europe/Moscow")).date() for proof in item["evidence"]}
        if max(audit_days or {date.fromisoformat(item["audit_date"])}) > as_of:
            raise RagError("rag_audit_date_in_future")
        norms, koap = [], []
        for coordinate in references:
            filters = dict(law="152-ФЗ", **dict(zip(("article", "part", "point"), coordinate)))
            cards = lookup(item, filters, "norm", PRINCIPLES[coordinate])
            if cards:
                norms.append(cards[0])
            else:
                protocol.setdefault("norm_gaps", {}).setdefault(item["id"], []).append(filters)
        for part in parts:
            filters = dict(law="195-ФЗ", article="13.11", part=part)
            subject, _, _, _, conditions = SANCTIONS[part]
            cards = lookup(item, filters, "koap", subject)
            amount = verified_amount(cards[0]) if cards else None
            if not cards:
                gap = "koap_source_unconfirmed"
            elif not amount:
                gap = "legal_entity_range_unconfirmed"
            else:
                koap.append(dict(cards[0], amount=amount, conditions=conditions))
                continue
            protocol.setdefault("sanction_gaps", {}).setdefault(item["id"], {})[part] = gap
        candidates.append(dict(episode_id=item["id"], fact_type=item["fact_type"], title=item["title"],
                               observation=item["observation"], limits=item["limits"], question=item["question"],
                               audit_date=item["audit_date"],
                               legal_scope=ASSESSMENT_LIMITS.get(item["fact_type"], item["limits"]),
                               evidence_ids=sorted({e["evidence_id"] for e in item["evidence"]}),
                               evidence=[dict(evidence_id=proof["evidence_id"], quote=proof["quote"])
                                         for proof in item["evidence"] if proof["quote"]],
                               norms=norms, koap=koap, guidance=[]))
    return candidates
