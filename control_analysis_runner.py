"""Invoke the existing real rules engine, without paid transport or CRM."""
import hashlib
import json
import re
import shutil
import sys
from datetime import date
from functools import partial
from html import escape
from pathlib import Path

from control_analysis import ENGINE, target


INTRODUCTION = (
    'Мы провели бесплатный предварительный юридический анализ сайта вашей организации '
    'и обнаружили признаки несоответствия требованиям законодательства о персональных данных. '
    'По результатам анализа подготовили для вас индивидуальное коммерческое предложение.'
)


def recipient(name):
    name = ' '.join((name or '').split())
    name = re.sub(r'^(?:ООО|ПАО|НАО|ОАО|ЗАО|АО|ИП)\s+', '', name, flags=re.I)
    quotes = '«»„“”"'
    if name and name[:1] in quotes and name[-1:] in quotes:
        name = name[1:-1].strip()
    clinic = re.match(r'^клиника(?:\s+|$)', name, re.I)
    kind = 'клиники' if clinic else 'организации'
    if clinic:
        name = name[clinic.end():].strip()
        if name and name[:1] in quotes and name[-1:] in quotes:
            name = name[1:-1].strip()
    # Normalize paired internal quotes without changing the brand words.
    name = re.sub(r'[«„“"]([^«»„“”"]+)[»“”"]', r'«\1»', name)
    return 'Руководителю ' + kind + (' „' + name + '“' if name else '')


def personalize(page, name, introduction=INTRODUCTION):
    from lexradar.client_proposal import PERSONALIZATION

    # Apply commercial copy before the external engine renders the PDF.
    page = page.replace("ПростоБюро", "GØL Web Studio").replace("01.11.2026", "30.11.2026")
    fields = list(PERSONALIZATION.finditer(page))
    if len(fields) != 3:
        raise ValueError('Unexpected proposal personalization fields')
    field = fields[1]
    page = page[:field.start(2)] + escape(recipient(name)) + page[field.end(2):]
    # Word splits the approved introduction across spans and line breaks.
    paragraphs = re.compile(r'<p\b[^>]*>(?:(?!</p>).)*?</p>', re.S | re.I)
    matches = [m for m in paragraphs.finditer(page) if re.search(
        r'В\s+рамках\s+программы\s+лояльности', re.sub(r'<[^>]+>', '', m[0]))]
    if len(matches) != 1:
        raise ValueError('Unexpected proposal introduction')
    match = matches[0]
    opening = re.match(r'<p\b[^>]*>', match[0], re.I)[0]
    style = re.search(r'<span\b[^>]*>', match[0], re.I)
    body = (style[0] + introduction + '</span>') if style else introduction
    return page[:match.start()] + opening + body + '</p>' + page[match.end():]


RISK_INTRODUCTION = (
    'Мы провели предварительный юридический анализ сохранённых материалов сайта. '
    'Ниже — наблюдения и потенциальные риски, которые предлагаем проверить.'
)
COOKIE_RISK_TITLE = 'COOKIE И ВЕБ-АНАЛИТИКА'
COOKIE_NOTICE = re.compile(r'согласи[а-яё]*[^<>.!?]{0,120}(?:cookies?|куки)', re.I)
METRIKA = re.compile(rb'//mc\.yandex\.ru/(?:metrika/(?:watch|tag)\.js|watch/\d+)\b')
COOKIE_OBSERVATION = (
    'В сохранённой разметке есть уведомление, связывающее согласие с использованием cookie.',
    'Проверить, какие cookie используются, когда они устанавливаются и как посетитель управляет выбором.',
)
METRIKA_OBSERVATION = (
    'В сохранённой разметке есть ссылка на счётчик Яндекс Метрики.',
    'Проверить, загружается ли счётчик, какие данные он обрабатывает и как это описано на сайте.',
)


def cookie_observations(raw):
    if COOKIE_NOTICE.search(raw.decode('utf-8', errors='replace')):
        yield COOKIE_OBSERVATION
    if METRIKA.search(raw):
        yield METRIKA_OBSERVATION


