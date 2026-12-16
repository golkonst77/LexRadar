"""Prepare and reconcile operator-selected, unscheduled second-touch drafts."""
import argparse
import base64
import hashlib
import json
import os
import sys
from collections import Counter
from contextlib import nullcontext
from itertools import chain
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import monotonic, sleep
from urllib.parse import urlsplit

from control_followup import ID, JOURNALS, control_bindings, sent_time
from control_mail_health import live_observations, read
from control_mailing import (
    REPEAT_DRAFT_MARKER, SETTINGS_PATH, draft_hash, load_settings, repeat_draft_matches, repeat_transfers,
)
from src.lexradar.contact_admission import INDIVIDUAL, MOSCOW, OWNER_POSITION, Queue, calendar_age
from src.lexradar.contact_materials import (
    COUPON_CONTRACT_TERMS, COUPON_TEMPLATE, COUPON_TEMPLATE_SHA256, MAX_ARTIFACT, Coupon,
    COMPLAINT_TEMPLATE_SHA256, INHERITED_COMPLAINT_VERSION, artifact, coupon_expiry,
    inherited_complaint_html, material_bytes, published_industry_review, review_binding, reviewed_stress_html,
)
from src.lexradar.contact_reservation import Blocked
from src.lexradar.espo_export import ADDRESS, API, API_URL, PUBLIC_API_URL, Exporter, Hold, SENDER, check_schema, save
from src.lexradar.legal_red_team import (
    APPROVED_COVER, APPROVED_SHA256, APPROVED_TEMPLATE, COVER_SHA256, cover_letter, host,
)

REPORT = "second-touch-preview.json"
CRM_REPORT = "crm-repeat-preview.json"
SCHEDULE_REPORT = "crm-repeat-schedule.json"
REPEAT_CONTROL = "crm-repeat-control.json"
SCHEDULE_INTERVAL = 300
ADMISSION_REPORT = "touch-admission-prepared.json"
OPERATOR_EVIDENCE = "touch-operator-evidence.json"
OPERATOR_APPROVALS = "touch-individual-approvals.json"
MATERIAL_APPROVALS = "touch-material-approvals.json"
RENDERED = "touch-rendered-materials.json"
DOSSIER_REPORT = "touch-dossier-diagnostics.json"
PILOTS = {"dom-clinic.ru", "innovation-clinic.ru", "sun-clinic.ru"}


def load_reconciliation_bundle(path, *, optional=False):
    try:
        batch = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if optional:
            return {}
        raise
    if not isinstance(batch, dict) or not isinstance(batch.get("rows", []), list):
        raise ValueError("invalid evidence bundle")
    return batch


class DraftAPI(API):
    """The live exporter requires complete exact searches before creating records."""

    def find(self, kind, field, value, *, operator="equals"):
        from control_sales_live_read import read_rows

        if operator != "equals":
            raise Blocked("unsupported_draft_search")
        rows = read_rows(self, kind, "id," + field, filters={
            "where[0][type]": operator, "where[0][attribute]": field, "where[0][value]": value,
        })
        if any(row.get(field) != value for row in rows):
            raise Blocked("inexact_draft_search")
        return rows


class RepeatPreviewAPI(DraftAPI):
    def __init__(self, origin=None):
        super().__init__(base_url=origin or API_URL)
        # Saved inbound events and transfers identify this CRM by its public origin.
        self.base_url = origin or PUBLIC_API_URL

    def request(self, method, route, payload=None, *, binary=False):
        if method != "GET" or payload is not None:
            raise Hold("CRM repeat preview permits only GET")
        return super().request(method, route, binary=binary)


def prepare_local_crm_preview(state):
    import fcntl
    import sqlite3
    from contextlib import closing
    from shutil import copyfile, copytree

    from control_dossiers import DossierIndex
    from control_inbound import CONFIG, DECISIONS, SNAPSHOT

    source = SETTINGS_PATH.parent
    journals = []
    for path in JOURNALS:
        if path.exists():
            with path.with_suffix(".lock").open("r") as lock:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                target = state / path.name
                copyfile(path, target)
            target.with_suffix(".lock").touch()
            journals.append(target)
    if not journals:
        raise Blocked("saved_export_journals_missing")

    for name in ("mailing.json", "mailing-archive.json", "mailing-permissions.json",
                 OPERATOR_EVIDENCE, OPERATOR_APPROVALS, MATERIAL_APPROVALS, RENDERED,
                 DOSSIER_REPORT, SNAPSHOT, DECISIONS, "crm-inbound-stops.json", "second-touch-transfer.json",
                 "mailing-settings.json", SCHEDULE_REPORT):
        if (source / name).is_file():
            copyfile(source / name, state / name)
    for name in ("followup.sqlite3", "industry-reviews.sqlite3"):
        path = source / name
        if path.is_file():
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as original:
                with closing(sqlite3.connect(state / name)) as target:
                    original.backup(target)

    bindings, warnings = control_bindings(state, journals, proposal_identity=True)
    if warnings and not bindings:
        raise Blocked("saved_export_bindings_unavailable")
    dossiers = DossierIndex(source)
    for sha in {record.get("proposal_sha256") for record in bindings.values()}:
        for path in dossiers.proposals.get(sha, ()):
            copytree(source / path.parent, state / path.parent, symlinks=True)
    artifacts = source / "inbound-admission-artifacts"
    if artifacts.is_dir() and not artifacts.is_symlink():
        copytree(artifacts, state / artifacts.name, symlinks=True)
    rendered = read(state / RENDERED)
    if rendered:
        for record in rendered.values():
            if record.get("root") == str(source):
                record["root"] = str(state)
        save(state / RENDERED, rendered)

    schedule_cycle(RepeatPreviewAPI(), state, state / OPERATOR_EVIDENCE, journals,
                   inbound_config=source / CONFIG)


def document_account_verified(api, document_id, account_id):
    from control_sales_live_read import read_rows

    return [row["id"] for row in read_rows(api, f"Document/{document_id}/accounts", "id")] == [account_id]


def digest(data):
    return hashlib.sha256(data).hexdigest()


def verify_original_attachment(api, original, binding, email, account_id, *,
                               document=None, verify_account=None, get_file=None):
    aid = original["attachment_id"]
    if document is None:
        document = api.get("Document", original["document_id"])
    if (email.get("attachmentsIds") != [aid] or binding.get("attachment_id") != aid
            or document.get("id") != binding.get("document_id")
            or document.get("deleted")
            or not document.get("fileId") or document["fileId"] != binding.get("source_id")
            or document["fileId"] == aid):
        raise Blocked("original_sent_proposal_unverified")
    linked = (verify_account(document["id"], account_id) if verify_account else
              document_account_verified(api, document["id"], account_id))
    if not linked:
        raise Blocked("original_sent_proposal_unverified")
    get_file = get_file or api.file
    data = get_file(aid)
    if digest(data) != original["sha256"] or digest(get_file(document["fileId"])) != original["sha256"]:
        raise Blocked("original_sent_proposal_unverified")
    return data


def material_approvals(batch, state):
    def identity(item):
        return tuple(item.get(key) for key in ("role", "version", "sha256", "binding"))

    local = load_reconciliation_bundle(state / MATERIAL_APPROVALS, optional=True).values()
    rejected = {identity(item) for item in local if item.get("rejection_reason")}
    approvals = [item for item in batch.get("approvals", []) if identity(item) not in rejected]
    recorded = {identity(item) for item in approvals}
    approvals.extend(item for item in local if identity(item) not in recorded | rejected
                     or item.get("version") == INHERITED_COMPLAINT_VERSION and item.get("rejection_reason"))
    return approvals


def render_inputs(materials):
    return digest(json.dumps(
        {"complaint_renderer": "legal-red-team-v3.1", "materials": {
            key: value for key, value in materials.items() if key not in {"stress_test_pdf", "legal_validation"}
        }},
        sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ).encode())


