"""Integrity checks for the isolated campaign preview."""

import hashlib
from functools import lru_cache
import html
import json
import re
import sqlite3
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from control_followup import sent_time
from control_industry_reviews import REVIEW_CODES, STATE_DIR, Reviews, review_due
from pydantic import AwareDatetime, Field, HttpUrl, model_validator

from .contact_admission import MOSCOW, Queue
from .contact_reservation import Blocked
from .legal_red_team import APPROVED_SHA256, COVER_SHA256, episode_digest
from .models import Model
from .verifier.legal_cards import card_hash
from .verifier.models import SourceRegistry
from .verifier.registry import assess_registry

SHA = r"^[0-9a-f]{64}$"
COUPON_TEMPLATE = Path(__file__).resolve().parents[2] / "approved-templates/Coupon_v1.2.html"
COUPON_TEMPLATE_SHA256 = "e127ac49ab19b0731eaf503133b68ae5fdbd6d4b6841854f9e94d2194e9fc1d7"
COUPON_CONTRACT_TERMS = "Для получения скидки достаточно заключить договор в срок действия купона. Оплата в этот срок не требуется."
MAX_ARTIFACT = 10 * 1024 * 1024
TOKEN = re.compile(r"\{\{\s*([a-z][a-z0-9_]*)\s*\}\}")
SECTIONS = re.compile(
    r"\{\{#(episodes|evidence|qualifications|sanctions|summary_rows)\}\}(.*?)\{\{/\1\}\}",
    re.S,
)
GLOBAL_FIELDS = frozenset({
    "organization_name", "site_url", "as_of", "proposal_sent_date",
    "risk_scenario_pdf_filename", "repeat_proposal_paragraph", "contact_phone", "contact_email",
})
SECTION_FIELDS = {
    "episodes": ("episode_id", "observation_code", "title", "observed_at", "url", "description"),
    "evidence": ("episode_id", "url", "observed_at", "location", "quote", "sha256"),
    "qualifications": ("episode_id", "norm_reference", "subject", "conditions", "exceptions", "conclusion"),
    "sanctions": ("episode_id", "koap_reference", "subject", "conditions", "approved_sanction_text"),
    "summary_rows": ("episode_id", "title", "conclusion", "priority"),
}


class LegalReviewLink(Model):
    """References existing LegalSourceCard and NormRequirementSpec records."""

    episode_id: str = Field(min_length=1)
    observation_code: str = Field(min_length=1)
    evidence_sha256: str = Field(pattern=SHA)
    requirement_id: str
    norm_card_id: str
    norm_card_sha256: str = Field(pattern=SHA)
    koap_card_id: str
    koap_card_sha256: str = Field(pattern=SHA)
    subject: str = Field(min_length=1)
    conditions: list[str] = Field(min_length=1)
    exceptions: list[str]
    applicable_at: AwareDatetime
    approved_at: AwareDatetime
    reviewer: str = Field(min_length=1)
    disposition: str = Field(pattern=r"^(conditional|established_by_human_review)$")

    @model_validator(mode="after")
    def distinct_sources(self):
        if self.norm_card_id == self.koap_card_id:
            raise ValueError("Separate KoAP card required")
        return self


class ChecklistItem(Model):
    dossier_sha256: str = Field(pattern=SHA)
    evidence_sha256: str = Field(pattern=SHA)
    url: HttpUrl
    observed_at: AwareDatetime
    action: str = Field(min_length=1)
    priority: str = Field(min_length=1)
    acceptance: str = Field(min_length=1)
    owner: str | None = Field(default=None, min_length=1)


class Coupon(Model):
    code: str = Field(pattern=SHA)
    proposal_email_id: str
    proposal_document_id: str
    proposal_sha256: str = Field(pattern=SHA)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    original_price: Decimal = Field(gt=0)
    final_price: Decimal = Field(ge=0)
    discount_amount: Decimal = Field(gt=0)
    extended_original_price: Decimal | None = Field(default=None, gt=0)
    extended_final_price: Decimal | None = Field(default=None, ge=0)
    activation_terms: str = Field(min_length=1)
    activation_basis: Literal["contract_signed"] | None = None
    expires_at_rule: str = Field(pattern=r"^actual_third_sent_moscow_plus_7_calendar_days$")

    @model_validator(mode="after")
    def amounts(self):
        if self.original_price - self.final_price != self.discount_amount:
            raise ValueError("Coupon prices do not reconcile")
        return self


