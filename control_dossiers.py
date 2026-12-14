"""Resolve the Collector dossier that produced an exported Control Center proposal."""

import hashlib
import json
import re
import stat
from collections import defaultdict
from functools import lru_cache

from control_results import read_file
from src.lexradar.auditors.evidence import verify_dossier
from src.lexradar.collector.network import CollectionError, canonical_url
from src.lexradar.contact_materials import MAX_ARTIFACT
from src.lexradar.legal_red_team import host

SHA = re.compile(r"[0-9a-f]{64}")
JOB = re.compile(r"[0-9a-f]{32}")


@lru_cache(maxsize=4096)
def proposal_hash(root, path, signature):
    raw = read_file(root, path, MAX_ARTIFACT)
    if not raw.startswith(b"%PDF-"):
        raise ValueError("Invalid proposal PDF")
    return hashlib.sha256(raw).hexdigest()


def pdf_hash(root, path):
    absolute = root / path
    before = absolute.lstat()
    if (not stat.S_ISREG(before.st_mode)
            or any(parent.is_symlink() for parent in absolute.parents if parent.is_relative_to(root))):
        raise ValueError("Unsafe proposal location")
    signature = tuple(getattr(before, field) for field in
                      ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns"))
    return proposal_hash(root, path, signature)


class DossierIndex:
    def __init__(self, state):
        self.state = state.absolute()
        self.proposals = defaultdict(list)
        # Control Center persists proposals and published review metadata under its job IDs.
        for job in sorted(self.state.iterdir()):
            if not JOB.fullmatch(job.name) or job.is_symlink() or not job.is_dir():
                continue
            path = job.relative_to(self.state) / "analysis/sites/row-000002/proposal.pdf"
            try:
                sha = pdf_hash(self.state, path)
            except (OSError, ValueError):
                continue
            self.proposals[sha].append(path)

    def resolve(self, original, binding, site_url, recipient):
        sha = original.get("sha256")
        if (not isinstance(sha, str) or not SHA.fullmatch(sha) or not binding
                or original.get("attachment_bound") is not True
                or any(not original.get(key) or original[key] != binding.get(key)
                       for key in ("account_id", "document_id", "attachment_id"))
                or sha != binding.get("proposal_sha256") or not binding.get("source_id")
                or not binding.get("recipient") or not binding.get("site_url")):
            return "proposal_dossier_binding_missing", None
        try:
            url = canonical_url(site_url)
            if (canonical_url(binding["site_url"]) != url
                    or binding["recipient"].strip().casefold() != recipient):
                return "proposal_dossier_identity_conflict", None
        except (CollectionError, TypeError, AttributeError):
            return "proposal_dossier_identity_conflict", None
        paths = self.proposals.get(sha)
        if not paths:
            return "proposal_dossier_files_missing", None
        records, issues = [], set()
        for path in paths:
            base = path.parent
            dossier = base / "dossier"
            manifest = dossier / "collection.json"
            try:
                review = json.loads(read_file(self.state, base / "review.json", 1_000_000))
                packet_meta = json.loads(read_file(self.state, base / "packet.json", 8_000_000))
                manifest_raw = read_file(self.state, manifest, 20_000_000)
                manifest_sha = hashlib.sha256(manifest_raw).hexdigest()
                published = review["control_center"]
                if (pdf_hash(self.state, path) != sha or published["hashes"]["pdf"] != sha
                        or published["domain"] != host(url) or published["job_id"] != path.parts[0]
                        or canonical_url(json.loads(manifest_raw)["target_url"]) != url
                        or packet_meta["manifest_sha256"] != manifest_sha
                        or review["packet_sha256"] != packet_meta["sha256"]
                        or hashlib.sha256(packet_meta["payload"].encode()).hexdigest() != packet_meta["sha256"]):
                    issues.add("proposal_dossier_evidence_conflict")
                    continue
                _, verified_sha = verify_dossier(self.state / dossier, allow_site_freshness=True)
                if verified_sha != manifest_sha:
                    issues.add("proposal_dossier_evidence_conflict")
                    continue
            except FileNotFoundError:
                issues.add("proposal_dossier_files_missing")
            except (CollectionError, OSError, ValueError, TypeError, KeyError, AttributeError):
                issues.add("proposal_dossier_integrity_unverified")
            else:
                records.append(dict(path=manifest.as_posix(), sha256=manifest_sha,
                                    job_id=published["job_id"], site_url=url,
                                    proposal_sha256=sha, packet_sha256=packet_meta["sha256"],
                                    email_id=original["email_id"], account_id=original["account_id"],
                                    document_id=original["document_id"],
                                    attachment_id=original["attachment_id"],
                                    source_id=binding["source_id"]))
        if (len({(r["sha256"], r["packet_sha256"]) for r in records}) > 1
                or "proposal_dossier_evidence_conflict" in issues or records and issues):
            return "proposal_dossier_evidence_conflict", None
        if issues:
            return sorted(issues)[0], None
        return "matched", records[0]
