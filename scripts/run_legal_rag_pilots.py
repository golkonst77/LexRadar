"""Generate isolated second-touch review bundles from saved dossiers."""

import argparse
import errno
import hashlib
import json
from datetime import date, datetime
from pathlib import Path
from tempfile import mkdtemp
from time import monotonic
from zoneinfo import ZoneInfo

from lexradar.legal_red_team import APPROVED_COVER, APPROVED_TEMPLATE, CHECKLIST_TEMPLATE, generate

# Dossier and sent proposal identities from pilot-second-touch/README.md.
PILOTS = {
    "dom-clinic.ru": ("14b2432387674712854d4234b6852b36", "2026-11-04",
                     "Медицинский центр «Дом-Клиник»",
                     "0c3ae8b89e3bb83c83ed1413cde456bcde08c976b1ca5ae1deb5d806d649cbf9"),
    "innovation-clinic.ru": ("e8fb371332474b7b88411df2cbdbc90b", "2026-11-03",
                            "Инновация Клиник",
                            "2088108ed7232199a7ffa4f355f54640309da0e38f090a8b6d87a8784f469ab0"),
    "sun-clinic.ru": ("5b150436166f4936a8f92f3271ca2651", "2026-11-03",
                      "Клиника «Солнечная» на Ставропольской",
                      "91610281f0e36304f6ee1a9274877d7200acd5a494b17b80c65950af7e5cdbcf"),
}

# Additional dossier-only controls. There is no confirmed previous send in these inputs.
ADDITIONAL = {
    "lucky-boy.ru": "ed41469114934da1b1e80e4bfd435042",
    "lokibarbershop.ru": "29c6715930f840319aa78e73d6efa826",
    "lrclinic.ru": "a99934f75c5d490b9f027309059c9c09",
    "medica-nsk.clinic": "2baceebfb24240739e0cac7650421956",
    "medlasclinic.ru": "e220f34c011147468fa18603f3a68abc",
}


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="Parent directory for a fresh private run")
    parser.add_argument("--domain", action="append", choices=(*PILOTS, *ADDITIONAL),
                        help="Generate only this dossier. Repeat for multiple domains.")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    private = (args.output or root / ".private-pilots").resolve()
    private.mkdir(mode=0o700, parents=True, exist_ok=True)
    output = Path(mkdtemp(prefix="legal-rag-acceptance-", dir=private))
    print(output, flush=True)
    as_of = datetime.now(ZoneInfo("Europe/Moscow")).date()
    templates = {path.name: sha(path) for path in (APPROVED_TEMPLATE, APPROVED_COVER, CHECKLIST_TEMPLATE)}
    rows = []
    rag_cache = {}
    pilots = {**PILOTS, **{domain: (job, None, None, None) for domain, job in ADDITIONAL.items()}}
    for domain, (job, sent, account, expected_pdf) in pilots.items():
        if args.domain and domain not in args.domain:
            continue
        started = monotonic()
        folder = output / domain
        dossier = root / ".control-center-state" / job / "analysis/sites/row-000002/dossier"
        proposal = dossier.parent / "proposal.pdf"
        bundle = folder
        try:
            previous, sent_date = None, None
            if expected_pdf is not None:
                if sha(proposal) != expected_pdf:
                    raise ValueError("saved_proposal_hash_mismatch")
                sent_date = date.fromisoformat(sent)
                if sent_date > as_of:
                    raise ValueError("saved_send_date_in_future")
                if (as_of - sent_date).days >= 15:
                    previous = dict(kind="sent_proposal", path=proposal.as_uri(), sha256=expected_pdf)
            sources = dict(account_name=account, templates=templates,
                           dossier=dict(path=str(dossier.relative_to(root)), sha256=sha(dossier / "collection.json")))
            bundle = generate(dossier, f"https://{domain}", APPROVED_COVER, root / "examples/legal-registry.json",
                              folder, as_of, None,
                              confirmed=(sent_date, previous), sources=sources, rag_cache=rag_cache)
            validation = json.loads((bundle / "validation.json").read_text())
        except (OSError, ValueError, KeyError, TypeError) as exc:
            folder.mkdir(exist_ok=True)
            validation = dict(status="HOLD", mockup_ready=False, client_release_allowed=False,
                              dsn_send_allowed=False if domain == "sun-clinic.ru" else None,
                              program_validation="NOT_TESTED",
                              blockers=[type(exc).__name__], timings_seconds={})
            (folder / "validation.json").write_text(json.dumps(validation, indent=2) + "\n", encoding="utf-8")
        protocol_path = bundle / "legal-rag-protocol.json"
        protocol = json.loads(protocol_path.read_text()) if protocol_path.exists() else {}
        searches = protocol.get("searches", [])
        if protocol.get("os_errno") in {errno.EPERM, errno.EACCES}:
            rag = "NOT_TESTED"
        elif protocol.get("error_stage") == "rag":
            rag = "HOLD"
        elif (protocol.get("norm_gaps") or protocol.get("sanction_gaps")
              or any(s["status"] in {"HOLD", "REJECTED", "UNAVAILABLE"} for s in searches)):
            rag = "WARN"
        else:
            rag = "PASS" if any(s["status"] == "PASS" for s in searches) else "NOT_TESTED"
        elapsed = round(monotonic() - started, 3)
        rows.append(dict(
            domain=domain, status=validation["status"], rag=rag,
            error=protocol.get("error"), error_stage=protocol.get("error_stage"),
            os_errno=protocol.get("os_errno"),
            validation=validation["program_validation"],
            pdf=("PASS" if validation["mockup_ready"] else
                 "HOLD" if "html_pdf_render_failed" in validation["blockers"] else "NOT_TESTED"),
            blockers=validation["blockers"], warnings=validation.get("warnings", []),
            excluded=protocol.get("excluded", {}),
            norm_gaps=protocol.get("norm_gaps", {}), sanction_gaps=protocol.get("sanction_gaps", {}),
            timings_seconds={**validation["timings_seconds"], "total": elapsed},
            bundle=str(bundle.relative_to(output)),
        ))
    (output / "results.json").write_text(json.dumps(rows, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    lines = ["| Dossier | RAG | Проверка | PDF | Итог | RAG с | Проверка с | PDF с | Всего с |",
             "|---|---|---|---|---|---:|---:|---:|---:|"]
    for row in rows:
        times = [str(value) if value is not None else "—"
                 for value in (row["timings_seconds"].get(stage)
                               for stage in ("rag", "validation", "pdf", "total"))]
        lines.append("| " + " | ".join([row[key] for key in
                     ("domain", "rag", "validation", "pdf", "status")] + times) + " |")
    lines.extend(["", "PASS — этап проверен. WARN — частичные пробелы в источниках.",
                  "HOLD — блокировка или недостаточно оснований.",
                  "NOT_TESTED — этап не выполнялся или недоступен в среде.", "", "## Причины HOLD", ""])
    for row in rows:
        reasons = ", ".join(dict.fromkeys([*row["blockers"], *row["excluded"].values()]))
        detail = f" ({row['error']})" if row["error"] else ""
        lines.append(f"- [{row['domain']}]({row['bundle']}/validation.json) — {reasons}{detail}.")
    (output / "PILOTS.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(" ".join(f'{stage.upper()} {sum(row[stage] == "PASS" for row in rows)}/{len(rows)}'
                   for stage in ("rag", "validation", "pdf")), flush=True)
    return 1 if any(row["pdf"] != "PASS" for row in rows) else 0


if __name__ == "__main__":
    raise SystemExit(main())
