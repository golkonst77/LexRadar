"""Render a local industry review PDF from JSON using the installed Chromium."""

import argparse
import json
import shutil
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape
from pypdf import PdfReader

from lexradar.pdf_export import write_html_pdf

TEMPLATES = Path(__file__).resolve().parents[1] / "approved-templates"


def render(review: dict, output: Path) -> None:
    datetime.strptime(review["updated"], "%d.%m.%Y")
    if review["legal_status"] not in {"HOLD", "APPROVED"}:
        raise ValueError("legal_status must be HOLD or APPROVED")
    if review["legal_status"] == "APPROVED":
        if not review["approved_by"].strip():
            raise ValueError("APPROVED requires approved_by")
        datetime.strptime(review["approved_on"], "%d.%m.%Y")
    if not 3 <= len(review["cases"]) <= 4:
        raise ValueError("An industry review requires three or four cases")
    for case in review["cases"]:
        if not case["sources"]:
            raise ValueError("Every case requires a source")
        for source in case["sources"]:
            url = urlsplit(source["url"])
            if url.scheme != "https" or not url.hostname or url.username is not None:
                raise ValueError("Source URLs must use HTTPS and have no credentials")

    environment = Environment(
        loader=FileSystemLoader(TEMPLATES),
        autoescape=select_autoescape(),
        undefined=StrictUndefined,
    )
    html = environment.get_template("Industry_Review_v1.0.html").render(**review)
    with TemporaryDirectory() as directory:
        draft = Path(directory) / "review.pdf"
        write_html_pdf(html, draft, proposal_print_style=False)
        if not 1 <= len(PdfReader(draft).pages) <= 2:
            raise ValueError("The PDF must fit on one or two A4 pages")
        with draft.open("rb") as source, output.open("xb") as target:
            shutil.copyfileobj(source, target)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("content", type=Path, help="Industry review JSON")
    parser.add_argument("output", type=Path, help="Path to a new PDF file")
    args = parser.parse_args()
    render(json.loads(args.content.read_text(encoding="utf-8")), args.output)


if __name__ == "__main__":
    main()
