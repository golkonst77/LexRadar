"""Render the reference checklist data offline with the project's Chromium exporter."""

import argparse
from itertools import cycle, islice
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

from lexradar.pdf_export import write_html_pdf

TEMPLATES = Path(__file__).resolve().parents[1] / "approved-templates"
AUDIT_DATE = "02.11.2026"
SITE = "https://doctorlemberg.ru/"
DEMO_FINDINGS = [
    {
        "title": "Доступность документа рядом с формой",
        "priority": "Высокий",
        "observation": "При аудите ссылка на документ рядом с формой была недоступна.",
        "source": f"{SITE}rules/ · {AUDIT_DATE}",
        "actions": (
            "Проверить назначение ссылки и доступность документа. При необходимости "
            "восстановить ссылку и обеспечить доступ к применимым документам до отправки формы."
        ),
        "acceptance_criterion": (
            "Ссылка открывается без ошибки, документ соответствует форме и доступен пользователю."
        ),
        "owner": "Юрист и веб-мастер",
    },
    {
        "title": "Настройка поля согласия",
        "priority": "Высокий",
        "observation": "В сохранённой форме поле согласия отмечено по умолчанию.",
        "source": f"{SITE} · {AUDIT_DATE}",
        "actions": (
            "Проверить правовое основание обработки. Если применяется согласие, настроить "
            "его отдельное осознанное подтверждение и фиксацию волеизъявления."
        ),
        "acceptance_criterion": (
            "Порядок получения согласия соответствует выбранному основанию, пользователь "
            "может совершить самостоятельное действие, результат фиксируется."
        ),
        "owner": "Юрист и веб-мастер",
    },
]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="Path to a new PDF file")
    parser.add_argument("--count", type=int, default=len(DEMO_FINDINGS), help="Number of sample findings")
    args = parser.parse_args()
    if args.count < 1:
        parser.error("--count must be positive")
    environment = Environment(
        loader=FileSystemLoader(TEMPLATES),
        autoescape=select_autoescape(),
        undefined=StrictUndefined,
    )
    html = environment.get_template("Checklist_v1.0.html").render(
        organization="Стоматология доктора Лемберга",
        site=SITE,
        audit_date=AUDIT_DATE,
        findings=islice(cycle(DEMO_FINDINGS), args.count),
    )
    write_html_pdf(html, args.output, proposal_print_style=False)


if __name__ == "__main__":
    main()
