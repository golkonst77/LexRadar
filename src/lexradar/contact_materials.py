"""Integrity checks for the isolated campaign preview."""

import hashlib
import html
import json
import re
import sqlite3
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

from control_followup import sent_time
from control_industry_reviews import STATE_DIR, Reviews
from pydantic import AwareDatetime, Field, HttpUrl, model_validator

from .contact_admission import MOSCOW, Queue
from .contact_reservation import Blocked
from .models import Model
from .verifier.legal_cards import card_hash
from .verifier.models import SourceRegistry

SHA = r"^[0-9a-f]{64}$"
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


class Coupon(Model):
    code: str = Field(pattern=SHA)
    proposal_email_id: str
    proposal_document_id: str
    proposal_sha256: str = Field(pattern=SHA)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    original_price: Decimal = Field(gt=0)
    final_price: Decimal = Field(ge=0)
    discount_amount: Decimal = Field(gt=0)
    activation_terms: str = Field(min_length=1)
    expires_at_rule: str = Field(pattern=r"^actual_third_sent_moscow_plus_7_calendar_days$")

    @model_validator(mode="after")
    def amounts(self):
        if self.original_price - self.final_price != self.discount_amount:
            raise ValueError("Coupon prices do not reconcile")
        return self


def coupon_expiry(sent_at):
    return sent_at.astimezone(MOSCOW) + timedelta(days=7) if sent_at is not None else None


def review_binding(key, materials):
    """Bind material approvals to the complete set of values and evidence records."""
    raw = json.dumps(materials, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256((key + raw).encode()).hexdigest()


def render_template(template, values, sections=None):
    """Substitute only approved tokens; the approved HTML owns layout and prose."""
    sections = sections or {}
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


def artifact(root, record, kind):
    """Read only a relative, non-symlink input under the supplied fixture root."""
    try:
        relative = Path(record["path"])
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
        if len(raw) > MAX_ARTIFACT or hashlib.sha256(raw).hexdigest() != record["sha256"]:
            raise ValueError
        if kind == "pdf" and (path.suffix.lower() != ".pdf" or not raw.startswith(b"%PDF-")):
            raise ValueError
        return raw
    except (OSError, ValueError, KeyError, TypeError):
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
    cards = {card.id: card for card in registry.cards}
    requirements = {item.requirement_id: item for item in registry.requirements}
    for link in links:
        requirement = requirements.get(link.requirement_id)
        if requirement is None or requirement.source_card_id != link.norm_card_id:
            raise Blocked("review_requirement_unconfirmed")
        for card_id, digest in ((link.norm_card_id, link.norm_card_sha256),
                                (link.koap_card_id, link.koap_card_sha256)):
            card = cards.get(card_id)
            event = link.applicable_at.astimezone(MOSCOW).date()
            if (not card or card_hash(card) != digest or card.source_kind != "normative_act"
                    or card.effective_from is None or event < card.effective_from
                    or (card.effective_until is not None and event > card.effective_until)):
                raise Blocked("review_source_unconfirmed")


def attachment_manifest(row, evidence, queue, attach_original, root, approvals, now, key,
                        *, synthetic=False):
    materials = row.get("materials", {})
    original = materials.get("sent_proposal")
    if attach_original or queue == Queue.FINAL_OFFER:
        if (not original or original.get("email_id") != evidence.selected_email_id
                or original.get("recipient_id") != evidence.recipient_id
                or original.get("account_id") != evidence.organization_id
                or original.get("attachment_bound") is not True
                or not original.get("attachment_id") or not original.get("document_id")):
            raise Blocked("original_sent_proposal_unavailable")
        artifact(root, original, "pdf")

    html_role = queue.value + "_html"
    letter_role = queue.value + "_letter"
    approved = {
        role: approved_artifact(root, materials.get(role), approvals, role, "template", now)
        for role in (html_role, letter_role)
    }
    try:
        render_template(approved[html_role].decode(), materials.get("variables", {}),
                        materials.get("sections", {}))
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
            review_sources(root, materials, approvals, links, now)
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
        if not items:
            raise Blocked("checklist_unconfirmed")
        if materials.get("coupon_expiry_mode") != "reference_actual_sent_in_approved_document":
            raise Blocked("coupon_expiry_rule_unapproved")
        kinds = ["industry_review_pdf", "checklist_pdf", "coupon_pdf"]

    manifest = []
    for role in kinds:
        if role == "industry_review_pdf" and not synthetic:
            try:
                review, _ = Reviews(STATE_DIR).current(row.get("industry"))
            except ValueError as exc:
                raise Blocked(str(exc)) from None
            except (OSError, sqlite3.Error):
                raise Blocked("industry_review_storage_unavailable") from None
            manifest.append({"role": role, "sha256": review["sha256"],
                             "version": review["version"], "revision": review["id"],
                             "industry": review["industry"]})
            continue
        record = materials.get(role)
        approved_artifact(root, record, approvals, role, "pdf", now,
                          binding=None if role == "industry_review_pdf" else review_binding(key, materials))
        manifest.append({"role": role, "sha256": record["sha256"]})
    if attach_original:
        manifest.append({"role": "sent_proposal", "sha256": original["sha256"]})
    if len({item["sha256"] for item in manifest}) != len(manifest):
        raise Blocked("duplicate_attachment")
    return manifest