def cache_material(state, root, filename, data, kind):
    folder = state / "inbound-admission-artifacts"
    folder.mkdir(mode=0o700, exist_ok=True)
    path = folder / filename
    record = dict(path=str(path.relative_to(root)), sha256=digest(data))
    if not path.exists():
        with NamedTemporaryFile(dir=folder, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(data)
                stream.flush()
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
    artifact(root, record, kind)
    return record


def saved_admission(state, *, crm_only=False):
    preview = read(state / (CRM_REPORT if crm_only else REPORT))
    admission = ({**preview, "rows": preview["technical_admission"]}
                 if crm_only and "technical_admission" in preview else read(state / ADMISSION_REPORT))
    if ((crm_only and "technical_admission" not in preview)
            or (not crm_only and not preview.get("live_inbound"))
            or preview.get("root") != str(state) or admission.get("root") != str(state)
            or not preview.get("checked_at") or preview["checked_at"] != admission.get("checked_at")
            or preview.get("target") != admission.get("target")):
        raise Blocked("saved_admission_snapshot_mismatch")
    return preview, admission


def diagnose_saved_dossiers(state, journals, *, generate_pilots=False,
                           email_id=None, crm_only=None):
    """Audit the saved Sent snapshot. Internal artifacts do not enter the approval ledger."""
    from collections import Counter

    from control_dossiers import DossierIndex

    if crm_only is None:
        crm_only = (state / CRM_REPORT).exists()
    preview, saved = saved_admission(state, crm_only=crm_only)
    bindings, warnings = control_bindings(state, journals, proposal_identity=True)
    index = DossierIndex(state)
    packages = {row["email_id"]: row for row in saved["rows"]}
    if (len(packages) != len(saved["rows"])
            or len({row["email_id"] for row in preview["rows"]}) != len(preview["rows"])):
        raise Blocked("saved_admission_snapshot_ambiguous")
    prior = read(state / DOSSIER_REPORT).get("rows", {})
    results = {}
    pilot_counts = Counter(host(package["materials"]["variables"]["site_url"])
                           for package in packages.values()
                           if package.get("materials", {}).get("variables", {}).get("site_url"))
    for row in preview["rows"]:
        eid = row["email_id"]
        if email_id is not None and eid != email_id:
            continue
        package = packages.get(eid, {})
        materials = package.get("materials", {})
        original = materials.get("sent_proposal", {})
        variables = materials.get("variables", {})
        binding = bindings.get(eid)
        url = variables.get("site_url")
        status, dossier = "saved_sent_identity_unverified", None
        if (package.get("stage") in (None, Queue.LEGAL_RED_TEAM)
                and url and original.get("email_id") == eid
                and row.get("account_id") == package.get("account_id") == original.get("account_id")
                and row.get("recipient") == package.get("recipient")
                and original.get("recipient_id") == package.get("recipient_id")):
            try:
                artifact(state, original, "pdf")
            except Blocked:
                status = "original_sent_proposal_file_missing_or_changed"
            else:
                status, dossier = index.resolve(original, binding, url, package["recipient"])
        domain = host(url) if url else None
        result = dict(domain=domain, status=status, admission_reason=row.get("reason"),
                      dossier=dossier, original=original if dossier else None)
        if dossier:
            previous = prior.get(eid, {})
            if previous.get("dossier") == dossier and previous.get("original") == original:
                for key in ("bundle", "generation_error"):
                    if key in previous:
                        result[key] = previous[key]
            if email_id is not None or (generate_pilots and domain in PILOTS and pilot_counts[domain] == 1):
                try:
                    rendered = render_prepared(state, eid, row=package)
                    result["inherited_pdf"] = rendered["output"]
                    result.pop("generation_error", None)
                except (Blocked, OSError, ValueError, TypeError, KeyError) as exc:
                    result["generation_error"] = str(exc) if isinstance(exc, Blocked) else type(exc).__name__
        results[eid] = result
    if email_id is not None and email_id not in results:
        raise Blocked("individual_package_missing_or_incomplete")
    save(state / DOSSIER_REPORT, dict(checked_at=saved["checked_at"], rows={**prior, **results},
                                     journal_warnings=len(warnings)))
    if email_id is not None:
        return results[email_id]
    categories = Counter(matched=0, missing=0, conflict=0, blocked=0)
    for row in results.values():
        status = row["status"]
        category = ("matched" if status == "matched" else "conflict" if status.endswith("_conflict")
                    else "missing" if status.endswith("_missing") else "blocked")
        categories[category] += 1
    return dict(total=len(results), resolution=categories,
                reasons=Counter(row["status"] for row in results.values()),
                admission=Counter(row["admission_reason"] for row in results.values()),
                pilots={row["domain"]: row.get("inherited_pdf") or row.get("generation_error") or row["status"]
                        for row in results.values() if row["domain"] in PILOTS})


def prepare_second_touch(state, email_id, *, crm_only=False):
    import fcntl

    with (state / "second-touch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _, admission = saved_admission(state, crm_only=crm_only)
        packages = [row for row in admission["rows"] if row["email_id"] == email_id]
        if (len(packages) != 1 or packages[0].get("stage") != Queue.LEGAL_RED_TEAM
                or packages[0].get("materials", {}).get("complaint_basis") != INHERITED_COMPLAINT_VERSION):
            raise Blocked("individual_package_missing_or_incomplete")
        return render_prepared(state, email_id, row=packages[0])


def prepare_admission(api, state, root, row, binding, email, sent, address, guard, *,
                      snapshots=None, verify_account=None, get_file=None, dossier_index=None,
                      internal_diagnostics=None, stage=None, crm_only=False, rendered_index=None):
    """Prepare a pinned package for review. Approval stays in a separate operator record."""
    from control_sales_dry_run import key_for

    eid, aid = email["id"], email["parentId"]
    if not ADDRESS.fullmatch(address):
        raise Blocked("invalid_address")
    if (not all(isinstance(binding.get(key), str) and ID.fullmatch(binding[key])
                for key in ("attachment_id", "document_id", "source_id"))
            or not binding.get("proposal_sha256")):
        raise Blocked("original_sent_proposal_unavailable")
    if snapshots is None:
        full, account = api.get("Email", eid), api.get("Account", aid)
        document = None
    else:
        accounts, documents = snapshots
        full, account, document = email, accounts.get(aid, {}), documents.get(binding["document_id"], {})
    if (full.get("id") != eid or account.get("id") != aid or account.get("deleted")
            or binding.get("account_id") != aid or full.get("parentType") != "Account"
            or full.get("status") != "Sent" or full.get("sendAt")
            or str(full.get("to") or "").strip().casefold() != address
            or any(full.get(field) != email.get(field) for field in
                   ("status", "sendAt", "dateSent", "parentType", "parentId", "to", "attachmentsIds"))
            or not account.get("name") or not host(account.get("website"))):
        raise Blocked("original_or_account_changed")
    material = dict((row or {}).get("materials", {}))
    recipient_id = (row or {}).get("facts", {}).get("recipient_id") or digest(address.encode())
    original = dict(email_id=eid, account_id=aid, recipient_id=recipient_id,
                    attachment_id=binding["attachment_id"], document_id=binding["document_id"],
                    sha256=binding["proposal_sha256"], version="sent", attachment_bound=True)
    data = verify_original_attachment(api, original, binding, full, aid, document=document,
                                      verify_account=verify_account, get_file=get_file)
    if len(data) > MAX_ARTIFACT or not data.startswith(b"%PDF-"):
        raise Blocked("original_sent_proposal_invalid_pdf")
    existing = material.get("sent_proposal")
    if existing and all(existing.get(key) == value for key, value in original.items() if key != "version"):
        artifact(root, existing, "pdf")
        original = existing
    else:
        original.update(cache_material(state, root, original["sha256"] + ".pdf", data, "pdf"))
    material["sent_proposal"] = original
    variables = dict(material.get("variables", {}))
    variables.update(organization_name=account["name"], site_url=account["website"],
                     proposal_sent_date=sent.astimezone(MOSCOW).date().isoformat())
    material["variables"] = variables
    dossier_status = "proposal_dossier_binding_missing"
    if dossier_index is not None:
        material.pop("dossier", None)
        dossier_status, dossier = dossier_index.resolve(original, binding, account["website"], address)
        if dossier is not None and root == dossier_index.state:
            material["dossier"] = dossier
        elif dossier is not None:
            dossier_status = "proposal_dossier_outside_material_root"
    stage = stage or (Queue(guard["stage"]) if guard else Queue.LEGAL_RED_TEAM)
    if stage == Queue.LEGAL_RED_TEAM:
        if material.get("legal_validation", {}).get("client_release_allowed") is False:
            raise Blocked("legal_review_or_render_hold")
        material["complaint_basis"] = INHERITED_COMPLAINT_VERSION
        material.pop("stress_test_pdf", None)
        material.pop("legal_validation", None)
        for role, template, expected, version in (
            ("legal_red_team_html", APPROVED_TEMPLATE, APPROVED_SHA256, "1.2"),
            ("legal_red_team_letter", APPROVED_COVER, COVER_SHA256, "1.1"),
        ):
            if role not in material:
                data = template.read_bytes()
                if digest(data) != expected:
                    raise Blocked("approved_second_touch_template_mismatch")
                record = cache_material(state, root, template.name, data, "template")
                material[role] = dict(record, version=version)
            elif material[role].get("sha256") != expected:
                raise Blocked("approved_second_touch_template_mismatch")
    dynamic_coupon = crm_only and stage == Queue.FINAL_OFFER
    if dynamic_coupon:
        template = COUPON_TEMPLATE.read_bytes()
        if digest(template) != COUPON_TEMPLATE_SHA256:
            raise Blocked("approved_coupon_template_mismatch")
        material["final_offer_html"] = dict(
            cache_material(state, root, COUPON_TEMPLATE.name, template, "template"), version="1.2")
        material.pop("coupon_pdf", None)
    attachment_date = guard["slot"] if guard and guard["phase"] == "slot" else datetime.now(UTC)
    attach = stage == Queue.LEGAL_RED_TEAM and calendar_age(sent, attachment_date) >= 15
    roles = (["stress_test_pdf"] if stage == Queue.LEGAL_RED_TEAM else
             ["industry_review_pdf", "checklist_pdf"] + ([] if dynamic_coupon else ["coupon_pdf"]))
    hashes = {}
    if stage == Queue.FINAL_OFFER:
        review, _ = published_industry_review(row or {}, state_dir=state if crm_only else None)
        hashes["industry_review_pdf"] = review["sha256"]
    if attach:
        roles.append("sent_proposal")
    for role, record in material.items():
        if isinstance(record, dict) and record.get("path") and role != "sent_proposal":
            kind = "pdf" if role.endswith("_pdf") else "template"
            checked = digest(material_bytes(root, record["path"], kind))
            if record.get("sha256") and record["sha256"] != checked:
                raise Blocked("missing_or_changed_" + kind)
            material[role] = {**record, "sha256": checked}
            if role in roles and role != "industry_review_pdf":
                hashes[role] = checked
    if stage == Queue.LEGAL_RED_TEAM and dossier_status == "matched":
        rendered = (read(state / RENDERED) if rendered_index is None else rendered_index).get(eid, {})
        if (rendered.get("inputs_sha256") == render_inputs(material)
                and rendered.get("root") == str(root)
                and rendered.get("legal_validation", {}).get("status") == "INHERITED"):
            record = rendered["stress_test_pdf"]
            artifact(root, record, "pdf")
            material["stress_test_pdf"] = record
            material["legal_validation"] = rendered["legal_validation"]
            hashes["stress_test_pdf"] = record["sha256"]
    if attach:
        hashes["sent_proposal"] = original["sha256"]
    internal = (internal_diagnostics or {}).get(eid, {})
    internal_review = (internal.get("bundle") if material.get("dossier")
                       and internal.get("dossier") == material["dossier"]
                       and internal.get("original") == original else None)
    return dict(email_id=eid, account_id=aid, recipient=address, stage=stage.value,
                key=key_for(aid, eid, stage), recipient_id=recipient_id, materials=material,
                original_filename=binding.get("proposal_filename"),
                dossier_status=dossier_status, internal_review=internal_review,
                content_sha256=digest(json.dumps(material, sort_keys=True, ensure_ascii=False,
                                                  separators=(",", ":")).encode()),
                attachments_sha256=hashes, missing_attachments=sorted(set(roles) - hashes.keys()))


def prepared_row(package, row, approvals, email, emails, tasks, result_fields, now, state, guard, *, history=None):
    """Populate live evidence while retaining operator facts and reviewed later-touch history."""
    from control_sales_dry_run import MAX_AGE, key_for
    from control_sales_live_read import MARKER

    eid, aid = package["email_id"], package["account_id"]
    automatic = history is not None and automatic_second_touch(package)
    if automatic:
        approval, approval_time, valid_until = second_touch_contact_evidence(package, approvals, now)
        if approval.get("binding") and approval.get("stop_review"):
            approval_time = datetime.fromisoformat(approval["stop_review"]["checked_at"])
    else:
        approval = approvals[package["stage"]]
        if (approval.get("account_id") != aid or approval.get("recipient") != package["recipient"]
                or approval.get("content_sha256") != package["content_sha256"]
                or approval.get("attachments_sha256") != package["attachments_sha256"]
                or history is None and approval.get("other_stop_facts_checked") is not True):
            raise Blocked("individual_stage_review_unconfirmed")
        approval_time = datetime.fromisoformat(approval["checked_at"])
        if (approval_time > now
                or (history is None or package["stage"] == Queue.LEGAL_RED_TEAM)
                and approval_time < now - MAX_AGE):
            raise Blocked("operator_stop_facts_stale")
        if package["stage"] == Queue.LEGAL_RED_TEAM:
            try:
                valid_until = datetime.fromisoformat(approval["valid_until"])
            except (KeyError, TypeError, ValueError):
                raise Blocked("operator_stop_facts_stale") from None
            if valid_until.tzinfo is None or now > valid_until:
                raise Blocked("operator_stop_facts_stale")
    row = dict(row or {})
    old_facts = row.get("facts", {})
    def email_snapshot(live, queue):
        return dict(id=live["id"], account_id=aid, status=live["status"], date_sent=live["dateSent"],
                    send_at=live["sendAt"], journal_binding_verified=True, parent_type="Account",
                    original_verified=True, queue=queue, recipient_id=package["recipient_id"],
                    campaign_id=eid)

    current_history = history
    history = [email_snapshot(email, Queue.PROPOSAL)]
    if current_history is not None:
        history.extend(email_snapshot(record, queue) for record, queue in current_history)
    if guard and current_history is None:
        if guard["stage"] == Queue.FINAL_OFFER:
            from control_sales_dry_run import actual_send, page_rows

            saved = read(state / "second-touch-transfer.json").get(key_for(aid, eid, Queue.LEGAL_RED_TEAM), {})
            steps = saved.get("steps", {})
            second = emails.get(steps.get("email", {}).get("id"), {})
            attachment_ids = {step.get("id") for name, step in steps.items() if name.endswith("_email_attachment")}
            if (saved.get("status") != "DRAFT_VERIFIED" or second.get("status") != "Sent"
                    or second.get("id") != steps.get("email", {}).get("id")
                    or second.get("parentType") != "Account" or second.get("parentId") != aid
                    or str(second.get("to") or "").strip().casefold() != package["recipient"]
                    or second.get("from") != SENDER
                    or not attachment_ids or None in attachment_ids
                    or set(second.get("attachmentsIds") or ()) != attachment_ids):
                raise Blocked("second_touch_history_unconfirmed")
            confirmed_second = email_snapshot(second, Queue.LEGAL_RED_TEAM)
            from control_followup import sent_time
            from src.lexradar.contact_crm_adapter import OriginalEmail

            actual_send(OriginalEmail.from_snapshot(confirmed_second), sent_time(email["dateSent"]), now)
            if "email_pages" in row:
                selected_second = [item["id"] for item in page_rows(row["email_pages"])
                                   if item.get("queue") == Queue.LEGAL_RED_TEAM]
                if selected_second != [second["id"]]:
                    raise Blocked("second_touch_history_unconfirmed")
            history.append(confirmed_second)
        draft = emails.get(guard["draft_id"], {})
        if draft.get("status") != "Draft":
            raise Blocked("guard_draft_state_changed")
        history.append(email_snapshot(draft, Queue(guard["stage"])))
    def pages(items):
        return [dict(offset=offset, total=len(items), list=items[offset:offset + 200])
                for offset in range(0, len(items) or 1, 200)]
    current_tasks = []
    for task in tasks.values():
        marker = MARKER.match(task.get("description") or "")
        if (not marker or marker[1] != eid or not result_fields
                or task.get("accountId") not in (None, "", aid)):
            raise Blocked("review_task_history_changed")
        current_tasks.append(dict(id=task["id"], account_id=aid, proposal_email_id=eid,
            result_field=result_fields[-1], call_result=task.get("callResult"),
            c_call_result=task.get("cCallResult"), followup_active=task["status"] == "Not Started"))
    facts = dict(old_facts, selected_email_id=eid, organization_id=aid,
                 recipient_id=package["recipient_id"], recipient_email=package["recipient"],
                 checked_at=now, valid_until=(now + MAX_AGE if current_history is not None
                                             else min(now, approval_time) + MAX_AGE),
                 complete=True, schema_verified=True)
    if automatic:
        if old_facts.get("lawful_contact") is False:
            raise Blocked("lawful_contact_unconfirmed")
        facts.update(lawful_contact=True, permission_evidence=approval["permission_evidence"],
                     permission_stages=[Queue.LEGAL_RED_TEAM.value], valid_until=valid_until)
    if current_history is None:
        facts.update(delivery="no_known_dsn", dsn_bound=False)
    else:
        facts.setdefault("delivery", "no_known_dsn")
        facts.setdefault("dsn_bound", False)
    reviewed_business_facts = (approval.get("other_stop_facts_checked") is True
                               and now - MAX_AGE <= approval_time <= now)
    stop_deadline = approval_time + MAX_AGE if reviewed_business_facts else now
    if current_history is not None and old_facts.get("checked_at") and old_facts.get("valid_until"):
        from control_followup import sent_time

        observed, expires = (sent_time(old_facts[field]) for field in ("checked_at", "valid_until"))
        if now - MAX_AGE <= observed <= now <= expires:
            if not automatic or not approval.get("binding") or all(
                    type(old_facts.get(field)) is bool for field in (
                        "consent_withdrawn", "negotiating", "contracted", "prohibited", "hold",
                        "new_address_pending", "duplicate_network")):
                reviewed_business_facts = True
                stop_deadline = max(stop_deadline, min(expires, observed + MAX_AGE))
    if automatic and approval.get("binding"):
        if stop_deadline <= now:
            raise Blocked("operator_stop_facts_stale")
        facts["valid_until"] = min(facts["valid_until"], stop_deadline)
    for field in ("replied", "refused", "undeliverable", "local_followup_blocked", "consent_withdrawn",
                  "negotiating", "contracted", "prohibited", "hold", "new_address_pending",
                  "duplicate_organization", "duplicate_network", "duplicate_recipient"):
        facts.setdefault(field, False)
        if current_history is not None and field in {
            "consent_withdrawn", "negotiating", "contracted", "prohibited", "hold",
            "new_address_pending", "duplicate_network",
        } and not reviewed_business_facts and facts[field] is not True:
            facts[field] = None
    facts.setdefault("recipient_bound", True)
    facts.setdefault("history_reconciled", True)
    facts.setdefault("lawful_contact", None)
    facts.setdefault("permission_evidence", None)
    if automatic:
        row.pop("individual_admission", None)
    else:
        row["individual_admission"] = approvals
    row.update(facts=facts, materials=package["materials"],
               task_pages=pages(current_tasks), inbound_pages=row.get("inbound_pages", pages([])))
    if current_history is not None:
        row["email_pages"] = pages(history)
    else:
        row.setdefault("email_pages", pages(history))
    return row


def complete_preview(api, row, root, decision, binding, email, evidence, organization, *, state=None):
    materials = row["materials"]
    variables = materials["variables"]
    account = api.get("Account", evidence.organization_id)
    if (account.get("name") != variables["organization_name"]
            or host(account.get("website")) != host(variables["site_url"])
            or account.get("optOut") is True
            or any(account.get(field) != organization[field] for field in organization if field != "id")):
        raise Blocked("dossier_account_identity_unconfirmed")
    full = api.get("Email", email["id"])
    if (full.get("status") != "Sent" or full.get("sendAt")
            or any(full.get(field) != email.get(field) for field in
                   ("dateSent", "parentType", "parentId", "to", "attachmentsIds"))):
        raise Blocked("original_sent_email_changed")
    attachments = []
    for item in decision["attachments"]:
        if state is not None and item["role"] == "industry_review_pdf":
            revision, pdf = published_industry_review(row, state_dir=state)
            if (revision["id"] != item["revision"] or revision["sha256"] != item["sha256"]
                    or revision["industry"] != item["industry"] or revision["version"] != item["version"]):
                raise Blocked("industry_review_changed")
            code = revision["industry"]
            record = cache_material(state, root, code + "-" + revision["sha256"] + ".pdf", pdf, "pdf")
            filename = code + "-v" + revision["version"] + ".pdf"
        else:
            record = materials[item["role"]]
            artifact(root, record, "pdf")
            filename = Path(record["path"]).name
        attachments.append({**item, "path": record["path"], "filename": filename})
    if decision["attach_original"]:
        original = materials["sent_proposal"]
        verify_original_attachment(api, original, binding, full, account["id"])
        attachments[-1]["filename"] = (full.get("attachmentsNames") or {}).get(original["attachment_id"])
        if binding.get("proposal_filename") and attachments[-1]["filename"] != binding["proposal_filename"]:
            raise Blocked("original_attachment_filename_changed")
    filenames = [item["filename"] for item in attachments]
    if (any(not isinstance(name, str) or not name.lower().endswith(".pdf")
            or "/" in name or "\\" in name or any(ord(char) < 32 for char in name)
            for name in filenames) or len(set(filenames)) != len(filenames)):
        raise Blocked("attachment_filename_unverified")
    if decision["stage"] == Queue.FINAL_OFFER:
        from src.lexradar.contact_materials import render_template

        body = render_template(artifact(root, materials["final_offer_letter"], "template").decode(), variables)
        subject = "P0.7 [" + decision["key"] + "]"
    else:
        subject, body = cover_letter(
            APPROVED_COVER.read_bytes(), variables["organization_name"], variables["site_url"], filenames,
            phone=variables.get("contact_phone", ""), address=variables.get("contact_email", ""),
        )
    if len(subject) > 179 or any(ord(char) < 32 for char in subject):
        raise Blocked("letter_subject_invalid")
    package = dict(account_id=account["id"], email_id=email["id"], recipient=evidence.recipient_email,
                   organization=account["name"], subject=subject, body=body, attachments=attachments,
                   key=decision["key"], admission_basis=decision.get("admission_basis"),
                   permission=row.get("individual_admission") if decision.get("admission_basis")
                   else evidence.permission_evidence)
    if state is not None and decision["stage"] == Queue.FINAL_OFFER:
        package["coupon"] = materials["coupon"]
        package["coupon_recipient"] = dict(
            organization=variables["organization_name"], website=variables["site_url"],
            source_proposal=sent_time(email["dateSent"]).astimezone(MOSCOW).strftime("%d.%m.%Y"),
            contact_name=materials["coupon_contact_name"], contact_phone=variables.get("contact_phone", ""),
            contact_email=variables.get("contact_email") or SENDER,
        )
        validate_coupon_fields(package["coupon_recipient"], Coupon.model_validate(package["coupon"]))
        package["coupon_binding"] = digest(json.dumps(
            [package["coupon"], package["coupon_recipient"]], sort_keys=True, ensure_ascii=False,
        ).encode())
        package["body"] += "<p>" + COUPON_CONTRACT_TERMS + "</p>"
    token = digest(json.dumps(package, sort_keys=True, ensure_ascii=False).encode())
    package.pop("permission")
    return {**package, "token": token}


def coupon_price(value):
    return f"{value:,.2f}".replace(",", " ").replace(".", ",")


def validate_coupon_fields(recipient, coupon):
    for field in ("organization", "website", "source_proposal", "contact_name", "contact_email", "contact_phone"):
        value = recipient.get(field)
        if (not isinstance(value, str) or value.strip().casefold() in {"", "none", "null", "тестовый получатель"}
                or value.strip().lower().endswith((".invalid", "@example.com", "@example.org", "@example.net"))):
            raise Blocked("coupon_recipient_unconfirmed")
    if not ADDRESS.fullmatch(recipient["contact_email"]):
        raise Blocked("coupon_recipient_unconfirmed")
    if ((coupon.extended_original_price is None) != (coupon.extended_final_price is None)
            or coupon.original_price in (100, 200) or coupon.extended_original_price in (100, 200)):
        raise Blocked("coupon_terms_unconfirmed")


def dated_coupon(package, sent_at, directory):
    from jinja2 import Environment, StrictUndefined
    from playwright.sync_api import Error as RenderError
    from pypdf import PdfReader
    from src.lexradar.pdf_export import write_html_pdf

    coupon = Coupon.model_validate(package["coupon"])
    validate_coupon_fields(package["coupon_recipient"], coupon)
    template = COUPON_TEMPLATE.read_bytes()
    if digest(template) != COUPON_TEMPLATE_SHA256:
        raise Blocked("approved_coupon_template_mismatch")

    valid_through = coupon_expiry(sent_at).strftime("%d.%m.%Y")
    extended = coupon.extended_original_price
    final = coupon.extended_final_price
    html = Environment(undefined=StrictUndefined, autoescape=True).from_string(template.decode()).render(
        **package["coupon_recipient"], discount_percent=15, code=coupon.code[:12].upper(),
        valid_through=valid_through,
        basic_original_price=coupon_price(coupon.original_price), basic_price=coupon_price(coupon.final_price),
        basic_savings=coupon_price(coupon.discount_amount),
        extended_original_price=coupon_price(extended) if extended is not None else "",
        extended_price=coupon_price(final) if final is not None else "",
        extended_savings=coupon_price(extended - final) if extended is not None else "",
    )
    output = directory / "LexRadar-Coupon.pdf"
    try:
        write_html_pdf(html, output, proposal_print_style=False)
    except RenderError:
        raise Blocked("chromium_render_unavailable") from None
    pages = PdfReader(output).pages
    if len(pages) != 1 or valid_through not in pages[0].extract_text():
        raise Blocked("coupon_pdf_date_unverified")
    content = material_bytes(directory, output.name, "pdf")
    return dict(role="coupon_pdf", version="1.2", filename=output.name, sha256=digest(content),
                send_date=sent_at.astimezone(MOSCOW).date().isoformat()), content


def cache_dated_coupon(package, sent_at, state, root):
    with TemporaryDirectory(prefix="lexradar-coupon-") as directory:
        item, data = dated_coupon(package, sent_at, Path(directory))
    item.update(cache_material(state, root, item["sha256"] + ".pdf", data, "pdf"))
    return item


def reconcile(api, state, batch, root, journals, *, live=False, attestation=None, crm_only=False, schedule=False,
              guard=None, inbound_config=None, pending_draft=None, selected=None):
    from control_sales_live_read import diagnose

    started, requests = monotonic(), getattr(api, "request_count", 0)
    last_output, processed, total = started - 2, 0, None

    def progress(done, size, *, final=False):
        nonlocal last_output, processed, total
        processed, total = done, size
        current = monotonic()
        stats = {"processed": done, "total": size,
                 "crm_requests": getattr(api, "request_count", 0) - requests,
                 "elapsed_seconds": round(current - started, 2)}
        if live and (final or current - last_output >= 2):
            last_output = current
            print(f"Предпросмотр · клиентов {done}/{size if size is not None else '…'} · "
                  f"запросов CRM {stats['crm_requests']} · {stats['elapsed_seconds']:.2f} с",
                  file=sys.stderr, flush=True)
        return stats

    progress(0, None)
    try:
        bindings, warnings = control_bindings(state, journals, proposal_identity=live)
        scratch_dir = nullcontext(state) if crm_only else TemporaryDirectory(prefix="lexradar-second-touch-")
        with scratch_dir as scratch:
            health = live_observations(api) if live else read(state / "mail-health.json")
            report = diagnose(api, bindings, warnings, state, batch, root, Path(scratch),
                              lambda *_: None, autonomous=True, second_preview=True,
                              mail=health, live_review=live, attestation=attestation,
                              progress=progress if live else None, crm_only=crm_only, schedule=schedule,
                              guard=guard, inbound_config=inbound_config, pending_draft=pending_draft, selected=selected)
    finally:
        stats = progress(processed, total, final=True)
    if crm_only:
        report["inbound_reconciliation"]["mail_health"] = health
    return {"checked_at": report["as_of_moscow"], "root": str(root), "rows": report["decisions"],
            "operator_actions": report["operator_actions"],
            "inbound_reconciliation": report["inbound_reconciliation"],
            "primary_scope_verified": report["primary_scope_verified"],
            "primary_scope_issues": report["primary_scope_issues"],
            "binding_warnings": report["binding_warnings"],
            "technical_admission": report["technical_admission"], "progress": stats,
            **({"occupied": report["occupied"], "repeat_occupied": report["repeat_occupied"]} if schedule else {})}


def repeat_enabled(state):
    return read(state / REPEAT_CONTROL).get("enabled") is True


def set_repeat_enabled(state, enabled):
    import fcntl

    with (state / "second-touch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        save(state / REPEAT_CONTROL, {"enabled": enabled})


def scheduled_repeat_decision(api, state, evidence, journals, email_id, slot, modified_at, *,
                              enabled=False, simulation=False, coupon_writer=None):
    """Return one decision to the scheduled job. Only that job consumes sendAt."""
    import fcntl
    from control_sales_dry_run import key_for

    with (state / "second-touch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = state / "second-touch-transfer.json"
        matches = [(key, entry) for key, entry in repeat_transfers(state, api.base_url, required=True).items()
                   if entry["steps"]["email"]["id"] == email_id]
        if not matches:
            return "FIRST"
        if len(matches) != 1:
            return "HOLD"
        enabled = enabled and repeat_enabled(state)
        key, entry = matches[0]
        draft = api.get("Email", email_id)
        if (not repeat_draft_matches(entry, draft) or draft.get("sendAt") != slot
                or draft.get("modifiedAt") != modified_at):
            return "HOLD"
        previous = entry.get("dispatch")
        if previous:
            return ("CANCEL" if not simulation and previous["decision"] == "CANCEL"
                    and previous["slot"] == slot else "HOLD")
        bindings, _ = control_bindings(state, journals, proposal_identity=True)
        candidates = [(original, stage) for original in bindings
                      for stage in (Queue.LEGAL_RED_TEAM, Queue.FINAL_OFFER)
                      if key == key_for(draft["parentId"], original, stage)]
        if len(candidates) != 1 or sent_time(slot) > datetime.now(UTC):
            return "HOLD"
        original, stage = candidates[0]
        guard = dict(phase="claim", original_email_id=original, draft_id=email_id, stage=stage,
                     slot=sent_time(slot), draft_sha256=draft_hash(draft))
        batch, root = load_reconciliation_bundle(evidence, optional=True), evidence.resolve().parent
        report = reconcile(api, state, batch, root, journals, live=True, crm_only=True, guard=guard)
        rows = [row for row in report["rows"] if row["email_id"] == original]
        if len(rows) != 1 or api.get("Email", email_id) != draft:
            return "HOLD"
        row = rows[0]
        if row.get("cancel_preview") == {"email_id": email_id, "send_at": slot}:
            decision = "CANCEL"
        elif (enabled and row["status"] == "READY" and report["primary_scope_verified"]
              and guard["slot"] in repeat_slots(guard["slot"] - timedelta(seconds=1),
                                               load_settings(state / "mailing-settings.json"), stage)):
            decision = "CLAIM"
        else:
            return "HOLD"
        if simulation:
            return "HOLD"
        history = read(path)
        if decision == "CLAIM":
            from control_mail_health import timestamp

            deadline = timestamp(row.get("evidence_valid_until"))
            if not deadline or datetime.now(UTC) >= deadline:
                return "HOLD"
        if decision == "CLAIM" and stage == Queue.FINAL_OFFER:
            now = datetime.now(UTC)
            local = now.astimezone(MOSCOW)
            if (coupon_writer is None or not entry.get("coupon_artifact")
                    or local.date() != (local + timedelta(minutes=5)).date()
                    or now >= sent_time(row["evidence_valid_until"])):
                return "HOLD"
            coupon = entry["coupon_artifact"]
            finalized_at = sent_time(coupon["finalized_at"]) if coupon.get("finalized_at") else None
            if (coupon["send_date"] != local.date().isoformat()
                    or finalized_at is None or not now - timedelta(minutes=5) <= finalized_at <= now):
                writer = coupon_writer()
                if writer.base_url != api.base_url:
                    return "HOLD"
                refresh_coupon(writer, api, path, history, row["coupon_package"], root, draft, now)
                # The sender must reread the refreshed Email and present its new snapshot.
                return "HOLD"
        history[key]["dispatch"] = dict(decision=decision, slot=slot, stage=stage,
                                        recorded_at=datetime.now(UTC).isoformat())
        save(path, history)
        return decision



def repeat_slots(now, settings, stage):
    """Two working dates with usable future slots, on the phase of this touch."""
    phase = {Queue.LEGAL_RED_TEAM: 5, Queue.FINAL_OFFER: 10}[stage]
    start, end = (int(settings[key][:2]) * 60 + int(settings[key][3:])
                  for key in ("start_time", "end_time"))
    start, end = max(start, 9 * 60), min(end, 18 * 60)
    weekdays = set(settings["weekdays"]) & set(range(1, 7))
    if not weekdays or start >= end:
        return
    first = start + (phase - start) % 15
    if first >= end:
        return
    date = now.astimezone(MOSCOW).date()
    remaining = 2
    while remaining:
        if date.isoweekday() in weekdays:
            midnight = datetime.combine(date, datetime.min.time(), MOSCOW)
            slots = [midnight + timedelta(minutes=minute) for minute in range(first, end, 15)]
            future = [slot for slot in slots if slot > now]
            if future:
                yield from future
                remaining -= 1
        date += timedelta(days=1)


def simulate_schedule(report, previous, settings, now):
    assignments = {key: dict(row) for key, row in previous.get("assignments", {}).items()}
    occupied = {sent_time(slot) for slot in report["occupied"]}
    seen = {sent_time(slot) for slot in previous.get("observed_slots", []) if sent_time(slot) > now}
    seen.update(slot for slot in occupied if slot > now)
    stages = (Queue.LEGAL_RED_TEAM, Queue.FINAL_OFFER)
    repeat_seen = {(row["stage"], sent_time(row["slot"]))
                   for row in [*previous.get("repeat_occupied", []), *report.get("repeat_occupied", [])]
                   if sent_time(row["slot"]) > now}
    repeat_used = repeat_seen | {(row["stage"], sent_time(row["slot"])) for row in assignments.values()}
    blocked_slots = seen | {slot for _, slot in repeat_used}
    available = {}
    for stage in stages:
        tail = max((slot for owner, slot in repeat_used if owner == stage), default=now)
        available[stage] = iter([slot for slot in repeat_slots(now, settings, stage)
                                 if slot > tail and slot not in blocked_slots])

    actions = []
    observed_ids = {row["email_id"] for row in report["rows"]}
    for assignment in assignments.values():
        if assignment["email_id"] not in observed_ids and assignment["status"] != "CANCELLED":
            assignment["status"] = "HOLD"
    claimed_accounts = {(row["stage"], row["account_id"]) for row in assignments.values()}
    claimed_recipients = {(row["stage"], row["recipient_sha256"]) for row in assignments.values()}
    for row in sorted(report["rows"], key=lambda row: row["email_id"]):
        eid = row["email_id"]
        saved = [(assignment, stage) for stage in stages
                 if (assignment := assignments.get(f"{eid}:{stage}"))]
        for assignment, stage in saved:
            slot = sent_time(assignment["slot"])
            if row["business_state"] == "STOP" and slot > now:
                assignment["status"] = "CANCELLED"
            elif assignment["status"] != "CANCELLED":
                if slot <= now:
                    assignment["status"] = "ELAPSED"
                elif (row["status"] != "READY" or row.get("schedule_blocker") or row.get("stage") != stage
                      or not report["primary_scope_verified"] or sent_time(row["evidence_valid_until"]) < now):
                    assignment["status"] = "HOLD"
                elif slot in occupied or assignment["token"] != row["token"]:
                    assignment["status"] = "HOLD"
                else:
                    assignment["status"] = "PLAN"
        if row.get("cancel_preview"):
            actions.append({"action": "cancel_crm_draft", **row["cancel_preview"]})
        if row.get("schedule_blocker"):
            actions.append(dict(email_id=eid, action="schedule_hold", reason=row["schedule_blocker"],
                                stage=row["stage"]))
            continue
        if row["status"] != "READY" or not report["primary_scope_verified"]:
            continue
        if sent_time(row["evidence_valid_until"]) < now:
            continue
        stage = row["stage"]
        key = f"{eid}:{stage}"
        if key in assignments:
            continue
        account = (stage, row["account_id"])
        recipient = (stage, digest(row["recipient"].encode()))
        if account in claimed_accounts or recipient in claimed_recipients:
            actions.append(dict(email_id=eid, action="duplicate_simulated_contact", stage=stage))
            continue
        slot = next(available[stage], None)
        if slot is None:
            actions.append(dict(email_id=eid, action="wait_for_slot", stage=stage))
            continue
        if stage == Queue.LEGAL_RED_TEAM and row["attach_original"] != (
                calendar_age(sent_time(row["original_sent_at"]), slot) >= 15):
            actions.append(dict(email_id=eid, action="recheck_original_attachment", stage=stage))
            # The next candidate may already have the correct attachment set.
            available[stage] = chain((slot,), available[stage])
            continue
        assignments[key] = dict(email_id=eid, account_id=row["account_id"], stage=stage,
                                slot=slot.isoformat(), token=row["token"], status="PLAN",
                                recipient_sha256=recipient[1])
        claimed_accounts.add(account)
        claimed_recipients.add(recipient)
    return dict(assignments=assignments, observed_slots=sorted(slot.isoformat() for slot in seen),
                repeat_occupied=[dict(stage=stage, slot=slot.isoformat()) for stage, slot in sorted(repeat_seen)],
                actions=actions)


def schedule_cycle(api, state, evidence, journals, *, periodic=False, inbound_config=None,
                   execute_simulation=False):
    """Reuse the CRM-only preview, with all schedule and cancellation effects simulated."""
    import fcntl

    with (state / "second-touch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = state / SCHEDULE_REPORT
        previous = json.loads(path.read_text()) if path.exists() else {}
        if previous and (previous["crm_url"] != api.base_url or not isinstance(previous["assignments"], dict)):
            raise Blocked("schedule_report_scope_mismatch")
        batch = load_reconciliation_bundle(evidence, optional=True)
        root = evidence.resolve().parent
        report = reconcile(api, state, batch, root, journals, live=True, crm_only=True, schedule=True,
                           inbound_config=inbound_config)
        report["repeat_occupied"].extend(
            intent for entry in repeat_transfers(state, api.base_url).values()
            if (intent := entry.get("dispatch") or entry.get("schedule_intent"))
        )
        for row in report["rows"]:
            cancellation = row.get("cancel_preview")
            if cancellation:
                latest = api.get("Email", cancellation["email_id"])
                if (latest.get("id") != cancellation["email_id"] or latest.get("status") != "Draft"
                        or latest.get("sendAt") != cancellation["send_at"]
                        or latest.get("parentType") != "Account" or latest.get("parentId") != row["account_id"]
                        or latest.get("from") != SENDER):
                    row.pop("cancel_preview")
        settings = load_settings(state / "mailing-settings.json")
        now = datetime.now(UTC)
        result = simulate_schedule(report, previous, settings, now)
        used = [*result["repeat_occupied"], *result["assignments"].values()]
        occupied = {sent_time(slot) for slot in result["observed_slots"]}
        result["slots"] = {}
        for stage in (Queue.LEGAL_RED_TEAM, Queue.FINAL_OFFER):
            tail = max((sent_time(row["slot"]) for row in used if row["stage"] == stage), default=now)
            result["slots"][stage] = [slot.isoformat() for slot in repeat_slots(now, settings, stage)
                                      if slot > tail and slot not in occupied]
        result["next_check_at"] = (now + timedelta(seconds=SCHEDULE_INTERVAL)).isoformat() if periodic else None
        result.update(crm_url=api.base_url, checked_at=report["checked_at"], simulation=True,
                      crm_writes=0, emails_sent=0, primary_scope_verified=report["primary_scope_verified"],
                      primary_scope_issues=report["primary_scope_issues"], binding_warnings=report["binding_warnings"],
                      decisions=[{key: row[key] for key in ("email_id", "status", "reason",
                                                           "business_state", "last_sent")}
                                 for row in report["rows"]])
        rows = {row["email_id"]: row for row in report["rows"]}
        if execute_simulation:
            for plan_key, assignment in result["assignments"].items():
                third = assignment["stage"] == Queue.FINAL_OFFER
                if assignment["status"] != "PLAN" or (assignment.get("execution") == "SIMULATED"
                        and (not third or assignment.get("simulated_slot") == assignment["slot"])):
                    continue
                try:
                    assign_repeat(api, api, state, evidence, journals, plan_key,
                                  simulation=(assignment, rows[assignment["email_id"]]))
                except (Blocked, Hold, OSError, ValueError, TypeError, KeyError) as exc:
                    assignment["execution"] = "HOLD"
                    result["actions"].append(dict(
                        email_id=assignment["email_id"], stage=assignment["stage"], action="assignment_hold",
                        reason=str(exc) if isinstance(exc, Blocked) else "simulation_unavailable",
                    ))
                else:
                    assignment["execution"] = "SIMULATED"
                    if third:
                        assignment["simulated_slot"] = assignment["slot"]
        for package in report["technical_admission"]:
            eid = package["email_id"]
            row = rows[eid]
            missing = package.get("missing_attachments", [])
            if (not missing or row["business_state"] == "STOP"
                    or row["reason"] in {"repeat_email_exists", "before_five_calendar_days"}
                    or row["status"] in {"READY", "COMPLETED"}):
                continue
            action = dict(email_id=eid, action="prepare_materials", stage=package["stage"], missing=missing)
            result["actions"].append(action)
            action["status"] = "awaiting_materials_or_review"
            if "coupon_pdf" in missing:
                action["coupon_expiry_basis"] = "actual_third_send"
        save(path, result)
        save(state / CRM_REPORT, report)
        return result


def assign_repeat(api, preview_api, state, evidence, journals, plan_key, *, enabled=False, simulation=None):
    """Execute a verified plan in local simulation or under the live write locks."""
    import fcntl

    from control_mailing import Mailing
    from control_sales_dry_run import key_for

    if simulation is not None:
        # The scheduler holds second-touch.lock and supplies the current GET-only snapshot.
        assignment, package = simulation
        slot = sent_time(assignment["slot"])
        if (assignment["status"] != "PLAN" or package["status"] != "READY"
                or package.get("schedule_blocker") or assignment["token"] != package["token"]
                or assignment["stage"] != package["stage"]
                or not datetime.now(UTC) < min(slot, sent_time(package["evidence_valid_until"]))):
            raise Blocked("repeat_assignment_unconfirmed")
        key = key_for(assignment["account_id"], assignment["email_id"], assignment["stage"])
        history_path = state / "second-touch-transfer.json"
        history = json.loads(history_path.read_text()) if history_path.exists() else {}
        if not isinstance(history, dict) or key != package["key"] or key in history:
            raise Blocked("existing_repeat_transfer_requires_reconciliation")
        return simulate_technical_transfer(evidence.resolve().parent, package, slot=slot)

    if not enabled or api.base_url != preview_api.base_url:
        raise Blocked("repeat_writer_disabled")
    mailing = Mailing(state)
    with ((state / "second-touch.lock").open("a") as lock, mailing.locked(),
          (mailing.legacy / ".mailer.lock").open("r") as legacy_lock):
        for handle in (lock, legacy_lock):
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not repeat_enabled(state):
            raise Blocked("repeat_writer_disabled")
        history_path = state / "second-touch-transfer.json"
        history = json.loads(history_path.read_text()) if history_path.exists() else {}
        schedule = json.loads((state / SCHEDULE_REPORT).read_text())
        assignment = schedule["assignments"][plan_key]
        slot = sent_time(assignment["slot"])
        eid, stage = assignment["email_id"], assignment["stage"]
        key = key_for(assignment["account_id"], eid, stage)
        target = {"url": api.base_url, "journals": [str(path) for path in journals]}
        if (schedule["crm_url"] != api.base_url or assignment["status"] != "PLAN"
                or slot <= datetime.now(UTC) or stage not in (Queue.LEGAL_RED_TEAM, Queue.FINAL_OFFER)):
            raise Blocked("repeat_assignment_unconfirmed")
        entry = history.get(key, {})
        if entry and (entry["target"] != target or entry["token"] != assignment["token"]):
            raise Blocked("saved_transfer_package_changed")
        if entry.get("dispatch"):
            raise Blocked("repeat_slot_intent_requires_reconciliation")
        if intent := entry.get("schedule_intent"):
            draft_id = entry["steps"]["email"]["id"]
            draft = preview_api.get("Email", draft_id)
            if (repeat_draft_matches(entry, draft) and draft.get("sendAt") == intent["slot"]
                    and sent_time(intent["slot"]) == slot and intent["stage"] == stage
                    and draft_hash(draft) == intent.get("draft_sha256")):
                return draft_id
            raise Blocked("repeat_slot_intent_requires_reconciliation")
        root = evidence.resolve().parent

        def check(**kwargs):
            batch = load_reconciliation_bundle(evidence, optional=True)
            report = reconcile(preview_api, state, batch, root, journals, live=True, crm_only=True, **kwargs)
            rows = [row for row in report["rows"] if row["email_id"] == eid and row["status"] == "READY"]
            if len(rows) != 1 or not report["primary_scope_verified"] or rows[0]["stage"] != stage:
                raise Blocked("selected_package_changed_or_held")
            return rows[0], report

        def recheck():
            package, report = check(schedule=True)
            current = simulate_schedule(report, schedule, mailing.load_settings(), datetime.now(UTC))
            if (package["key"] != key or package["token"] != assignment["token"]
                    or current["assignments"].get(plan_key) != assignment
                    or slot not in repeat_slots(datetime.now(UTC), mailing.load_settings(), stage)
                    or (stage == Queue.LEGAL_RED_TEAM and package["attach_original"] != (
                        calendar_age(sent_time(package["original_sent_at"]), slot) >= 15))):
                raise Blocked("repeat_slot_changed")
            return package

        draft_id = entry.get("steps", {}).get("email", {}).get("id")
        if draft_id is None:
            package = recheck()
            entry = history.setdefault(key, dict(token=package["token"], steps={}, target=target,
                                                  publish_date=datetime.now(MOSCOW).date().isoformat()))
            package.update(publish_date=entry["publish_date"], coupon_send_at=slot)
            draft_id = transfer(api, history_path, history, package, root, recheck)
            entry["status"] = "DRAFT_VERIFIED"
            save(history_path, history)
        draft = preview_api.get("Email", draft_id)
        if (not repeat_draft_matches(entry, draft) or not str(draft.get("body")).startswith(REPEAT_DRAFT_MARKER)
                or draft.get("sendAt")):
            raise Blocked("repeat_draft_state_changed")
        check(guard=dict(phase="slot", original_email_id=eid, draft_id=draft_id,
                         stage=stage, slot=slot, draft_sha256=draft_hash(draft)))
        if preview_api.get("Email", draft_id) != draft or slot <= datetime.now(UTC):
            raise Blocked("repeat_draft_changed_before_assignment")
        utc_slot = slot.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")
        entry["schedule_intent"] = dict(slot=utc_slot, stage=stage, draft_sha256=draft_hash(draft))
        save(history_path, history)
        confirm_repeat_slot(api, preview_api, draft, utc_slot)
        return draft_id


def confirm_repeat_slot(api, preview_api, draft, utc_slot):
    route = "Email/" + draft["id"]
    api.request("PUT", route, {"sendAt": utc_slot})
    latest = preview_api.get("Email", draft["id"])
    if latest.get("sendAt") != utc_slot or draft_hash(latest) != draft_hash(draft):
        raise Blocked("repeat_slot_unconfirmed")


def refresh_live_preview(state, evidence=None):
    """Refresh the same operator report from the existing periodic worker."""
    import fcntl

    from control_inbound import CONFIG, read_config

    with (state / "second-touch.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        try:
            config = read_config(state / CONFIG)
            evidence = evidence or state / OPERATOR_EVIDENCE
            batch = load_reconciliation_bundle(evidence, optional=True)
            api = DraftAPI(base_url=config["crm_url"])
            root = evidence.resolve().parent
            report = reconcile(api, state, batch, root, JOURNALS, live=True)
            packages = report.pop("technical_admission")
            target = {"url": api.base_url, "journals": [str(path.resolve()) for path in JOURNALS]}
            save(state / ADMISSION_REPORT,
                 {"checked_at": report["checked_at"], "rows": packages, "root": str(root), "target": target})
            save(state / REPORT, {**report, "target": target, "live_inbound": True})
        except (Blocked, Hold, OSError, ValueError, TypeError, KeyError, AttributeError):
            previous = read(state / REPORT)
            save(state / REPORT, {**previous, "live_inbound": True, "refresh_failed": True})

def render_pdf(batch, root, email_id, output):
    matches = [row for row in batch["rows"] if row["facts"]["selected_email_id"] == email_id]
    if len(matches) != 1:
        raise Blocked("ambiguous_review_row")
    html = reviewed_stress_html(root, matches[0]["materials"], batch["approvals"], datetime.now(UTC))
    return render_reviewed_pdf(html, output)


def render_reviewed_pdf(html, output):
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    from src.lexradar.pdf_export import write_html_pdf

    try:
        from playwright.sync_api import Error as RenderError
    except ImportError:
        raise Blocked("chromium_render_unavailable") from None
    try:
        write_html_pdf(html, output, proposal_print_style=False, stress_test=True)
    except RenderError:
        raise Blocked("chromium_render_unavailable") from None
    try:
        with output.open("rb") as stream:
            if not any(page.extract_text().strip() for page in PdfReader(stream, strict=True).pages):
                raise PdfReadError("Generated PDF has no readable text")
    except PdfReadError:
        raise Blocked("html_pdf_render_failed") from None
    return dict(status="REVIEWED", renderer="chromium", render_ok=True, blockers=[],
                template_sha256=digest(APPROVED_TEMPLATE.read_bytes()),
                html_sha256=digest(html.encode()), artifact_sha256=digest(output.read_bytes()))


def render_prepared(state, email_id, *, row=None):
    if row is None:
        preview = read(state / ADMISSION_REPORT)
        matches = [row for row in preview.get("rows", ()) if row.get("email_id") == email_id and "materials" in row]
        if len(matches) != 1 or not ID.fullmatch(email_id):
            raise Blocked("individual_package_missing_or_incomplete")
        row = matches[0]
        root = Path(preview["root"])
    else:
        root = state
    materials = row["materials"]
    if (row.get("dossier_status") != "matched"
            or materials.get("complaint_basis") != INHERITED_COMPLAINT_VERSION):
        raise Blocked("saved_dossier_unverified")
    sent = datetime.fromisoformat(materials["variables"]["proposal_sent_date"]).date()
    if (datetime.now(MOSCOW).date() - sent).days < 5:
        raise Blocked("before_five_calendar_days")
    html = inherited_complaint_html(root, materials)
    inputs_sha = render_inputs(materials)
    saved = read(state / RENDERED)
    previous = saved.get(email_id, {})
    if (previous.get("root") == str(root) and previous.get("inputs_sha256") == inputs_sha
            and previous.get("legal_validation", {}).get("status") == "INHERITED"
            and previous.get("legal_validation", {}).get("html_sha256") == digest(html.encode())):
        record = previous["stress_test_pdf"]
        artifact(root, record, "pdf")
        return dict(status="RENDERED", output=str(root / record["path"]))
    directory = state / "inbound-admission-artifacts"
    directory.mkdir(mode=0o700, exist_ok=True)
    with TemporaryDirectory(dir=directory) as temporary:
        path = Path(temporary) / "scenario.pdf"
        result = render_reviewed_pdf(html, path)
        data = path.read_bytes()
    record = cache_material(state, root, email_id + "-" + digest(data) + ".pdf", data, "pdf")
    result.update(status="INHERITED", template_sha256=COMPLAINT_TEMPLATE_SHA256)
    encoded = json.dumps(result, sort_keys=True).encode()
    saved[email_id] = dict(
        root=str(root), inputs_sha256=inputs_sha, legal_validation=result,
        stress_test_pdf=dict(record, version=INHERITED_COMPLAINT_VERSION),
        html=cache_material(state, root, result["html_sha256"] + ".html", html.encode(), "template"),
        validation=cache_material(state, root, digest(encoded) + ".json", encoded, "template"),
    )
    save(state / RENDERED, saved)
    return dict(status="RENDERED", output=str(root / record["path"]))


def transfer_repeat_attachment(api, exporter, path, state, entry, item, root, account_id,
                               document_name, publish_date):
    steps = entry["steps"]
    role, sha, name = item["role"], item["sha256"], item["filename"]
    content = artifact(root, item, "pdf")
    uploaded = exporter.ensure(entry, role + "_file", "Attachment", {
        "name": name, "type": "application/pdf", "role": "Attachment", "relatedType": "Document",
        "field": "file", "file": "data:application/pdf;base64," + base64.b64encode(content).decode(),
    })["id"]
    document = exporter.ensure(entry, role, "Document", {
        "name": document_name, "fileId": uploaded, "accountsIds": [account_id],
        "publishDate": publish_date,
    })
    if (document.get("fileName") != name
            or not document_account_verified(api, document["id"], account_id)
            or digest(api.file(uploaded)) != sha):
        raise Blocked("crm_document_binding_unconfirmed")
    copy_step = role + "_email_attachment"
    if copy_step not in steps:
        steps[copy_step] = {"pending": True}
        save(path, state)
        result = api.request("POST", "Document/action/getAttachmentList",
                             {"id": document["id"], "field": "attachments", "parentType": "Email"})
        copies = result.get("list") if isinstance(result, dict) else result
        if (not isinstance(copies, list) or len(copies) != 1
                or copies[0].get("sourceId") != uploaded or copies[0].get("name") != name
                or copies[0].get("id") == uploaded):
            raise Blocked("crm_attachment_binding_unconfirmed")
        copy_id = copies[0].get("id")
        if digest(api.file(copy_id)) != sha:
            raise Blocked("crm_attachment_sha256_mismatch")
        steps[copy_step] = {"id": copy_id}
        save(path, state)
    file_id = steps[copy_step].get("id")
    if not file_id or digest(api.file(file_id)) != sha:
        raise Blocked("crm_attachment_copy_unconfirmed")
    return file_id


def refresh_coupon(api, preview_api, path, state, package, root, draft, now):
    entry = state[package["key"]]
    pending = entry.get("coupon_refresh")
    if pending and pending.get("put_intent"):
        raise Blocked("coupon_refresh_requires_reconciliation")
    date = now.astimezone(MOSCOW).date().isoformat()
    if not pending or pending["item"]["send_date"] != date:
        if pending:
            raise Blocked("coupon_refresh_requires_reconciliation")
        item = cache_dated_coupon(package, now, root, root)
        pending = entry["coupon_refresh"] = dict(item=item, started_at=now.isoformat(), steps={})
        save(path, state)
    item = pending["item"]
    exporter = Exporter(api, path, state, check_schema(api))
    file_id = transfer_repeat_attachment(
        api, exporter, path, state, pending, item, root, draft["parentId"],
        package["key"] + "-coupon-" + pending["started_at"], date,
    )
    old_id = entry["steps"]["coupon_pdf_email_attachment"]["id"]
    files = [file_id if aid == old_id else aid for aid in draft["attachmentsIds"]]
    if (files.count(file_id) != 1 or old_id not in draft["attachmentsIds"]
            or preview_api.get("Email", draft["id"]) != draft):
        raise Blocked("coupon_refresh_draft_changed")
    pending["put_intent"] = True
    save(path, state)
    api.request("PUT", "Email/" + draft["id"], {"attachmentsIds": files})
    latest = preview_api.get("Email", draft["id"])
    restored = {**latest, "attachmentsIds": draft["attachmentsIds"],
                "attachmentsNames": draft["attachmentsNames"]}
    if (latest.get("sendAt") != draft["sendAt"] or draft_hash(restored) != draft_hash(draft)
            or len(latest.get("attachmentsIds") or ()) != len(files)
            or set(latest.get("attachmentsIds") or ()) != set(files)
            or (latest.get("attachmentsNames") or {}).get(file_id) != item["filename"]
            or digest(preview_api.file(file_id)) != item["sha256"]):
        raise Blocked("coupon_refresh_attachment_unconfirmed")
    entry["steps"].update(pending["steps"])
    entry["coupon_artifact"] = {**item, "finalized_at": now.isoformat()}
    del entry["coupon_refresh"]
    save(path, state)


def transfer(api, path, state, package, root, recheck):
    """Reuse the verified export steps. A saved intent stops uncertain POST retries."""
    if package.get("preparation_only"):
        from src.lexradar.contact_crm_adapter import FakeCRM

        if not isinstance(api, FakeCRM):
            raise Blocked("technical_draft_simulation_only")
    key = package["key"]
    entry = state.setdefault(key, {"token": package["token"], "steps": {}})
    if entry["token"] != package["token"]:
        raise Blocked("saved_transfer_package_changed")
    if package.get("preparation_only"):
        entry["material_metadata"] = {
            field: package[field] for field in ("account_id", "email_id", "dossier",
                                                "validation", "validation_sha256", "legal_status")
        }
    exporter = Exporter(api, path, state, check_schema(api))
    account_id = package["account_id"]
    expected = dict(name=package["subject"], body=REPEAT_DRAFT_MARKER + package["body"], isHtml=True, status="Draft",
                    to=package["recipient"], parentId=account_id, parentType="Account", **{"from": SENDER})
    steps = entry["steps"]
    if "email" not in steps:
        if api.find("Email", "name", expected["name"]):
            raise Blocked("existing_subject_requires_reconciliation")
        entry["presentation_version"] = 2
    save(path, state)
    attachments = package["attachments"]
    if "coupon" in package:
        if "coupon_artifact" not in entry:
            entry["coupon_artifact"] = cache_dated_coupon(package, package["coupon_send_at"], root, root)
            entry["coupon_binding"] = package["coupon_binding"]
            save(path, state)
        attachments = [*attachments, entry["coupon_artifact"]]
    files = []
    for item in attachments:
        files.append(transfer_repeat_attachment(
            api, exporter, path, state, entry, item, root, account_id,
            key + "-" + item["role"], package["publish_date"],
        ))
    if len(set(files)) != len(files):
        raise Blocked("duplicate_crm_attachment")
    recheck()
    if datetime.now(UTC) > datetime.fromisoformat(package["evidence_valid_until"]):
        raise Blocked("review_expired_during_transfer")
    draft = exporter.ensure(entry, "email", "Email", expected)
    email_id = draft["id"]

    def verify(record):
        exporter.verify_email(record, expected)
        if (not {"dateSent", "sendAt", "attachmentsIds"} <= record.keys() or record["dateSent"]
                or package.get("preparation_only") and record["sendAt"]):
            raise Blocked("crm_unscheduled_draft_unconfirmed")

    draft = api.get("Email", email_id)
    verify(draft)
    if draft["attachmentsIds"] == []:
        api.request("PUT", "Email/" + email_id, {"attachmentsIds": files})
    draft = api.get("Email", email_id)
    verify(draft)
    by_id = dict(zip(files, attachments))
    if (len(draft["attachmentsIds"]) != len(files) or set(draft["attachmentsIds"]) != set(files)
            or any((draft.get("attachmentsNames") or {}).get(fid) != item["filename"]
                   or digest(api.file(fid)) != item["sha256"] for fid, item in by_id.items())):
        raise Blocked("crm_attachments_unconfirmed")
    if entry.get("target", {}).get("manual_draft"):
        entry["verified_draft_sha256"] = draft_hash(draft)
        entry["verified_files"] = {fid: item["sha256"] for fid, item in by_id.items()}
    return email_id


def draft_target():
    origin = os.environ.get("LEXRADAR_SCHEDULED_REPEAT_CRM_ORIGIN")
    return https_crm_url(origin) if origin else PUBLIC_API_URL


def draft_history(path):
    try:
        history = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    if not isinstance(history, dict):
        raise Blocked("repeat_transfer_history_invalid")
    return history


def second_draft_status(state, email_id):
    from control_sales_dry_run import key_for

    report = read(state / CRM_REPORT)
    if report.get("root") != str(state):
        raise Blocked("crm_preview_stale")
    rows = [row for row in report.get("rows", []) if row["email_id"] == email_id]
    if len(rows) != 1:
        raise Blocked("selected_package_not_previewed")
    row = rows[0]
    key = key_for(row["account_id"], email_id, Queue.LEGAL_RED_TEAM)
    entry = draft_history(state / "second-touch-transfer.json").get(key, {})
    return report, row, key, entry


def verified_draft_id(entry, origin):
    identifier = entry.get("steps", {}).get("email", {}).get("id")
    if (entry.get("status") == "DRAFT_VERIFIED" and entry.get("target", {}).get("url") == origin
            and isinstance(identifier, str) and ID.fullmatch(identifier)):
        return identifier
    return None


def create_second_draft(state, email_id, token):
    """Create one unscheduled Draft from a fresh, approved CRM-only package."""
    import fcntl

    from control_mail_health import timestamp
    from control_mailing import Mailing

    path = state / "second-touch-transfer.json"
    mailing = Mailing(state)
    with ((state / "second-touch.lock").open("a") as lock, mailing.locked()):
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        report, row, key, entry = second_draft_status(state, email_id)
        origin = draft_target()
        if identifier := verified_draft_id(entry, origin):
            reader = RepeatPreviewAPI(origin)
            draft = reader.get("Email", identifier)
            files = entry.get("verified_files", {})
            if (not repeat_draft_matches(entry, draft) or draft.get("parentId") != row["account_id"]
                    or draft.get("to") != row["recipient"] or entry["token"] != token
                    or draft.get("sendAt") or draft.get("cc") or draft.get("bcc")
                    or draft_hash(draft) != entry.get("verified_draft_sha256")
                    or set(draft["attachmentsIds"]) != set(files)
                    or any(digest(reader.file(fid)) != sha for fid, sha in files.items())):
                raise Blocked("repeat_draft_state_changed")
            return identifier
        if "email" in entry.get("steps", {}):
            raise Blocked("previous_draft_intent_requires_manual_reconciliation")
        if (row["status"] != "READY" or row.get("stage") != Queue.LEGAL_RED_TEAM
                or row.get("token") != token or not report.get("primary_scope_verified")):
            raise Blocked("selected_package_changed_or_held")
        # A stale preview only identifies the selection. Both live checks below must pass.
        journals = tuple(p.resolve() for p in JOURNALS)
        target = {"url": origin, "journals": [str(p) for p in journals], "manual_draft": True}
        if entry and (entry.get("target") != target or entry.get("token") != token):
            raise Blocked("saved_transfer_package_changed")
        reader = RepeatPreviewAPI(origin)
        evidence = state / OPERATOR_EVIDENCE

        def recheck():
            batch = load_reconciliation_bundle(evidence, optional=True)
            current = reconcile(reader, state, batch, state, journals, live=True, crm_only=True,
                                schedule=True, pending_draft=key, selected={email_id})
            if not current["primary_scope_verified"]:
                raise Blocked("primary_scope_unverified")
            rows = [item for item in current["rows"] if item["email_id"] == email_id]
            if len(rows) != 1:
                raise Blocked("selected_package_changed_or_held")
            package = rows[0]
            if package["status"] != "READY":
                raise Blocked(package["reason"])
            if (package["stage"] != Queue.LEGAL_RED_TEAM or package["key"] != key
                    or package["token"] != token or package.get("schedule_blocker")):
                raise Blocked("selected_package_changed_or_held")
            deadline = timestamp(package.get("evidence_valid_until"))
            if not deadline or deadline <= datetime.now(UTC):
                raise Blocked("crm_preview_stale")
            age = calendar_age(sent_time(package["original_sent_at"]), datetime.now(UTC))
            roles = ["stress_test_pdf"] + (["sent_proposal"] if age >= 15 else [])
            if age < 5 or [item["role"] for item in package["attachments"]] != roles:
                raise Blocked("second_touch_attachments_outdated")
            materials = next((item["materials"] for item in current["technical_admission"]
                              if item["email_id"] == email_id), {})
            diagnostic = read(state / DOSSIER_REPORT).get("rows", {}).get(email_id, {})
            internal_pdf = (diagnostic.get("bundle") or {}).get("pdf")
            if (materials["legal_validation"].get("client_release_allowed") is False
                    or internal_pdf and internal_pdf["sha256"] == package["attachments"][0]["sha256"]):
                raise Blocked("legal_review_or_render_hold")
            return package

        package = recheck()
        history = draft_history(path)
        entry = history.setdefault(key, dict(token=token, target=target, steps={},
                                              publish_date=datetime.now(MOSCOW).date().isoformat()))
        package["publish_date"] = entry["publish_date"]
        identifier = transfer(DraftAPI(base_url=origin), path, history, package, state, recheck)
        entry["status"] = "DRAFT_VERIFIED"
        save(path, history)
        return identifier


def create_staging_draft(state, origin, account_id, *, production_acceptance=False):
    """Run the same export against an operator-provided synthetic Account."""
    import fcntl

    from pypdf import PdfWriter

    account_name = "LexRadar Draft Acceptance"
    if production_acceptance:
        if origin != PUBLIC_API_URL:
            raise Blocked("production_acceptance_origin_required")
        state = SETTINGS_PATH.parent.parent / ".control-center-state-sales-touch-02-acceptance"
    elif origin in (API_URL, PUBLIC_API_URL, draft_target()):
        raise Blocked("isolated_staging_draft_required")
    if (not origin.startswith("https://") or not ID.fullmatch(account_id)
            or state.resolve().is_relative_to(SETTINGS_PATH.parent.resolve())):
        raise Blocked("isolated_staging_draft_required")
    api = DraftAPI(base_url=origin)

    def recheck():
        account = api.get("Account", account_id)
        for field, unconfirmed in (
            ("id", account.get("id") != account_id),
            ("deleted", account.get("deleted")),
            ("name", account.get("name") != account_name),
        ):
            if unconfirmed:
                raise Blocked(f"staging_account_unconfirmed ({field})")

        website = account.get("website")
        if isinstance(website, str):
            website = website.strip()
            try:
                url = urlsplit(website if "://" in website else "//" + website)
            except ValueError:
                pass
            else:
                if url.scheme in {"", "http", "https"} and url.netloc.lower() == "lexradar-acceptance.invalid":
                    return
        raise Blocked("staging_account_unconfirmed (website)")

    path = state / "staging-second-draft.json"
    recipient = "acceptance@lexradar-acceptance.invalid"
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock, TemporaryDirectory() as directory:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        recheck()
        history = draft_history(path)
        key = digest(f"{origin}|{account_id}|SALES-TOUCH-02-CRM".encode())
        subject = ("TEST " if production_acceptance else "") + account_name + " " + key[:12]
        entry = history.get(key, {})
        if identifier := verified_draft_id(entry, origin):
            draft = api.get("Email", identifier)
            if (not repeat_draft_matches(entry, draft) or draft.get("parentId") != account_id
                    or draft.get("to") != recipient or draft.get("name") != subject
                    or not {"sendAt", "dateSent"} <= draft.keys()
                    or draft.get("sendAt") or draft.get("cc") or draft.get("bcc")):
                raise Blocked("repeat_draft_state_changed")
            return identifier
        if "email" in entry.get("steps", {}):
            raise Blocked("previous_draft_intent_requires_manual_reconciliation")
        if production_acceptance:
            save(path.with_suffix(".before.json"), history)
        entry = history.setdefault(key, dict(token=key, steps={}, target={"url": origin},
                                              publish_date=datetime.now(MOSCOW).date().isoformat()))
        root = Path(directory)
        attachments = []
        for role in ("stress_test_pdf", "sent_proposal"):
            filename = "test-" + role + ".pdf"
            writer = PdfWriter()
            writer.add_blank_page(width=595, height=842)
            writer.add_metadata({"/Title": filename})
            writer.write(root / filename)
            attachments.append(dict(role=role, path=filename, filename=filename,
                                    sha256=digest((root / filename).read_bytes())))
        package = dict(account_id=account_id, recipient=recipient,
                       key=key, token=key, subject=subject,
                       body="<p>Technical acceptance. Synthetic data only.</p>", attachments=attachments,
                       publish_date=entry["publish_date"],
                       evidence_valid_until=(datetime.now(UTC) + timedelta(minutes=5)).isoformat())
        identifier = transfer(api, path, history, package, root, recheck)
        entry["status"] = "DRAFT_VERIFIED"
        save(path, history)
        return identifier


def technical_preview(state, email_id, *, crm_only=False):
    """Assemble a saved document for inspection, independently of legal admission."""
    preview, admission = saved_admission(state, crm_only=crm_only)
    candidates = [row for row in preview["rows"] if row["email_id"] == email_id]
    packages = [row for row in admission["rows"] if row["email_id"] == email_id]
    if len(candidates) != 1 or len(packages) != 1:
        raise Blocked("individual_package_missing_or_incomplete")
    row, package = candidates[0], packages[0]
    materials = package["materials"]
    variables, original = materials["variables"], materials["sent_proposal"]
    dossier = materials["dossier"]
    if (package.get("dossier_status") != "matched" or package.get("stage") != Queue.LEGAL_RED_TEAM
            or materials.get("complaint_basis") != INHERITED_COMPLAINT_VERSION
            or original["email_id"] != email_id
            or original["account_id"] != row["account_id"] or package["account_id"] != row["account_id"]
            or package["recipient"] != row["recipient"] or original["recipient_id"] != package["recipient_id"]
            or host(dossier["site_url"]) != host(variables["site_url"])):
        raise Blocked("saved_second_touch_identity_unconfirmed")
    rendered = read(state / RENDERED).get(email_id, {})
    if rendered.get("root") != str(state) or rendered.get("inputs_sha256") != render_inputs(materials):
        raise Blocked("stress_test_pdf_unavailable")
    html, pdf = rendered["html"], rendered["stress_test_pdf"]
    validation = rendered["legal_validation"]
    validation_record = rendered["validation"]
    if (json.loads(artifact(state, validation_record, "template")) != validation
            or validation["status"] != "INHERITED"
            or validation["artifact_sha256"] != pdf["sha256"]
            or validation["html_sha256"] != html["sha256"]
            or artifact(state, html, "template") != inherited_complaint_html(state, materials).encode()):
        raise Blocked("render_binding_unconfirmed")
    cover = APPROVED_COVER.read_bytes()
    if digest(cover) != COVER_SHA256:
        raise Blocked("approved_second_touch_template_mismatch")
    artifact(state, pdf, "pdf")
    attachments = [dict(**pdf, role="stress_test_pdf", filename=Path(pdf["path"]).name)]
    sent = datetime.fromisoformat(variables["proposal_sent_date"]).date()
    age = (datetime.now(MOSCOW).date() - sent).days
    if age < 5:
        raise Blocked("before_five_calendar_days")
    if age >= 15:
        attachments.append(dict(path=original["path"], sha256=original["sha256"],
                                role="sent_proposal", filename=package["original_filename"]))
    filenames = [item["filename"] for item in attachments]
    if (len(set(filenames)) != len(filenames) or any(
            not isinstance(name, str) or not name.lower().endswith(".pdf") or "/" in name or "\\" in name
            or any(ord(char) < 32 for char in name) for name in filenames)):
        raise Blocked("attachment_filename_unverified")
    subject, body = cover_letter(cover, variables["organization_name"], variables["site_url"], filenames,
                                 phone=variables.get("contact_phone", ""), address=variables.get("contact_email", ""))
    if (len(subject) > 179 or any(ord(char) < 32 for char in subject)
            or not ADDRESS.fullmatch(row["recipient"])):
        raise Blocked("letter_subject_or_recipient_invalid")
    result = dict(account_id=row["account_id"], email_id=email_id, recipient=row["recipient"],
                  attachments=attachments, subject=subject, body=body, key=package["key"], dossier=dossier,
                  organization=variables["organization_name"], original=original, html=html,
                  legal_status=validation["status"], validation=validation_record["path"],
                  validation_sha256=validation_record["sha256"],
                  admission_status=row["status"], admission_reason=row["reason"], preparation_only=True)
    return {**result, "token": digest(json.dumps(result, sort_keys=True).encode())}


def simulate_technical_transfer(state, package, *, slot=None):
    """Exercise the draft exporter and optional slot assignment in a disposable CRM."""
    from src.lexradar.contact_crm_adapter import FakeCRM

    if package.get("preparation_only") and slot is not None:
        raise Blocked("technical_draft_simulation_only")

    class SecondTouchCRM(FakeCRM):
        def request(self, method, route, payload=None, *, binary=False):
            if (method, route) == ("GET", "Metadata"):
                fields = {
                    "Account": ("name", "website", "description"),
                    "Attachment": ("name", "type", "role", "related", "parent", "field"),
                    "Document": ("name", "file", "publishDate", "accounts"),
                    "Email": ("name", "body", "isHtml", "status", "to", "from", "parent", "attachments"),
                }
                definitions = {kind: {"fields": {name: {} for name in names}} for kind, names in fields.items()}
                definitions["Email"]["fields"]["status"]["options"] = ["Draft"]
                return {"entityDefs": definitions}
            if method == "GET" and route.startswith("Document/") and "/accounts?" in route:
                identifier = route.split("/")[1]
                accounts = self.state["records"]["Document/" + identifier]["accountsIds"]
                return {"total": len(accounts), "list": [{"id": aid} for aid in accounts]}
            if (method, route) == ("POST", "Document"):
                file = self.state["records"]["Attachment/" + payload["fileId"]]
                payload = {**payload, "fileName": file["name"]}
            if (method, route) == ("POST", "Email"):
                payload = {**payload, "dateSent": None, "sendAt": None, "attachmentsIds": []}
            return super().request(method, route, payload, binary=binary)

    with TemporaryDirectory(prefix="lexradar-second-touch-") as directory:
        root = Path(directory)
        api = SecondTouchCRM(root / "crm.json")
        now = datetime.now(UTC)
        from src.lexradar.contact_inbound import FRESH

        valid_until = now + FRESH
        if slot is not None:
            valid_until = min(valid_until, sent_time(package["evidence_valid_until"]))
        draft_id = transfer(api, root / "transfer.json", {}, {
            **package, "publish_date": (now.astimezone(MOSCOW) if package.get("preparation_only") else now).date().isoformat(),
            "coupon_send_at": slot or now,
            "evidence_valid_until": valid_until.isoformat(),
        }, state, lambda: None)
        draft = api.get("Email", draft_id)
        if slot is not None:
            if draft.get("sendAt") or slot <= datetime.now(UTC):
                raise Blocked("repeat_slot_changed")
            confirm_repeat_slot(api, api, draft, slot.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S"))
        return len(draft["attachmentsIds"])


def approve_package(state, email_id, stage, *, materials_only=False, crm_only=False):
    import fcntl
    from getpass import getuser

    preview = read(state / (CRM_REPORT if crm_only else
                            ADMISSION_REPORT if stage == Queue.LEGAL_RED_TEAM else "guard-" + ADMISSION_REPORT))
    matches = [row for row in preview.get("technical_admission" if crm_only else "rows", ()) if row.get("email_id") == email_id
               and row.get("stage") == stage and "missing_attachments" in row
               and (materials_only or not row["missing_attachments"])]
    if len(matches) != 1:
        raise Blocked("individual_package_missing_or_incomplete")
    row = matches[0]
    print(json.dumps({key: row[key] for key in ("email_id", "account_id", "recipient", "stage",
                                               "materials", "attachments_sha256")},
                     ensure_ascii=False, indent=2))
    if materials_only:
        if row["materials"].get("complaint_basis") == INHERITED_COMPLAINT_VERSION:
            raise Blocked("second_touch_commercial_approval_required")
        from src.lexradar.contact_inbound import stamp

        role = input("Reviewed material role: ").strip()
        stage_roles = {stage + "_html", stage + "_letter", "legal_registry", "stress_test_pdf",
                       "checklist_pdf", "coupon_pdf"}
        material = row["materials"].get(role)
        if role not in stage_roles or not isinstance(material, dict) or not material.get("version"):
            raise Blocked("material_role_unverified")
        if digest(material_bytes(Path(preview["root"]), material["path"],
                                 "pdf" if role.endswith("_pdf") else "template")) != material["sha256"]:
            raise Blocked("material_bytes_changed")
        reviewer = input("Reviewer name: ").strip()
        expires = stamp(input("Approval valid until (ISO 8601 with time zone): ").strip())
        now = datetime.now(UTC)
        if not reviewer or expires < now or input("Approved the exact displayed material and version? [yes]: ").strip() != "yes":
            raise Blocked("material_approval_unconfirmed")
        binding = review_binding(row["key"], row["materials"]) if role.endswith("_pdf") else None
        with (state / "second-touch.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            store_material_approval(state, role, material, binding, reviewer, now, expires)
        return
    operator = getuser()
    source = input("Reference to operator review: ").strip()
    automatic = crm_only and automatic_second_touch(row)
    permission = recipient_source = None
    if (row["materials"].get("complaint_basis") == INHERITED_COMPLAINT_VERSION
            or crm_only and stage == Queue.FINAL_OFFER):
        permission = input("Basis for this commercial contact: ").strip()
        recipient_source = input("Evidence that the recipient address is current: ").strip()
        if not permission or not recipient_source:
            raise Blocked("stage_permission_unconfirmed")
    if not operator or not source:
        raise Blocked("operator_stop_facts_unconfirmed" if automatic else "individual_stage_review_unconfirmed")
    if not automatic and input(
            "Confirmed recipient, link to original proposal and attachment set? [yes]: "
    ).strip() != "yes":
        raise Blocked("individual_stage_review_unconfirmed")
    if input("Confirmed no open negotiations, contract, withdrawal, prohibition, hold, new address or duplicate organization/network/recipient? [yes]: ").strip() != "yes":
        raise Blocked("operator_stop_facts_unconfirmed")
    with (state / "second-touch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if automatic:
            store_second_touch_contact(state, row, operator, source, permission, recipient_source,
                                       stops_checked=True)
        else:
            store_individual_approval(state, row, operator, source,
                                      permission=permission, recipient_source=recipient_source)


def material_decision_key(role, material, binding):
    return digest(json.dumps([role, material["version"], material["sha256"], binding]).encode())


def store_material_approval(state, role, material, binding, reviewer, now, expires):
    record = dict(role=role, version=material["version"], sha256=material["sha256"], binding=binding,
                  reviewer=reviewer, approved_at=now.isoformat(), valid_until=expires.isoformat())
    path = state / MATERIAL_APPROVALS
    saved = load_reconciliation_bundle(path, optional=True)
    key = material_decision_key(role, material, binding)
    if saved.get(key, {}).get("rejection_reason"):
        raise Blocked("pdf_version_rejected")
    saved[key] = record
    save(path, saved)


def store_individual_approval(state, row, operator, source, *, permission=None, recipient_source=None):
    """Persist the exact approval while holding the preview lock."""
    from control_sales_dry_run import MAX_AGE

    record = {key: row[key] for key in ("stage", "account_id", "recipient", "content_sha256", "attachments_sha256")}
    now = datetime.now(UTC)
    record.update(checked_at=now.isoformat(), valid_until=(now + MAX_AGE).isoformat(), other_stop_facts_checked=True,
                  basis=INDIVIDUAL, position=OWNER_POSITION, original_email_id=row["email_id"], operator=operator,
                  evidence_source=source, individual_content=True, recipient_matches=True,
                  linked_to_original_proposal=True)
    if permission and recipient_source:
        record.update(permission_evidence=permission, recipient_evidence=recipient_source)
    path = state / OPERATOR_APPROVALS
    saved = load_reconciliation_bundle(path, optional=True)
    saved.setdefault(row["email_id"], {})[row["stage"]] = record
    save(path, saved)


def ui_admission_snapshot(state):
    from control_mail_health import timestamp

    crm_only = (state / CRM_REPORT).is_file()
    report, admission = saved_admission(state, crm_only=crm_only)
    return report, admission, timestamp(report.get("checked_at")), crm_only


def store_second_touch_contact(state, row, operator, source, permission, recipient_source, *, stops_checked):
    path = state / OPERATOR_APPROVALS
    saved = load_reconciliation_bundle(path, optional=True)
    record = contact_record(row, operator, source, permission, recipient_source, stops_checked)
    if stops_checked and automatic_second_touch(row):
        record.update(stage=row["stage"], binding=contact_binding(row), valid_until=None)
    saved.setdefault(row["email_id"], {})["contact_evidence"] = record
    save(path, saved)


def contact_record(row, operator, source, permission, recipient_source, stops_checked):
    return dict(
        account_id=row["account_id"], recipient=row["recipient"], content_sha256=row["content_sha256"],
        operator=operator, evidence_source=source, permission_evidence=permission,
        recipient_evidence=recipient_source, checked_at=datetime.now(UTC).isoformat(),
        original_proposal_sha256=row["materials"]["sent_proposal"]["sha256"],
        other_stop_facts_checked=stops_checked)


def contact_binding(row):
    fields = {k: row[k] for k in ("email_id", "stage", "account_id", "recipient", "recipient_id",
                                  "content_sha256", "attachments_sha256")}
    fields["proposal"] = row["materials"]["sent_proposal"]
    return digest(json.dumps(fields, sort_keys=True).encode())


def contact_candidates(report):
    rows = report["rows"]
    packages = report["technical_admission"]
    counts = Counter(r["email_id"] for r in rows)
    copies = Counter(p["email_id"] for p in packages)
    indexed = {p["email_id"]: p for p in packages}
    for row in rows:
        eid = row["email_id"]
        p = indexed.get(eid)
        if (counts[eid] != 1 or copies[eid] != 1 or not automatic_second_touch(p)
                or row.get("last_sent") != 1 or row.get("crm_status") != "Sent"
                or row.get("age_days", 0) < 5 or p.get("dossier_status") != "matched"
                or p["account_id"] != row["account_id"] or p["recipient"] != row["recipient"]):
            continue
        original = p["materials"]["sent_proposal"]
        if all(original[k] == p[k] for k in ("account_id", "email_id", "recipient_id")):
            yield eid, row, p


def selected_contacts(state, selection, *, check=False, review=False, confirmed=False, stops=False,
                      operator="", source="", permission="", recipient_source="", until=""):
    import fcntl
    from src.lexradar.contact_inbound import stamp

    now = datetime.now(UTC)
    if not selection or len(selection) != len(set(selection)) or check and review:
        raise Blocked("invalid_selection")
    if review and (not stops or not operator.strip() or len(operator) > 120):
        raise Blocked("operator_stop_facts_unconfirmed")
    if not check and not review and (not confirmed or not stops or len(operator) > 120 or not all(
            0 < len(value.strip()) <= 500 for value in (operator, source, permission, recipient_source))
            or until and stamp(until) <= now):
        raise Blocked("contact_review_blocked")
    with (state / "second-touch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        report = load_reconciliation_bundle(state / CRM_REPORT)
        if report.get("root") != str(state):
            raise Blocked("crm_preview_stale")
        candidates = {eid: (r, p) for eid, r, p in contact_candidates(report)}
        path = state / OPERATOR_APPROVALS
        saved = load_reconciliation_bundle(path, optional=True)
        results, targets, changed = {}, set(), False
        batch_id = digest(json.dumps([now.isoformat(), selection]).encode())
        for item in selection:
            eid, _, version = item.partition(":")
            if not ID.fullmatch(eid) or eid in results:
                raise Blocked("invalid_selection")
            results[eid] = "HOLD · комплект изменился"
            if eid not in candidates:
                continue
            row, p = candidates[eid]
            if version != contact_binding(p):
                continue
            if check:
                targets.add(eid)
            elif row.get("business_state") == "STOP":
                results[eid] = "STOP · " + row["reason"]
            elif review:
                record = saved.get(eid, {}).get("contact_evidence", {})
                if record.get("binding") != version:
                    results[eid] = "HOLD · нет подходящей групповой записи"
                    continue
                try:
                    second_touch_contact_evidence(p, {"contact_evidence": record}, now)
                except Blocked:
                    results[eid] = "HOLD · основание требует проверки"
                    continue
                if previous := record.get("stop_review"):
                    record.setdefault("previous_stop_reviews", []).append(previous)
                record["stop_review"] = dict(operator=operator, checked_at=now.isoformat(), batch_id=batch_id)
                changed = True
                results[eid] = "Стоп-факторы проверены оператором · требуется сверка CRM"
            elif "contact_evidence" in saved.get(eid, {}) or p["stage"] in saved.get(eid, {}):
                results[eid] = "Без изменений · запись уже есть"
            else:
                record = contact_record(p, operator, source, permission, recipient_source, True)
                record.update(batch_id=batch_id, stage=p["stage"], binding=version, valid_until=until or None)
                saved.setdefault(eid, {})["contact_evidence"] = record
                changed = True
                results[eid] = "Основание записано · требуется сверка"
        if targets:
            origin = os.environ.get("LEXRADAR_SCHEDULED_REPEAT_CRM_ORIGIN")
            api = RepeatPreviewAPI(https_crm_url(origin) if origin else None)
            current = reconcile(api, state, load_reconciliation_bundle(state / OPERATOR_EVIDENCE, optional=True),
                                state, JOURNALS, live=True, crm_only=True, schedule=True, selected=targets)
            latest = {eid: p for eid, _, p in contact_candidates(current)}
            for row in current["rows"]:
                eid = row["email_id"]
                if row["business_state"] == "STOP":
                    results[eid] = "STOP · " + row["reason"]
                elif not current["primary_scope_verified"]:
                    results[eid] = "HOLD · primary_scope_unverified · " + row["reason"]
                elif eid in latest and contact_binding(latest[eid]) == contact_binding(candidates[eid][1]):
                    results[eid] = ("READY" if row["status"] == "READY" and not row.get("schedule_blocker")
                                    and sent_time(row["evidence_valid_until"]) > datetime.now(UTC)
                                    else "HOLD · " + (row.get("schedule_blocker") or row["reason"]))
        elif changed:
            save(path, saved)
        return results


def ui_admission_package(state, email_id):
    report, admission, _, crm_only = ui_admission_snapshot(state)
    candidates = [row for row in report.get("rows", ()) if row.get("email_id") == email_id]
    packages = [row for row in admission.get("rows", ()) if row.get("email_id") == email_id]
    if (len(candidates) != 1 or (crm_only and candidates[0].get("last_sent") != 1)
            or len(packages) > 1):
        raise Blocked("individual_package_missing_or_incomplete")
    candidate, package = candidates[0], packages[0] if packages else {}
    if (candidate.get("account_id") != package.get("account_id")
            or candidate.get("recipient") != package.get("recipient")
            or package.get("stage") != Queue.LEGAL_RED_TEAM):
        package = {}
    return report, candidate, package, crm_only


def automatic_second_touch(package):
    return (package.get("stage") == Queue.LEGAL_RED_TEAM
            and package.get("materials", {}).get("complaint_basis") == INHERITED_COMPLAINT_VERSION)


def second_touch_contact_evidence(package, approvals, now):
    """Reuse current operator evidence for this recipient and original proposal."""
    from control_sales_dry_run import MAX_AGE, fresh
    from src.lexradar.contact_admission import individual_review
    from src.lexradar.contact_inbound import stamp

    stale = False
    original = package["materials"]["sent_proposal"]
    for field in ("contact_evidence", Queue.LEGAL_RED_TEAM.value):
        record = approvals.get(field, {})
        if not isinstance(record, dict) or any(
                record.get(key) != package[key] for key in ("account_id", "recipient")):
            continue
        if not all(isinstance(record.get(key), str) and record[key].strip() for key in
                   ("operator", "evidence_source", "permission_evidence", "recipient_evidence")):
            continue
        if field == "contact_evidence":
            if "original_proposal_sha256" in record:
                if record["original_proposal_sha256"] != original["sha256"]:
                    continue
            elif record.get("content_sha256") != package["content_sha256"]:
                continue
        elif not individual_review(record, Queue.LEGAL_RED_TEAM, package["account_id"],
                                   package["email_id"], package["recipient"], record.get("content_sha256")):
            continue
        try:
            checked = stamp(record["checked_at"])
            if field == "contact_evidence" and "binding" in record:
                if (record.get("stage") != Queue.LEGAL_RED_TEAM or not automatic_second_touch(package)
                        or record["binding"] != contact_binding(package)):
                    continue
                expires = now + MAX_AGE
                if record["valid_until"] is not None:
                    expires = min(expires, stamp(record["valid_until"]))
                if checked <= now < expires:
                    return record, checked, expires
                stale = True
                continue
            expires = (checked + MAX_AGE if field == "contact_evidence"
                       else stamp(record["valid_until"]))
        except (KeyError, TypeError, ValueError):
            stale = True
            continue
        if fresh(checked, expires, now):
            return record, checked, min(expires, checked + MAX_AGE)
        stale = True
    raise Blocked("operator_contact_evidence_stale" if stale else "stage_permission_unconfirmed")


def check_second_touch_materials(state, row, sent, approvals, rendered, now, *, attachment_date=None):
    """Check the existing PDF and attachment set against their saved first-touch binding."""
    materials = row["materials"]
    original = materials["sent_proposal"]
    dossier = materials["dossier"]
    variables = materials["variables"]
    if (row["dossier_status"] != "matched" or not ADDRESS.fullmatch(row["recipient"])
            or not variables["organization_name"] or not host(variables["site_url"])
            or host(dossier["site_url"]) != host(variables["site_url"])
            or variables["proposal_sent_date"] != sent.astimezone(MOSCOW).date().isoformat()
            or dossier["proposal_sha256"] != original["sha256"]
            or any(dossier[key] != original[key] for key in
                   ("email_id", "account_id", "document_id", "attachment_id"))):
        raise Blocked("saved_second_touch_identity_unconfirmed")
    if (rendered.get("root") != str(state) or rendered.get("inputs_sha256") != render_inputs(materials)
            or rendered.get("stress_test_pdf") != materials.get("stress_test_pdf")
            or rendered.get("legal_validation") != materials.get("legal_validation")):
        raise Blocked("stress_test_pdf_unavailable")
    date = attachment_date or now
    if sent > now or calendar_age(sent, now) < 5:
        raise Blocked("before_five_calendar_days")
    ui_pdf_manifest(state, row, approvals, date)
    filenames = [Path(materials["stress_test_pdf"]["path"]).name]
    if calendar_age(sent, date) >= 15:
        filenames.append(row["original_filename"])
    if len(set(filenames)) != len(filenames) or any(
            not isinstance(name, str) or not name.lower().endswith(".pdf") or "/" in name
            or "\\" in name or any(ord(char) < 32 for char in name) for name in filenames):
        raise Blocked("attachment_filename_unverified")


def second_touch_technical_status(state, row, sent, approvals, rendered, now, *, attachment_date=None):
    try:
        check_second_touch_materials(state, row, sent, approvals, rendered, now,
                                     attachment_date=attachment_date)
    except Blocked as exc:
        return dict(technical_ready=False, technical_reason=str(exc))
    except (OSError, KeyError, TypeError, ValueError):
        return dict(technical_ready=False, technical_reason="crm_or_material_details_unverified")
    return dict(technical_ready=True)


def ui_pdf_manifest(state, row, approvals, now):
    from types import SimpleNamespace
    from src.lexradar.contact_materials import attachment_manifest

    materials = row["materials"]
    diagnostic = read(state / DOSSIER_REPORT).get("rows", {}).get(row["email_id"], {})
    internal = (diagnostic.get("bundle") or {}).get("pdf") or {}
    if (materials.get("legal_validation", {}).get("client_release_allowed") is False
            or (internal and diagnostic.get("original") == materials.get("sent_proposal")
                and internal.get("sha256") == (materials.get("stress_test_pdf") or {}).get("sha256"))):
        raise Blocked("legal_review_or_render_hold")
    sent = datetime.fromisoformat(row["materials"]["variables"]["proposal_sent_date"]).date()
    age = (now.astimezone(MOSCOW).date() - sent).days
    if age < 5:
        raise Blocked("before_five_calendar_days")
    evidence = SimpleNamespace(organization_id=row["account_id"], selected_email_id=row["email_id"],
                               recipient_id=row["recipient_id"])
    manifest = attachment_manifest(
        {**row, "individual_admission": True}, evidence, Queue.LEGAL_RED_TEAM, age >= 15, state,
        approvals, now, row["key"], autonomous=True,
    )
    if {item["role"]: item["sha256"] for item in manifest} != row["attachments_sha256"]:
        raise Blocked("second_touch_attachments_outdated")


def ui_pdf_candidate(state, row, approvals, now):
    """Verify the PDF and complete manifest before offering a human decision."""
    pdf = row["materials"]["stress_test_pdf"]
    binding = review_binding(row["key"], row["materials"])
    decision = load_reconciliation_bundle(state / MATERIAL_APPROVALS, optional=True).get(
        material_decision_key("stress_test_pdf", pdf, binding), {})
    ui_pdf_manifest(state, row, [item for item in approvals if item != decision], now)
    return artifact(state, pdf, "pdf"), decision


def ui_contact_review(state, report, candidate, crm_only, now):
    from control_mail_health import timestamp
    from control_sales_dry_run import MAX_AGE

    inbound = report.get("inbound_reconciliation", {})
    inbound_at = timestamp(inbound.get("last_success"))
    if not crm_only:
        from control_inbound import SNAPSHOT
        current = read(state / SNAPSHOT)
        if current.get("status") != "OK" or current.get("last_success") != inbound.get("last_success"):
            raise Blocked("inbound_coverage_stale_or_unconfirmed")
    if (inbound.get("status") != "OK" or not inbound_at or not now - MAX_AGE <= inbound_at <= now):
        raise Blocked("inbound_coverage_stale_or_unconfirmed")
    if report.get("primary_scope_verified") is not True:
        raise Blocked("primary_scope_unverified")
    if candidate.get("business_state") == "STOP" or (crm_only and candidate.get("crm_status") != "Sent"):
        raise Blocked(candidate["reason"])
    if candidate.get("status") != "READY" and candidate.get("reason") not in {
        "individual_stage_review_unconfirmed", "operator_stop_facts_stale",
        "lawful_contact_unconfirmed", "stage_permission_unconfirmed",
        "approval_missing_stress_test_pdf", "approval_invalid_stress_test_pdf",
    }:
        raise Blocked(candidate["reason"])


def approve_from_ui(state, email_id, content_hash, operator, source, *, action,
                    permission=None, recipient_source=None, pdf_hash=None, reason=None):
    import fcntl

    from control_mail_health import timestamp
    from control_sales_dry_run import MAX_AGE

    with (state / "second-touch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        report, candidate, row, crm_only = ui_admission_package(state, email_id)
        now = datetime.now(UTC)
        checked = timestamp(report.get("checked_at"))
        fresh = checked and now - MAX_AGE <= checked <= now and not report.get("refresh_failed")
        version = (contact_binding(row) if action == "contact" and crm_only and automatic_second_touch(row)
                   else row.get("content_sha256"))
        if (version != content_hash or row.get("dossier_status") != "matched"
                or row.get("materials", {}).get("complaint_basis") != INHERITED_COMPLAINT_VERSION
                or candidate.get("age_days", 0) < 5):
            raise Blocked("individual_package_changed")
        batch = load_reconciliation_bundle(state / OPERATOR_EVIDENCE, optional=True)
        materials = row["materials"]
        approvals = material_approvals(batch, state)
        if action == "render":
            return render_prepared(state, email_id, row=row)
        if action == "reject":
            if not operator or not reason:
                raise Blocked("material_approval_unconfirmed")
            ui_pdf_candidate(state, row, approvals, now)
            pdf = materials["stress_test_pdf"]
            role = "stress_test_pdf"
            if pdf["sha256"] != pdf_hash:
                raise Blocked("individual_package_changed")
            binding = review_binding(row["key"], materials)
            path = state / MATERIAL_APPROVALS
            decisions = load_reconciliation_bundle(path, optional=True)
            key = material_decision_key(role, pdf, binding)
            decisions[key] = dict(role=role, version=pdf["version"], sha256=pdf_hash, binding=binding,
                                  reviewer=operator, rejected_at=now.isoformat(), rejection_reason=reason)
            save(path, decisions)
            return
        if action not in {"contact", "contact_evidence"} or not all((operator, source, permission, recipient_source)):
            raise Blocked("contact_review_blocked")
        if action == "contact_evidence" or (crm_only and automatic_second_touch(row)):
            store_second_touch_contact(state, row, operator, source, permission, recipient_source,
                                       stops_checked=action == "contact")
            return
        if not fresh:
            raise Blocked("current_individual_preview_required")
        ui_contact_review(state, report, candidate, crm_only, now)
        ui_pdf_manifest(state, row, approvals, now)
        store_individual_approval(state, row, operator, source,
                                  permission=permission, recipient_source=recipient_source)


def https_crm_url(origin):
    if not origin:
        return API_URL
    parsed = urlsplit(origin)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise Blocked("invalid_crm_origin")
    return f"https://{parsed.netloc}/api/v1/"


def main():
    import fcntl
    from getpass import getpass, getuser

    from control_inbound import CONFIG, check_config_location, confirm_initial, diagnostic, read_config, resolve, validate_config
    from src.lexradar.contact_inbound import stamp

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=SETTINGS_PATH.parent)
    parser.add_argument("--evidence", type=Path)
    parser.add_argument("--debug", action="store_true", help="show safe inbound reconciliation diagnostics on stderr")
    parser.add_argument("--crm-origin", help="alternative HTTPS EspoCRM origin for staging")
    parser.add_argument("--export-journal", type=Path, action="append",
                        help="replace default export journals with explicitly selected journals")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--preview", action="store_true")
    action.add_argument("--live-preview", action="store_true")
    action.add_argument("--crm-preview", action="store_true")
    action.add_argument("--crm-schedule", action="store_true",
                        help="simulate the CRM-only repeat schedule")
    action.add_argument("--scheduled-repeat-check", nargs=3, metavar=("ID", "SEND_AT", "MODIFIED_AT"),
                        help="internal read-only CRM check for EspoCRM Send Scheduled Emails")
    parser.add_argument("--allow-scheduled-repeat-claim", action="store_true")

    parser.add_argument("--watch", action="store_true", help="repeat scheduling simulation every five minutes")
    action.add_argument("--crm-simulate", metavar="PREVIEW_TOKEN")
    action.add_argument("--reconcile-inbound", action="store_true")
    action.add_argument("--configure-inbound", action="store_true")
    action.add_argument("--attest-inbound", action="store_true")
    action.add_argument("--init-inbound", action="store_true")
    action.add_argument("--resolve-inbound", type=int, metavar="UID")
    action.add_argument("--approve-individual", metavar="ORIGINAL_EMAIL_ID")
    action.add_argument("--approve-material", metavar="ORIGINAL_EMAIL_ID")
    parser.add_argument("--crm-approval", action="store_true", help="review a package from --crm-preview")
    parser.add_argument("--stage", choices=("legal_red_team", "final_offer"), default="legal_red_team")
    action.add_argument("--render-prepared", metavar="ORIGINAL_EMAIL_ID")
    action.add_argument("--diagnose-saved-dossiers", action="store_true")
    action.add_argument("--prepare-pilots", action="store_true",
                        help="render complaints from the original proposals for the three saved pilots")
    action.add_argument("--render", nargs=2, metavar=("ORIGINAL_EMAIL_ID", "OUTPUT_PDF"))
    action.add_argument("--transfer", metavar="PREVIEW_TOKEN")
    action.add_argument("--staging-draft", metavar="TEST_ACCOUNT_ID",
                        help="create an unscheduled Draft with synthetic data in staging")
    action.add_argument("--accept-production-draft", metavar="TEST_ACCOUNT_ID",
                        help="run synthetic Draft acceptance against the production CRM")
    parser.add_argument("--confirm-backup-and-mail-exclusion", action="store_true",
                        help="confirm fresh CRM backup and exclusion from active mail automation")
    parser.add_argument("--confirm-draft-contract", action="store_true",
                        help="confirm staging acceptance of the unscheduled Draft and attachment contract")
    args = parser.parse_args()
    if args.accept_production_draft and (not args.confirm_backup_and_mail_exclusion
                                         or args.crm_origin or args.state_dir != SETTINGS_PATH.parent):
        parser.error("--accept-production-draft requires --confirm-backup-and-mail-exclusion and uses a fixed CRM and state directory")
    if args.allow_scheduled_repeat_claim and not args.scheduled_repeat_check:
        parser.error("--allow-scheduled-repeat-claim requires --scheduled-repeat-check")
    if args.watch and not args.crm_schedule:
        parser.error("--watch requires --crm-schedule")

    if args.crm_approval and not (args.approve_individual or args.approve_material):
        parser.error("--crm-approval requires a material or individual approval action")
    if args.debug and not (args.reconcile_inbound or args.init_inbound):
        parser.error("--debug requires --reconcile-inbound or --init-inbound")
    if not args.evidence and (args.render or args.transfer):
        parser.error("--evidence required for render and transfer")
    args.state_dir = args.state_dir.resolve()
    live = args.live_preview or args.attest_inbound or args.init_inbound
    config_path = args.state_dir / CONFIG
    attestation = None
    if (args.live_preview or args.attest_inbound or args.render_prepared) and args.evidence is None:
        default_evidence = args.state_dir / OPERATOR_EVIDENCE
        if default_evidence.exists():
            args.evidence = default_evidence
    root = args.evidence.resolve().parent if args.evidence else args.state_dir if live else None
    try:
        if args.accept_production_draft:
            identifier = create_staging_draft(args.state_dir, PUBLIC_API_URL, args.accept_production_draft,
                                              production_acceptance=True)
            print(json.dumps({"status": "DRAFT_VERIFIED", "email_id": identifier}))
            return
        if args.staging_draft:
            if not args.crm_origin:
                raise Blocked("isolated_staging_draft_required")
            identifier = create_staging_draft(args.state_dir, https_crm_url(args.crm_origin), args.staging_draft)
            print(json.dumps({"status": "DRAFT_VERIFIED", "email_id": identifier}))
            return
        if args.reconcile_inbound:
            from control_inbound import reconcile_mailbox

            if args.crm_origin:
                with diagnostic(args.debug, "Read IMAP configuration"):
                    if https_crm_url(args.crm_origin) != read_config(config_path)["crm_url"]:
                        raise Blocked("inbound_crm_origin_mismatch")
            try:
                result = reconcile_mailbox(args.state_dir, debug=args.debug)
            except KeyboardInterrupt:
                parser.exit(130, "HOLD · inbound_reconciliation_interrupted\n")
            except Exception as exc:
                parser.exit(2, f"HOLD · inbound_reconciliation_unavailable ({type(exc).__name__})\n")
            for key in ("stop_events", "operator_items", "archive_unresolved"):
                if key in result:
                    result[key] = len(result[key])
            print(json.dumps(result, ensure_ascii=False))
            return 0 if result["status"] == "OK" else 2
        if args.scheduled_repeat_check:
            if not ID.fullmatch(args.scheduled_repeat_check[0]):
                raise Blocked("invalid_scheduled_email_id")
            api = RepeatPreviewAPI(https_crm_url(args.crm_origin) if args.crm_origin else None)
            journals = tuple(path.resolve() for path in (args.export_journal or JOURNALS))
            print(scheduled_repeat_decision(
                api, args.state_dir, args.evidence or args.state_dir / OPERATOR_EVIDENCE, journals,
                *args.scheduled_repeat_check, enabled=args.allow_scheduled_repeat_claim))
            return
        if args.crm_schedule:
            state = args.state_dir
            state.mkdir(mode=0o700, parents=True, exist_ok=True)
            evidence = args.evidence or state / OPERATOR_EVIDENCE
            journals = tuple(path.resolve() for path in (args.export_journal or JOURNALS))
            api = RepeatPreviewAPI(https_crm_url(args.crm_origin) if args.crm_origin else None)
            while True:
                started = monotonic()
                try:
                    result = schedule_cycle(api, state, evidence, journals, periodic=args.watch)
                except (Blocked, Hold, OSError, ValueError, TypeError, KeyError):
                    if not args.watch:
                        raise
                    print("schedule_reconciliation_unavailable", file=sys.stderr, flush=True)
                else:
                    print(json.dumps({"assignments": dict(Counter(row["status"]
                                     for row in result["assignments"].values())),
                                      "actions": dict(Counter(row["action"] for row in result["actions"])),
                                      "report": str(state / SCHEDULE_REPORT)}, ensure_ascii=False), flush=True)
                if not args.watch:
                    return
                elapsed = monotonic() - started
                sleep(SCHEDULE_INTERVAL - elapsed % SCHEDULE_INTERVAL)
        if args.crm_preview or args.crm_simulate:
            state = args.state_dir
            if state == SETTINGS_PATH.parent.resolve():
                raise Blocked("isolated_repeat_state_required")
            evidence = args.evidence or state / OPERATOR_EVIDENCE
            root = evidence.resolve().parent
            journals = tuple(path.resolve() for path in (args.export_journal or JOURNALS))
            target = {"url": https_crm_url(args.crm_origin) if args.crm_origin else PUBLIC_API_URL,
                      "journals": [str(path) for path in journals]}
            with (state / "second-touch.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                path = state / CRM_REPORT
                previous = read(path)
                if args.crm_simulate and (previous.get("target") != target or previous.get("root") != str(root)
                        or not any(row["status"] == "READY" and row.get("token") == args.crm_simulate
                                   for row in previous.get("rows", []))):
                    raise Blocked("selected_package_not_previewed")
                save(path, {"error": "crm_reconciliation_unavailable"})
                batch = load_reconciliation_bundle(evidence, optional=args.evidence is None)
                report = reconcile(DraftAPI(base_url=target["url"]), state, batch, root, journals,
                                   live=True, crm_only=True)
                save(path, {**report, "target": target})
                if args.crm_simulate:
                    matches = [row for row in report["rows"] if row["status"] == "READY"
                               and row.get("token") == args.crm_simulate]
                    if len(matches) != 1:
                        raise Blocked("selected_package_changed_or_held")
                    print(json.dumps({"simulated_attachments": simulate_technical_transfer(root, matches[0])}))
                else:
                    print(json.dumps(dict(Counter(row["business_state"] for row in report["rows"]))))
            return
        if args.diagnose_saved_dossiers or args.prepare_pilots:
            with (args.state_dir / "second-touch.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                result = diagnose_saved_dossiers(args.state_dir, args.export_journal or JOURNALS,
                                                generate_pilots=args.prepare_pilots)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            if args.prepare_pilots and (set(result["pilots"]) != PILOTS or any(
                    not bundle.endswith(".pdf") for bundle in result["pilots"].values())):
                sys.exit(1)
            return
        if args.resolve_inbound is not None:
            resolve(args.state_dir, args.resolve_inbound)
            return
        if args.configure_inbound:
            if not sys.stdin.isatty():
                raise Blocked("inbound_configuration_requires_terminal")
            crm_url = https_crm_url(args.crm_origin or "https://crm.prostoburo.com")
            if not crm_url.startswith("https://"):
                raise Blocked("inbound_https_origin_required")
            check_config_location(config_path)
            if config_path.exists() or config_path.is_symlink():
                raise Blocked("inbound_configuration_already_exists")
            api = DraftAPI(base_url=crm_url)
            watermark = api.request("GET", "LexRadarInboundWatermark")
            if watermark.get("status") != "OK" or watermark.get("folder") != "INBOX" or not watermark.get("mail_account_id"):
                raise Blocked("inbound_watermark_unavailable")
            host_name = input("IMAP TLS host: ").strip()
            port = int(input("IMAP TLS port [993]: ").strip() or "993")
            user = input("IMAP login: ").strip()
            password = getpass("IMAP password: ")
            settings = dict(crm_url=crm_url, mail_account_id=watermark["mail_account_id"],
                            host=host_name, port=port, user=user, password=password)
            validate_config(settings)
            save(config_path, settings)
            return
        if args.approve_individual or args.approve_material:
            approve_package(args.state_dir, args.approve_individual or args.approve_material, args.stage,
                            materials_only=bool(args.approve_material), crm_only=args.crm_approval)
            return
        if args.attest_inbound:
            reviewer = getuser()
            covered_since = stamp(input("Coverage since (ISO 8601 with time zone): ").strip())
            if not reviewer or input("Confirmed retention and routing of all replies and DSNs, and full Email, Account and Task API visibility? [yes]: ").strip() != "yes":
                raise Blocked("inbound_history_attestation_required")
            attestation = dict(reviewer=reviewer, covered_since=covered_since.isoformat(),
                               retention_and_routing_verified=True)

        batch = json.loads(args.evidence.read_text(encoding="utf-8")) if args.evidence else {}
        if args.render_prepared:
            with (args.state_dir / "second-touch.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                result = render_prepared(args.state_dir, args.render_prepared)
        elif args.render:
            result = render_pdf(batch, root, args.render[0], Path(args.render[1]))
        else:
            with diagnostic(args.debug, "Read IMAP configuration"):
                config = read_config(config_path) if live else {}
                crm_url = config["crm_url"] if live and not args.crm_origin else https_crm_url(args.crm_origin)
                if live and crm_url != config["crm_url"]:
                    raise Blocked("inbound_crm_origin_mismatch")
            journals = tuple(path.resolve() for path in (args.export_journal or JOURNALS))
            target = {"url": crm_url, "journals": [str(path) for path in journals]}
            with diagnostic(args.debug, "CRM API credentials"):
                api = DraftAPI(base_url=crm_url)
            if args.init_inbound:
                from control_inbound import EMAIL_FIELDS, SNAPSHOT, reconcile as reconcile_inbox
                from control_sales_live_read import read_rows

                if args.init_inbound and read(args.state_dir / SNAPSHOT).get("initial"):
                    raise Blocked("inbound_initial_checkpoint_already_confirmed")
                with diagnostic(args.debug, "CRM API Email", api=api):
                    rows = read_rows(api, "Email", "id,status,createdAt,parentType,parentId,to," + EMAIL_FIELDS)
                review, result = reconcile_inbox(api, args.state_dir, {row["id"]: row for row in rows},
                                            debug=args.debug)
                result.pop("stop_events", None)
                if args.init_inbound:
                    observed = read(args.state_dir / SNAPSHOT)
                    if (not review or review["reviewed_at"] != observed.get("inventory_checked_at")
                            or observed["checkpoint"]["broken_history"]):
                        raise Blocked(result["reason"])
                    if not sys.stdin.isatty() or input(
                            f"Зафиксировать текущий INBOX ({result['counts']['processed']} писем) "
                            "Подтвердите, что проверка владельца от 07.12.2026 охватывает "
                            "исторические письма в этом снимке [yes]: ").strip() != "yes":
                        raise Blocked("inbound_initial_checkpoint_unconfirmed")
                    confirm_initial(args.state_dir, review["reviewed_at"])
                    result["initial_checkpoint_confirmed"] = True
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return
            with (args.state_dir / "second-touch.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if args.transfer:
                    if not args.confirm_draft_contract:
                        raise Blocked("draft_contract_confirmation_required")
                    saved = read(args.state_dir / REPORT)
                    if saved.get("live_inbound") or saved.get("root") != str(root) or saved.get("target") != target or not any(
                            row.get("status") == "READY" and row.get("token") == args.transfer
                            for row in saved.get("rows", [])):
                        raise Blocked("selected_package_not_previewed")
                report = reconcile(api, args.state_dir, batch, root, journals, live=live, attestation=attestation)
                if live:
                    packages = report.pop("technical_admission")
                    save(args.state_dir / ADMISSION_REPORT,
                         {"checked_at": report["checked_at"], "rows": packages, "root": str(root), "target": target})
                if args.preview or live:
                    save(args.state_dir / REPORT, {**report, "target": target, "live_inbound": live})
                    result = {key: sum(row.get("status") == key for row in report["rows"])
                              for key in ("READY", "HOLD")}
                    if live:
                        result["inbound"] = report["inbound_reconciliation"]
                        result["progress"] = report["progress"]
                else:
                    matches = [row for row in report["rows"] if row.get("status") == "READY"
                               and row.get("token") == args.transfer]
                    if len(matches) != 1:
                        raise Blocked("selected_package_changed_or_held")
                    package = matches[0]
                    path = args.state_dir / "second-touch-transfer.json"
                    state = json.loads(path.read_text()) if path.exists() else {}
                    entry = state.get(package["key"], {})
                    if entry and entry.get("target") != target:
                        raise Blocked("saved_transfer_target_changed")
                    if entry.get("steps", {}).get("email"):
                        raise Blocked("previous_draft_intent_requires_manual_reconciliation")
                    package["publish_date"] = entry.get("publish_date") or report["checked_at"][:10]
                    state.setdefault(package["key"], {"token": package["token"], "steps": {},
                                                      "publish_date": package["publish_date"],
                                                      "target": target})
                    def recheck():
                        latest = json.loads(args.evidence.read_text(encoding="utf-8"))
                        current = reconcile(api, args.state_dir, latest, root, journals)
                        if not any(row.get("status") == "READY" and row.get("token") == args.transfer
                                   for row in current["rows"]):
                            raise Blocked("selected_package_changed_or_held")

                    email_id = transfer(api, path, state, package, root, recheck)
                    state[package["key"]]["status"] = "DRAFT_VERIFIED"
                    save(path, state)
                    result = {"status": "DRAFT_VERIFIED", "email_id": email_id}
    except (Blocked, Hold, OSError, ValueError, TypeError, KeyError, AttributeError, EOFError) as exc:
        parser.exit(2, "HOLD · " + (str(exc) if isinstance(exc, Blocked) else type(exc).__name__) + "\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    raise SystemExit(main())