def risk_blocks(packet, findings, opportunities):
    from lexradar.client_proposal import proposal_opportunities
    from lexradar.proposal_rules import inspect_form_signals

    blocks = {}

    def add(number, title, fact, check):
        block = blocks.setdefault(number, {'title': 'ПОТЕНЦИАЛЬНЫЙ РИСК. ' + title, 'paragraphs': []})
        paragraph = fact + ' ' + check
        if paragraph not in block['paragraphs'] and len(block['paragraphs']) < 2:
            block['paragraphs'].append(paragraph)

    forms = 'ФОРМЫ ЗАПИСИ И ОБРАТНОЙ СВЯЗИ'
    consent = 'СОГЛАСИЕ НА ОБРАБОТКУ ПЕРСОНАЛЬНЫХ ДАННЫХ'
    for finding in findings:
        for proof in finding['evidence']:
            if finding['rule_id'] == 6 and proof.get('field'):
                add(2, forms, 'В сохранённой форме есть поле для описания причины обращения или жалоб.',
                    'Проверить, могут ли в него вводить сведения о здоровье и как обрабатываются такие данные.')
            if finding['rule_id'] == 3 and proof.get('form_check') == 'name_contact_consent':
                add(3, consent, 'В сохранённой форме есть поля имени и контактных данных.',
                    'Проверить механизм получения согласия, если оно требуется для этой формы.')

    candidates = [item for item in opportunities
                  if item['id'].startswith(('commercial-form-', 'commercial-service-'))]
    for fact, check in proposal_opportunities(candidates, packet):
        if fact.startswith('В сохранённой разметке есть подключение Яндекс Метрики'):
            add(4, COOKIE_RISK_TITLE, fact, check)
        elif fact.startswith('В сохранённой статической форме'):
            add(2, forms, 'В сохранённой разметке обнаружена форма обращения или записи.',
                'Проверить, какие данные запрашивает форма и как посетителя информируют об их обработке.')

    evidence = {item.id: item for item in packet.data.evidence if item.available}
    for signal in inspect_form_signals(packet):
        if not signal.get('artifacts'):
            continue
        if (signal['signal'] == 'form_information' and signal['personal_fields']
                and not signal['links'] and signal['status'] == 'НА РУЧНУЮ ПРОВЕРКУ'):
            add(2, forms, 'В сохранённой форме с персональными полями не найдено связанное пояснение об обработке данных.',
                'Проверить, какую информацию видит посетитель перед отправкой.')
        if (signal['signal'] == 'preset_consent' and signal['checked'] is True
                and signal['consent_kind'] in {'personal_data', 'policy_acknowledgment'}):
            add(3, consent, 'В сохранённой разметке формы отмечен флажок, связанный с персональными данными или политикой.',
                'Проверить исходное состояние элемента и порядок получения согласия.')

    for page in packet.data.pages:
        if page.http_status != 200 or page.evidence_id not in evidence:
            continue
        for artifact in evidence[page.evidence_id].artifacts:
            if artifact.kind != 'html':
                continue
            raw = (packet.source_root / artifact.path).read_bytes()
            if hashlib.sha256(raw).hexdigest() != artifact.sha256:
                raise ValueError('Saved HTML changed after packet validation')
            for fact, check in cookie_observations(raw):
                add(4, COOKIE_RISK_TITLE, fact, check)
        if 4 in blocks and len(blocks[4]['paragraphs']) == 2:
            break
    return blocks