def coupon_expiry(sent_at):
    return sent_at.astimezone(MOSCOW) + timedelta(days=7) if sent_at is not None else None


def published_industry_review(row, *, state_dir=None):
    industry = row.get("industry")
    if isinstance(industry, str):
        industry = industry.strip().upper()
    verified = row.get("industry_verified")
    if (industry in (None, "") and (verified is True or verified == "true")
            and row.get("segment") == "Медицинские организации"):
        industry = "MED"
    if industry == "FITNESS":
        industry = "FIT"
    elif industry == "CONSTRUCTION":
        industry = "BUILD"
    if industry not in REVIEW_CODES:
        raise Blocked("industry_missing_or_unknown")
    try:
        review, pdf = Reviews(state_dir or STATE_DIR).current(industry)
    except ValueError:
        raise Blocked(f"industry_review_unavailable_{industry}") from None
    except (OSError, sqlite3.Error):
        raise Blocked("industry_review_storage_unavailable") from None
    if industry == "MED" and review["version"] != "1.3":
        raise Blocked("med_industry_review_version_unapproved")
    return review, pdf


def review_binding(key, materials):
    """Bind material approvals to the complete set of values and evidence records."""
    raw = json.dumps(materials, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256((key + raw).encode()).hexdigest()


def render_template(template, values, sections=None):
    """Substitute only approved tokens; the approved HTML owns layout and prose."""
    sections = sections or {}
    if "{%" in template or "{#" in template:
        raise Blocked("unsupported_template_syntax")
    if set(values) - GLOBAL_FIELDS or set(sections) - SECTION_FIELDS.keys():
        raise Blocked("unknown_template_variable")

    def render_fragment(fragment, fields, allowed):
        def replace(match):
            key = match[1]
            if key not in allowed or not isinstance(fields.get(key), str):
                raise Blocked("unknown_or_missing_template_variable")
            value = fields[key]
            if key in {"url", "site_url"}:
                parsed = urlsplit(value)
                if (parsed.scheme not in {"https", "http"} or not parsed.hostname
                        or parsed.username is not None or parsed.password is not None
                        or any(c.isspace() or c == "\\" for c in value)):
                    raise Blocked("unsafe_template_url")
            return html.escape(value, quote=True)

        # Check syntax before replacing, so braces in evidence remain plain data.
        if "{{" in TOKEN.sub("", fragment) or "}}" in TOKEN.sub("", fragment):
            raise Blocked("unsupported_template_syntax")
        return TOKEN.sub(replace, fragment)

    parts = []
    end = 0
    for match in SECTIONS.finditer(template):
        parts.append(render_fragment(template[end:match.start()], values, GLOBAL_FIELDS))
        name, fragment = match.groups()
        if name not in sections:
            raise Blocked("missing_template_section")
        render_fragment(fragment, dict.fromkeys(SECTION_FIELDS[name], "https://example.invalid"),
                        SECTION_FIELDS[name])
        for record in sections[name]:
            if set(record) - set(SECTION_FIELDS[name]):
                raise Blocked("unknown_section_variable")
            parts.append(render_fragment(fragment, record, SECTION_FIELDS[name]))
        end = match.end()
    parts.append(render_fragment(template[end:], values, GLOBAL_FIELDS))
    return "".join(parts)


def material_bytes(root, relative, kind):
    """Read only a relative, non-symlink input under the supplied fixture root."""
    try:
        relative = Path(relative)
        if relative.is_absolute() or ".." in relative.parts or not relative.parts:
            raise ValueError
        path = root
        for part in relative.parts:
            path = path / part
            if path.is_symlink():
                raise ValueError
        if not path.is_file():
            raise ValueError
        with path.open("rb") as stream:
            raw = stream.read(MAX_ARTIFACT + 1)
        if len(raw) > MAX_ARTIFACT:
            raise ValueError
        if kind == "pdf" and (path.suffix.lower() != ".pdf" or not raw.startswith(b"%PDF-")):
            raise ValueError
        return raw
    except (OSError, ValueError, KeyError, TypeError):
        raise Blocked("missing_or_changed_" + kind) from None


def artifact(root, record, kind):
    try:
        raw = material_bytes(root, record["path"], kind)
        if hashlib.sha256(raw).hexdigest() != record["sha256"]:
            raise ValueError
        return raw
    except (ValueError, KeyError, TypeError):
        raise Blocked("missing_or_changed_" + kind) from None


def approved_artifact(root, record, approvals, role, kind, now, binding=None):
    """Approval is an independent owner-provided record, scoped to version and bytes."""
    if not isinstance(record, dict) or not record.get("version"):
        raise Blocked("approval_missing_" + role)
    matches = [
        item for item in approvals
        if (item.get("role"), item.get("version"), item.get("sha256"), item.get("binding"))
        == (role, record["version"], record.get("sha256"), binding)
    ]
    if len(matches) != 1:
        raise Blocked("approval_missing_" + role)
    approval = matches[0]
    try:
        valid = (approval["reviewer"].strip()
                 and sent_time(approval["approved_at"]) <= now <= sent_time(approval["valid_until"]))
    except (KeyError, ValueError, TypeError, AttributeError):
        valid = False
    if not valid:
        raise Blocked("approval_invalid_" + role)
    return artifact(root, record, kind)


def review_sources(root, materials, approvals, links, now):
    raw = approved_artifact(root, materials.get("legal_registry"), approvals,
                            "legal_registry", "registry", now)
    registry = SourceRegistry.model_validate_json(raw)
    registry._source_root = (root / materials["legal_registry"]["path"]).parent
    cards = {card.id: card for card in registry.cards}
    requirements = {item.requirement_id: item for item in registry.requirements}
    assessments = {}
    for link in links:
        requirement = requirements.get(link.requirement_id)
        if requirement is None or requirement.source_card_id != link.norm_card_id:
            raise Blocked("review_requirement_unconfirmed")
        event = link.applicable_at.astimezone(MOSCOW).date()
        if event not in assessments:
            assessments[event] = assess_registry(registry, event, now, recheck_days=30)
        for card_id, digest in ((link.norm_card_id, link.norm_card_sha256),
                                (link.koap_card_id, link.koap_card_sha256)):
            card = cards.get(card_id)
            if not card or card_hash(card) != digest or card.source_kind != "normative_act":
                raise Blocked("review_source_unconfirmed")
            assessment = assessments[event][card_id].card_assessment
            if (assessment.technical_integrity != "consistent"
                    or assessment.temporal_claim != "within_declared_interval"):
                raise Blocked("review_source_unconfirmed")

    return cards


def review_coordinates(card):
    labels = {"ст": "article", "статья": "article", "ч": "part", "часть": "part",
              "п": "point", "пункт": "point"}
    coordinate = r"\b(статья|ст|часть|ч|пункт|п)\.?\s*(\d+(?:\.\d+)*)\b"
    provision = card.provision.lower()
    matches = re.findall(coordinate, provision)
    coordinates = {labels[label]: value for label, value in matches}
    if (re.sub(coordinate, "", provision).strip(" ,.()")
            or len(matches) != len(coordinates) or not {"article", "part"} <= coordinates.keys()):
        return ()
    return tuple(coordinates.get(label) for label in ("article", "part", "point")
                 if label in coordinates)


INHERITED_COMPLAINT_VERSION = "complaint-v3-from-proposal"
COMPLAINT_TEMPLATE_SHA256 = "a26e035a1ed79fd9988e277f0e170ab5c0cdfe5d20889d3a06e76d567c849231"


def saved_complaint_references(root, dossier, original):
    """Reuse the local legal snapshot for the same Sent proposal and audit."""
    try:
        report = json.loads(material_bytes(root, "touch-dossier-diagnostics.json", "template"))
        row = report["rows"][original["email_id"]]
        if row["dossier"] != dossier or row["original"] != original:
            return {}
        html_record = row["bundle"]["html"]
        artifact(root, html_record, "template")
        folder = Path(html_record["path"]).parent
        sources = json.loads(material_bytes(root, folder / "sources.json", "template"))
        validation = json.loads(material_bytes(root, folder / "validation.json", "template"))
        scenario = json.loads(material_bytes(root, folder / "risk_scenario.json", "template"))
        snapshot = hashlib.sha256(json.dumps(sources, sort_keys=True).encode()).hexdigest()
        if (not folder.name.startswith(f"legal-red-team-{snapshot}-")
                or sources["dossier"] != dossier
                or sources["original_proposal_sha256"] != original["sha256"]
                or scenario["manifest_sha256"] != dossier["sha256"]
                or validation["html_sha256"] != html_record["sha256"]
                or validation["rag_connected"] is not True
                or validation["program_validation"] != "PASS"):
            return {}
        return {(item["fact_type"], item["evidence_sha256"]): item for item in scenario["episodes"]
                if item["evidence_sha256"] == episode_digest(item)}
    except (Blocked, KeyError, TypeError, ValueError):
        return {}


@lru_cache(maxsize=512)
def _proposal_text(root, path, sha256):
    """Cache only deterministic text extraction, never the material or admission decision."""
    from io import BytesIO
    from pypdf import PdfReader

    raw = artifact(root, {"path": path, "sha256": sha256}, "pdf")
    pdf = PdfReader(BytesIO(raw), strict=True)
    return " ".join(" ".join(page.extract_text() for page in pdf.pages).split())


def inherited_complaint_html(root, materials):
    """Use only the intersection of the sent proposal and confirmed first-audit findings."""
    from pypdf.errors import PdfReadError

    from .auditors.evidence import load_packet
    from .auditors.evidence_limits import MAX_PACKET_BYTES
    from .legal_rag import PRINCIPLES, REFERENCES, SANCTIONS, verified_amount
    from .legal_red_team import (
        APPROVED_TEMPLATE, complaint_data, complaint_reasoning, episodes, evidence_days,
        evidence_gaps, host, render,
    )
    from .proposal_rules import BLOCKS, HEALTH_FIELD_BLOCK

    original = materials["sent_proposal"]
    dossier = materials["dossier"]
    variables = materials["variables"]
    artifact(root, dossier, "dossier_manifest")
    audit_path = str(Path(dossier["path"]).parent.parent / "review.json")
    try:
        audit = json.loads(material_bytes(root, audit_path, "template"))
        published = audit["control_center"]
        if (published["hashes"]["pdf"] != original["sha256"]
                or dossier["proposal_sha256"] != original["sha256"]
                or published["job_id"] != dossier["job_id"]
                or published["domain"] != host(variables["site_url"])
                or audit["packet_sha256"] != dossier["packet_sha256"]):
            raise Blocked("proposal_dossier_evidence_conflict")
        confirmed = {item["rule_id"]: item for item in audit["findings"] if item.get("confirmed") is True}
        artifact(root, original, "pdf")  # Check the on-disk bytes even on cache hits.
        text = _proposal_text(root, original["path"], original["sha256"])
    except (AttributeError, KeyError, TypeError, ValueError, PdfReadError):
        raise Blocked("original_proposal_findings_unavailable") from None
    _, start, rest = text.partition("ЧТО ВЫЯВЛЕНО")
    findings, end, _ = rest.partition("ЧТО ЭТО ЗНАЧИТ ДЛЯ БИЗНЕСА")
    if not start or not end:
        raise Blocked("original_proposal_findings_unavailable")

    blocks = {**BLOCKS, 6: HEALTH_FIELD_BLOCK}
    if 7 in confirmed:
        blocks[7] = dict(title="ПРОВЕРКА ФОРМУЛИРОВОК ПОЛИТИКИ ОБРАБОТКИ ДАННЫХ",
                         paragraphs=list(dict.fromkeys(proof["explanation"]
                                                       for proof in confirmed[7]["evidence"])))
    approved_findings = []
    for number, block in blocks.items():
        if number not in confirmed or (number == 4 and audit.get("block4_without_evidence") is True):
            continue
        title = block["title"]
        after_title = findings.partition(title)[2].strip()
        paragraphs = block["paragraphs"] if number >= 6 else block["paragraphs"][:1]
        text = " ".join(" ".join(paragraphs).split())
        if text and after_title.startswith(text):
            approved_findings.append(confirmed[number])
    if not approved_findings:
        raise Blocked("original_proposal_findings_unavailable")
    try:
        packet = load_packet((root / dossier["path"]).parent, MAX_PACKET_BYTES,
                             allow_site_freshness=True)
    except (OSError, ValueError):
        raise Blocked("saved_dossier_unverified") from None
    domain = host(variables["site_url"])
    if packet.manifest_sha256 != dossier["sha256"] or host(str(packet.data.target_url)) != domain:
        raise Blocked("proposal_dossier_evidence_conflict")
    records = episodes(packet, domain, approved_findings=approved_findings)
    records = [item for item in records if not evidence_gaps(item)]
    if not records:
        raise Blocked("original_proposal_findings_unavailable")

    saved = saved_complaint_references(root, dossier, original)
    name = variables["organization_name"]
    sent = date.fromisoformat(variables["proposal_sent_date"])
    for item in records:
        audit_day, = evidence_days(item)
        if audit_day > sent:
            raise Blocked("proposal_dossier_evidence_conflict")
        references, parts = REFERENCES[item["fact_type"]]
        previous = saved.get((item["fact_type"], episode_digest(item)), {})
        norms, koap = [], []
        for card in previous.get("norms", []) + previous.get("koap", []):
            try:
                if (max(date.fromisoformat(card[key]) for key in ("valid_from", "revision")) > audit_day
                        or (card["valid_to"] and date.fromisoformat(card["valid_to"]) <= audit_day)):
                    continue
                coordinate = tuple(card[key] for key in ("article", "part", "point") if card.get(key))
                content = " ".join(card["text"].split())
                if (card["law"] == "152-ФЗ" and coordinate in references
                        and re.search(PRINCIPLES[coordinate], content, re.I)):
                    norms.append(card)
                elif (card["law"] == "195-ФЗ" and card["article"] == "13.11"
                        and not card.get("point") and card["part"] in parts):
                    subject, _, _, _, conditions = SANCTIONS[card["part"]]
                    amount = verified_amount(card)
                    if amount and re.search(subject, content, re.I):
                        koap.append(dict(card, amount=amount, conditions=conditions))
            except (KeyError, TypeError, ValueError):
                continue
        item.update(legal_assessment=complaint_reasoning(item, name), norms=norms, koap=koap)
    template = APPROVED_TEMPLATE.with_name("Legal_Complaint_Visual_v3.html")
    if hashlib.sha256(template.read_bytes()).hexdigest() != COMPLAINT_TEMPLATE_SHA256:
        raise Blocked("approved_second_touch_template_mismatch")
    data = complaint_data(dict(organization_name=name, site_url=variables["site_url"], episodes=records),
                          include_unpriced=True)
    return render(data, complaint=True)


def attachment_manifest(row, evidence, queue, attach_original, root, approvals, now, key,
                        *, synthetic=False, autonomous=False, industry_state=None, dynamic_coupon=False):
    materials = row.get("materials", {})
    original = materials.get("sent_proposal")
    inherited = (queue == Queue.LEGAL_RED_TEAM
                 and materials.get("complaint_basis") == INHERITED_COMPLAINT_VERSION)
    if inherited or attach_original or queue == Queue.FINAL_OFFER or (autonomous and row.get("individual_admission")):
        if (not original or original.get("email_id") != evidence.selected_email_id
                or original.get("recipient_id") != evidence.recipient_id
                or original.get("account_id") != evidence.organization_id
                or original.get("attachment_bound") is not True
                or not original.get("attachment_id") or not original.get("document_id")):
            raise Blocked("original_sent_proposal_unavailable")
        artifact(root, original, "pdf")

    html_role = queue.value + "_html"
    letter_role = queue.value + "_letter"
    if inherited:
        validation = materials.get("legal_validation", {})
        scenario = materials.get("stress_test_pdf")
        if (materials.get(html_role, {}).get("sha256") != APPROVED_SHA256
                or materials.get(letter_role, {}).get("sha256") != COVER_SHA256):
            raise Blocked("approved_second_touch_template_mismatch")
        for role in (html_role, letter_role):
            artifact(root, materials[role], "template")
        if not scenario:
            raise Blocked("approval_missing_stress_test_pdf")
        if (validation.get("status") != "INHERITED" or validation.get("blockers") != []
                or validation.get("renderer") != "chromium" or validation.get("render_ok") is not True
                or validation.get("client_release_allowed") is False
                or scenario.get("version") != INHERITED_COMPLAINT_VERSION
                or validation.get("artifact_sha256") != scenario.get("sha256")
                or validation.get("template_sha256") != COMPLAINT_TEMPLATE_SHA256
                or validation.get("html_sha256") != hashlib.sha256(
                    inherited_complaint_html(root, materials).encode()).hexdigest()):
            raise Blocked("render_binding_unconfirmed")
        artifact(root, scenario, "pdf")
        binding = review_binding(key, materials)
        if any(item.get("rejection_reason") and
               (item.get("role"), item.get("version"), item.get("sha256"), item.get("binding"))
               == ("stress_test_pdf", scenario["version"], scenario["sha256"], binding)
               for item in approvals):
            raise Blocked("pdf_version_rejected")
        manifest = [dict(role="stress_test_pdf", sha256=scenario["sha256"], version=scenario["version"])]
        if attach_original:
            if original["sha256"] == scenario["sha256"]:
                raise Blocked("duplicate_attachment")
            manifest.append(dict(role="sent_proposal", sha256=original["sha256"], version=original["version"]))
        return manifest

    approved = {
        role: approved_artifact(root, materials.get(role), approvals, role, "template", now)
        for role in (html_role, letter_role)
    }
    dynamic_coupon = dynamic_coupon and queue == Queue.FINAL_OFFER
    if dynamic_coupon and materials[html_role]["sha256"] != COUPON_TEMPLATE_SHA256:
        raise Blocked("approved_coupon_template_mismatch")
    try:
        # The pinned Jinja template is rendered by legal_red_team, with its own
        # schema. The reviewed PDF and template hashes are checked below.
        if not dynamic_coupon and (queue != Queue.LEGAL_RED_TEAM
                                   or materials[html_role]["sha256"] != APPROVED_SHA256):
            render_template(approved[html_role].decode(), materials.get("variables", {}),
                            materials.get("sections", {}))
        if queue == Queue.LEGAL_RED_TEAM and not synthetic:
            if (materials[html_role]["sha256"] != APPROVED_SHA256
                    or materials[letter_role]["sha256"] != COVER_SHA256):
                raise Blocked("approved_second_touch_template_mismatch")
        else:
            render_template(approved[letter_role].decode(), materials.get("variables", {}))
    except (UnicodeError, ValueError, TypeError, AttributeError):
        raise Blocked("template_render_failed") from None

    if queue == Queue.LEGAL_RED_TEAM:
        validation = materials.get("legal_validation", {})
        if (validation.get("status") != "REVIEWED" or validation.get("blockers") != []
                or validation.get("renderer") != "chromium"
                or validation.get("render_ok") is not True):
            raise Blocked("legal_review_or_render_hold")
        scenario = materials.get("stress_test_pdf")
        if not scenario:
            raise Blocked("approval_missing_stress_test_pdf")
        if (validation.get("artifact_sha256") != scenario.get("sha256")
                or validation.get("template_sha256") != materials[html_role]["sha256"]):
            raise Blocked("render_binding_unconfirmed")
        links = [LegalReviewLink.model_validate(item) for item in validation.get("reviews", [])]
        if (not links or any(item.approved_at > now or item.applicable_at > now for item in links)
                or {(item.episode_id, item.observation_code) for item in links} != {
                    (item.get("episode_id"), item.get("observation_code"))
                    for item in materials.get("sections", {}).get("episodes", [])
                }):
            raise Blocked("legal_review_or_render_hold")
        if not synthetic:
            rendered = reviewed_stress_html(root, materials, approvals, now)
            if validation.get("html_sha256") != hashlib.sha256(rendered.encode()).hexdigest():
                raise Blocked("reviewed_stress_html_changed")
        kinds = ["stress_test_pdf"]
    else:
        if not materials.get("coupon"):
            raise Blocked("commercial_terms_unapproved")
        coupon = Coupon.model_validate(materials["coupon"])
        if (coupon.code != key or (coupon.proposal_email_id, coupon.proposal_document_id,
                                  coupon.proposal_sha256)
                != (evidence.selected_email_id, original["document_id"], original["sha256"])):
            raise Blocked("coupon_binding_unconfirmed")
        items = [ChecklistItem.model_validate(item) for item in materials.get("checklist", [])]
        if not items or (autonomous and any(not item.owner or not item.owner.strip() for item in items)):
            raise Blocked("checklist_unconfirmed")
        if not synthetic:
            from .auditors.evidence import verify_dossier

            dossier = materials.get("dossier") or {}
            if (not dossier.get("job_id") or dossier.get("proposal_sha256") != original["sha256"]
                    or any(dossier.get(field) != original[field] for field in
                           ("account_id", "email_id", "document_id", "attachment_id"))):
                raise Blocked("checklist_dossier_binding_unconfirmed")
            artifact(root, dossier, "dossier_manifest")
            try:
                collection, manifest_sha = verify_dossier((root / dossier["path"]).parent,
                                                          allow_site_freshness=True)
            except (OSError, ValueError):
                raise Blocked("checklist_dossier_unverified") from None
            sources = {(source.sha256, source.source, source.captured_at) for source in collection.evidence}
            sources.update((artifact_item.sha256, source.source, source.captured_at)
                           for source in collection.evidence for artifact_item in source.artifacts)
            if manifest_sha != dossier["sha256"] or any(
                    item.dossier_sha256 != manifest_sha
                    or (item.evidence_sha256, item.url, item.observed_at) not in sources for item in items):
                raise Blocked("checklist_evidence_unconfirmed")
        if autonomous and (
                coupon.discount_amount != coupon.original_price * Decimal("0.15")
                or (coupon.extended_original_price is None) != (coupon.extended_final_price is None)
                or (coupon.extended_original_price is not None
                    and coupon.extended_final_price != coupon.extended_original_price * Decimal("0.85"))):
            raise Blocked("coupon_discount_unconfirmed")
        if autonomous and coupon.activation_basis != "contract_signed":
            raise Blocked("coupon_contract_terms_unconfirmed")
        if materials.get("coupon_expiry_mode") != "reference_actual_sent_in_approved_document":
            raise Blocked("coupon_expiry_rule_unapproved")
        if dynamic_coupon and (coupon.currency != "RUB" or coupon.activation_terms != COUPON_CONTRACT_TERMS
                               or not materials.get("coupon_contact_name", "").strip()):
            raise Blocked("coupon_contract_terms_unconfirmed")
        if dynamic_coupon:
            checklist = materials.get("checklist_pdf")
            if not isinstance(checklist, dict) or checklist.get("version") != "1.0":
                raise Blocked("checklist_version_unapproved")
        kinds = ["industry_review_pdf", "checklist_pdf"]
        if not dynamic_coupon:
            kinds.append("coupon_pdf")

    manifest = []
    for role in kinds:
        if role == "industry_review_pdf" and not synthetic:
            review, _ = published_industry_review(row, state_dir=industry_state)
            manifest.append({"role": role, "sha256": review["sha256"],
                             "version": review["version"], "revision": review["id"],
                             "industry": review["industry"],
                             "review_overdue": now.astimezone(MOSCOW).date() >
                             review_due(date.fromisoformat(review["checked_on"]))})
            continue
        record = materials.get(role)
        approved_artifact(root, record, approvals, role, "pdf", now,
                          binding=None if role == "industry_review_pdf" else review_binding(key, materials))
        manifest.append({"role": role, "sha256": record["sha256"], "version": record["version"]})
    if attach_original:
        manifest.append({"role": "sent_proposal", "sha256": original["sha256"], "version": original["version"]})
    if len({item["sha256"] for item in manifest}) != len(manifest):
        raise Blocked("duplicate_attachment")
    return manifest


def reviewed_stress_html(root, materials, approvals, now):
    """Render the approved scenario from verified dossier bytes and explicit human findings."""
    from .auditors.evidence import load_packet
    from .auditors.evidence_limits import MAX_PACKET_BYTES
    from .legal_rag import REFERENCES
    from .legal_red_team import evidence_days, evidence_gaps, episode_digest, episodes, host, render, template_data

    dossier = materials.get("dossier")
    if not dossier:
        raise Blocked("saved_dossier_missing")
    # Using artifact() here keeps manifest paths pinned and beneath the package root.
    artifact(root, dossier, "dossier_manifest")
    try:
        packet = load_packet((root / dossier["path"]).parent, MAX_PACKET_BYTES,
                             allow_site_freshness=bool(dossier.get("job_id")))
    except ValueError:
        raise Blocked("saved_dossier_unverified") from None
    if packet.manifest_sha256 != dossier["sha256"]:
        raise Blocked("dossier_manifest_changed")
    url = str(packet.data.target_url)
    variables = materials["variables"]
    if host(variables["site_url"]) != host(url) or not variables["organization_name"].strip():
        raise Blocked("dossier_identity_unconfirmed")
    episodes_by_id = {item["id"]: item for item in episodes(packet, host(url))}
    validation = materials.get("legal_validation", {})
    links = [LegalReviewLink.model_validate(item) for item in validation.get("reviews", [])]
    qualifications = {item["episode_id"]: item for item in materials["sections"]["qualifications"]}
    sanctions = {item["episode_id"]: item for item in materials["sections"]["sanctions"]}
    selected = {link.episode_id for link in links}
    if (not selected or len(selected) != len(links)
            or selected != qualifications.keys() or selected != sanctions.keys()
            or len(selected) != len(materials["sections"]["qualifications"])
            or len(selected) != len(materials["sections"]["sanctions"])
            or any(link.approved_at > now or link.applicable_at > link.approved_at for link in links)):
        raise Blocked("legal_review_or_render_hold")
    if selected - episodes_by_id.keys():
        episodes_by_id.update((item["id"], item) for item in episodes(packet, host(url), legacy=True)
                              if item["id"] in selected and item["id"] not in episodes_by_id)
    if not selected <= episodes_by_id.keys():
        raise Blocked("review_episode_missing_in_dossier")
    # Conditional findings belong in the legal review record. A client PDF requires an established finding.
    links = [link for link in links if link.disposition == "established_by_human_review"]
    if not links:
        raise Blocked("legal_review_or_render_hold")
    registry = review_sources(root, materials, approvals, links, now)
    data = template_data(dict(organization_name=variables["organization_name"],
                              site_url=url, episodes=[episodes_by_id[link.episode_id] for link in links]),
                         packet.data.started_at.strftime("%d.%m.%Y"))
    data["internal_review"] = False
    sources = {}
    for link, record, summary in zip(links, data["sections"][0]["episodes"], data["sanctions"]):
        item = episodes_by_id[link.episode_id]
        qualification, sanction = qualifications[link.episode_id], sanctions[link.episode_id]
        norm, koap = registry[link.norm_card_id], registry[link.koap_card_id]
        norm_coordinates, koap_parts = REFERENCES[item["fact_type"]]
        koap_coordinate = review_coordinates(koap)
        if (norm.act_number != "152-ФЗ" or review_coordinates(norm) not in norm_coordinates
                or koap.act_number != "195-ФЗ" or len(koap_coordinate) != 2
                or koap_coordinate[0] != "13.11" or koap_coordinate[1] not in koap_parts):
            raise Blocked("review_source_unconfirmed")
        if (link.observation_code != item["fact_type"] or evidence_gaps(item)
                or link.evidence_sha256 != episode_digest(item)
                or evidence_days(item) != {link.applicable_at.astimezone(MOSCOW).date()}
                or qualification["subject"] != link.subject or sanction["subject"] != link.subject
                or any(not condition.strip() for condition in link.conditions)
                or not qualification["conclusion"].strip() or not sanction["approved_sanction_text"].strip()):
            raise Blocked("review_dossier_evidence_unconfirmed")
        references = [card.act_name + ", " + card.provision for card in (norm, koap)]
        conditions = " ".join([link.subject, *link.conditions, *link.exceptions])
        record.update(reasoning=qualification["conclusion"], norm=" / ".join(references),
                      sanction=sanction["approved_sanction_text"])
        summary.update(norm=record["norm"], amount=record["sanction"], conditions=conditions)
        for card, title in zip((norm, koap), references):
            sources[card.id] = dict(title=title, url=str(card.source_url or card.publication_id),
                                    date=link.approved_at.astimezone(MOSCOW).strftime("%d.%m.%Y"))
    data["sources"] = list(sources.values())
    return render(data)