def prepare_proposal(original, row, packet, directory):
    from playwright.sync_api import Error as PDFError
    from lexradar import client_proposal, mvp_batch
    from lexradar.pdf_export import write_html_pdf
    from lexradar.proposal_rules import NoProposalTriggers

    name = row['input'].get('company_name', '')
    original_render = mvp_batch.render_client
    attempted = {}

    def render(*args, **kwargs):
        attempted.update(findings=args[1], opportunities=kwargs['commercial_opportunities'])
        return personalize(original_render(*args, **kwargs), name)

    mvp_batch.render_client = render
    try:
        try:
            if result := original(row, packet, directory):
                return result
        except NoProposalTriggers:
            pass
    finally:
        mvp_batch.render_client = original_render

    saved_review = {}
    if not attempted:
        saved_review = json.loads((directory / 'review.json').read_text(encoding='utf-8'))
        attempted.update(findings=saved_review['findings'],
                         opportunities=saved_review['commercial_opportunities'])
    findings, opportunities = attempted['findings'], attempted['opportunities']
    blocks = risk_blocks(packet, findings, opportunities)
    review = dict(
        saved_review, qualification='HOLD',
        reason='commercial_risk_draft_requires_review' if blocks else 'no_observed_commercial_risk',
        packet_sha256=packet.sha256, findings=findings, commercial_opportunities=opportunities,
        commercial_risk_blocks=sorted(blocks), analysis_limitations=list(packet.limitations),
        pdf_ready=False, manual_approval=None, automatic_send_allowed=False,
        client_release_allowed=False, sent=False,
    )
    if not blocks:
        mvp_batch.write_json(directory / 'review.json', review)
        return []

    from src.lexradar.client_proposal import render_template

    page = render_template(
        {'name': name, 'url': row['url'], 'recipient': recipient(name)},
        {'date': row['input'].get('date', '').strip() or date.today().strftime('%d.%m.%Y')},
        packet, dict(sorted(blocks.items())), template_path=client_proposal.APPROVED_TEMPLATE,
        template_sha256=client_proposal.APPROVED_SHA256,
    )
    page = personalize(page, name, RISK_INTRODUCTION)
    (directory / 'proposal.html').write_text(page, encoding='utf-8')
    try:
        write_html_pdf(page, directory / 'proposal.pdf')
        review['pdf_ready'] = True
    except (PDFError, OSError) as exc:
        review['pdf_error'] = str(exc)
    mvp_batch.write_json(directory / 'review.json', review)
    return list(blocks)


def repass(url, name, root, sources):
    from lexradar import mvp_batch as batch
    from lexradar.collector.network import CollectionError

    directory = root / 'sites/row-000002'
    directory.mkdir(parents=True)
    dossier = directory / 'dossier'
    unusable = False
    for source in sources:
        try:
            source = batch.safe_path(Path(source))
            if not (source / 'collection.json').is_file():
                continue
            unusable = True
            files = batch.snapshot(source)
            shutil.copytree(source, dossier, symlinks=True)
            if batch.snapshot(dossier) != files:
                raise ValueError('Saved dossier changed during copying')
            packet = batch.load_packet(dossier, 20_000_000)
            if (target(str(packet.data.target_url))[1] != target(url)[1]
                    or not any(e.available for e in packet.data.evidence)):
                raise ValueError('No matching usable evidence')
        except (OSError, ValueError, CollectionError):
            unusable = True
            if dossier.exists():
                shutil.rmtree(dossier)
            continue
        break
    else:
        return 4 if unusable else 3

    row = dict(line=2, url=url, input=dict(company_name=name), mode='repass',
               directory=str(directory.relative_to(root)), dossier=str(dossier),
               source_job=source.parents[3].name, cost_usd='0', ai_calls=0)
    batch.write_json(directory / 'packet.json', dict(sha256=packet.sha256,
                     manifest_sha256=packet.manifest_sha256, payload=packet.payload))
    blocks = prepare_proposal(batch.write_prepared_proposal, row, packet, directory)
    review = json.loads((directory / 'review.json').read_text(encoding='utf-8'))
    row.update(status='SUCCESS' if blocks else 'SKIPPED',
               qualification=review['qualification'], reason=review['reason'],
               files=batch.snapshot(directory))
    if blocks:
        row['proposal'] = str((directory / 'proposal.html').relative_to(root))
    batch.export(root, dict(mode='repass', rows=[row], automatic_send_allowed=False,
                            client_release_allowed=False))
    return 0


def main():
    sys.path.insert(0, str(ENGINE / 'src'))
    import lexradar.mvp_batch as batch

    if sys.argv[1] == '--repass':
        return repass(sys.argv[2], sys.argv[3], Path(sys.argv[4]), sys.argv[5:])

    original = batch.write_prepared_proposal
    batch.write_prepared_proposal = partial(prepare_proposal, original)
    try:
        state = batch.run(Path(sys.argv[1]), Path(sys.argv[2]), mode='prepare', max_sites=1,
                          max_ai_calls=0, allow_site_collection=True, ignore_robots=False)
    finally:
        batch.write_prepared_proposal = original
    row = state['rows'][0]
    print(json.dumps({'status': row['status'], 'reason': row.get('reason'),
                      'stages': row.get('stages', [])}, ensure_ascii=False), flush=True)
    if row['status'] == 'SKIPPED' and row.get('qualification') == 'HOLD':
        return 0
    return 0 if 'evidence_packet:SUCCESS' in row.get('stages', []) and row['status'] != 'ERROR' else 1


if __name__ == '__main__':
    raise SystemExit(main())
