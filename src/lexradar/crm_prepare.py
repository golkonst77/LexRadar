"""Prepare review materials; explicit web continuation can prepare unscheduled drafts."""
import argparse
import base64
import fcntl
import hashlib
import json
import re
import time
import unicodedata
from collections import Counter
from datetime import date
from pathlib import Path

from . import espo_export as espo
from .crm_networks import main_domain, network_keys, select_networks


def digest(data):
    return hashlib.sha256(data).hexdigest()


def materials(row, root):
    for field in ('dossier', 'letter_text'):
        if not isinstance(row.get(field), str) or not row[field].strip():
            raise espo.Hold('Missing ' + field)
    data, sha = espo.validate({**row, 'export_approved': True, 'email': '', 'phones': []}, root)
    if sha != row.get('pdf_sha256'):
        raise espo.Hold('PDF differs from recorded SHA-256')
    result = [{'path': str((root / row['pdf_path']).resolve()), 'sha256': sha,
               'data': data, 'pdf': True}]
    dossier = root / row['dossier']
    if not dossier.is_dir():
        result.append({'path': str(dossier.resolve()), 'error': 'Dossier directory missing'})
        return result
    for path in sorted(dossier.rglob('*')):
        if path.is_file():
            try:
                content = path.read_bytes()
                result.append({'path': str(path.resolve()), 'sha256': digest(content), 'data': content})
            except OSError:
                result.append({'path': str(path), 'error': 'Unreadable evidence file'})
    return result


def identity_text(value):
    value = ''.join(c for c in unicodedata.normalize('NFKC', value)
                    if unicodedata.category(c) != 'Cf' and c != '\u034f')
    value = re.sub(r'[«»“”„‟‹›]', '"', value)
    for full, short in (
        ('общество с ограниченной ответственностью', 'ООО'),
        ('публичное акционерное общество', 'ПАО'),
        ('непубличное акционерное общество', 'НАО'),
        ('закрытое акционерное общество', 'ЗАО'),
        ('открытое акционерное общество', 'ОАО'),
        ('акционерное общество', 'АО'),
    ):
        value = re.sub(r'\b' + r'\s+'.join(full.split()) + r'\b', short, value, flags=re.I)
    return re.sub(r'\b(ООО|АО|ПАО|НАО|ЗАО|ОАО|ГБУЗ|ГАУЗ)\s*(?=")', r'\1 ', value, flags=re.I)


def identity_name(value):
    return ' '.join(identity_text(value).replace('"', '').casefold().split())


class IdentityHold(espo.Hold):
    pass


class MissingPageEvidence(FileNotFoundError):
    pass


def identify(row, root, entry, *, clinic_account=False):
    """Use saved same-host captures, never audit conclusions or brand similarity."""
    def domain(url):
        return espo.website_domain(url).encode('idna').decode('ascii')

    host = domain(row['website'])
    dossier = root / row['dossier']
    path = dossier / 'collection.json'
    owner_names, site_operators, aliases = set(), set(), {}
    evidence, names, identifiers = [], {}, {'inn': set(), 'ogrn': set()}
    if path.exists():
        collection = json.loads(path.read_text())
        if domain(collection.get('target_url')) != host:
            raise IdentityHold('Dossier target domain differs from manifest')
        pages = [{k: v for k, v in page.items() if k != 'reviewed_pdf'}
                 for page in collection.get('pages', [])]
        # Scanned statements are transcribed only after visual review, pinned to PDF bytes.
        reviewed = json.loads(Path(__file__).with_name('crm_identity_documents.json').read_text())
        for document in collection.get('documents', []):
            sha = document.get('reading', {}).get('source_sha256')
            statement = reviewed.get(sha)
            if (not statement or document.get('http_status') != 200 or
                    domain(document.get('final_url')) != host):
                continue
            eid = document.get('evidence_id', '')
            if not re.fullmatch(r'document-[0-9]+', eid):
                raise IdentityHold('Invalid saved document evidence ID')
            pdf = dossier / 'artifacts' / (eid + '.pdf')
            if digest(pdf.read_bytes()) != sha:
                raise IdentityHold('Saved document hash mismatch')
            if host != statement['host']:
                raise IdentityHold('Reviewed document domain mismatch')
            pages.append({'final_url': document['final_url'], 'http_status': 200,
                          'reviewed_pdf': str(pdf), 'text': statement['quote'],
                          'page': statement['page'], 'section': statement['section'],
                          'reading': {'source_sha256': sha}})
        for page in pages:
            url = page.get('final_url', '')
            if page.get('http_status') != 200 or domain(url) != host:
                continue
            eid = page.get('evidence_id', '')
            if page.get('reviewed_pdf'):
                original = Path(page['reviewed_pdf'])
            else:
                if not re.fullmatch(r'page-[0-9]+', eid):
                    raise IdentityHold('Invalid saved page evidence ID')
                original = dossier / 'artifacts' / (eid + '.html')
                text_file = dossier / 'artifacts' / (eid + '.txt')
                try:
                    if (digest(original.read_bytes()) != page.get('reading', {}).get('source_sha256') or
                            text_file.read_text() != page.get('text')):
                        raise IdentityHold('Saved page hash/text mismatch: ' + url)
                except FileNotFoundError as exc:
                    raise MissingPageEvidence(eid) from exc
            text = identity_text(page['text'])
            # Only an explicit parenthesized short legal name establishes an alias.
            for full, short in re.findall(
                    r'(ООО\s*"[^"\n]{1,150}")\s*\(\s*(ООО\s*"[^"\n]{1,150}")', text, re.I):
                aliases[identity_name(short)] = identity_name(full)
            matches = list(re.finditer(r'\b(?:ООО|АО|ПАО|НАО|ЗАО|ОАО|ГБУЗ|ГАУЗ)\s*"[^"\n]{1,150}"', text, re.I))
            contractor_list = False
            candidate_text = []
            end = 0
            for index, match in enumerate(matches):
                name = match.group()
                before = text[end:match.start()]
                after_end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
                after = text[match.end():after_end]
                # A processor list can span several companies and their requisites.
                if re.search(r'лиц.{0,100}по поручению|по поручению.{0,100}лиц', before[-500:], re.I):
                    contractor_list = True
                elif re.search(r'оператор вправе|общая информация о медицинской организации|владелец сайта', before, re.I):
                    contractor_list = False
                local_before = before[-240:]
                service = re.search(
                    r'(?:аналитическ|техническ|сторонн).{0,60}сервис|'
                    r'сервис.{0,60}(?:аналитик|предоставля|разработан)|'
                    r'разработчик сайта|хостинг.провайдер', local_before, re.I)
                service = service or re.search(
                    r'^\s*[,—–-]?\s*(?:предоставляет.{0,80}(?:сервис|аналитик)|'
                    r'разработчик сайта|провайдер|оператор сервиса)', after, re.I)
                service = service or re.search(
                    r'веб[ -]анал[иі]з|веб[ -]аналитик|сервис.{0,100}реклам|'
                    r'пиксель|рекламодател|подрядчик|полученные данные хранятся у',
                    before[-600:], re.I)
                service = service or re.search(
                    r'данными со следующими организациями|'
                    r'о страховых медицинских организациях|'
                    r'участие в (?:мастер-классе|семинаре|конгрессе)[^.;]{0,180}\(\s*$',
                    before[-400:], re.I)
                if re.search(r'(?:владелец сайта|оператор сайта|©)[^.;]{0,80}$', local_before, re.I):
                    contractor_list = False
                    service = None
                if re.search(r'лицензи[яи].{0,80}медицинск|оказани[ея].{0,60}медицинск', after[:240], re.I):
                    contractor_list = False
                    service = None
                excluded = contractor_list or bool(service)
                context = local_before[-160:] + name + after[:160]
                role = 'contractor' if excluded else 'identity_candidate'
                if not excluded:
                    names[identity_name(name)] = name
                    if (re.search(r'оператор[^.;]{0,80}$', local_before, re.I) and
                            any(domain(u.rstrip('.,);')) == host
                                for u in re.findall(r'https?://[^\s<>]+', text))):
                        site_operators.add(identity_name(name))
                    candidate_text.append((before if index == 0 else '') + name + after)
                    if re.search(r'©|оператор|администраци|медицинской организации|веб[–-]сервис|принадлеж|собственност', context, re.I):
                        owner_names.add(identity_name(name))
                evidence.append({'url': url, 'path': str(original.resolve()),
                                 'sha256': digest(original.read_bytes()), 'name': name, 'role': role,
                                 'quote': local_before[-80:] + name + after[:160],
                                 **({'page': page['page'], 'section': page['section'],
                                     'transcription': page['text']} if page.get('reviewed_pdf') else {})})
                end = match.end()
            for field, pattern in {'inn': r'ИНН\s*[:№]?\s*(\d{10}(?:\d{2})?)(?!\d)',
                                   'ogrn': r'ОГРН(?:ИП)?\s*[:№]?\s*(\d{13}(?:\d{2})?)(?!\d)'}.items():
                identifiers[field].update(re.findall(pattern, ''.join(candidate_text) if matches else text, re.I))
    for short, full in aliases.items():
        if short != full and short in names and full in names:
            del names[short]
            if short in owner_names:
                owner_names.add(full)
            if short in site_operators:
                site_operators.add(full)
    try:
        if len(names) > 1 or any(len(values) > 1 for values in identifiers.values()):
            raise IdentityHold('Multiple legal entities/requisites in saved site: ' + '; '.join(names.values()))
        for field, values in identifiers.items():
            if row.get(field) and values and str(row[field]) not in values:
                raise IdentityHold('Manifest ' + field + ' conflicts with saved site')
        requested = identity_name(row['company_name'])
        if names:
            legal, name = next(iter(names.items()))
            if legal not in owner_names:
                raise IdentityHold('Legal name mentioned without site owner/operator evidence: ' + name)
            core = re.sub(r'^(ооо|ао|пао|нао|зао|оао|гбуз|гауз) ', '', legal)
            documented_operator = (legal in site_operators and
                                   all(len(v) == 1 for v in identifiers.values()) and
                                   not re.search(r'^(?:ооо|ао|пао|нао|зао|оао|гбуз|гауз)\b|филиал|на улице|на ул\.|на проспекте', requested))
            if requested not in (legal, core) and not documented_operator:
                raise IdentityHold('Manifest name/branch not linked to legal entity: ' + name)
            return {'verified': True, 'method': 'saved_site', 'company_name': name, 'legal_name': name,
                    'brand_name': row['company_name'],
                    'evidence': evidence, 'identifiers': {k: sorted(v) for k, v in identifiers.items()}}
        previous = entry.get('result', {})
        if previous.get('identity_verified') is True and entry.get('account_id'):
            if previous.get('identity', {}).get('method') == 'manual':
                return previous['identity']
            return {'verified': True, 'method': 'saved_verified_binding',
                    'company_name': row['company_name'], 'account_id': entry['account_id']}
        if row.get('identity_verified') is True:
            return {'verified': True, 'method': 'manual', 'company_name': row['company_name']}
        raise IdentityHold('No legal identity evidence on saved same-domain pages')
    except IdentityHold as exc:
        if not clinic_account:
            raise
        return {'verified': False, 'method': 'clinic_domain',
                'company_name': row['company_name'], 'brand_name': row['company_name'],
                'legal_name': None, 'legal_entity_status': 'unconfirmed',
                'reason': str(exc), 'evidence': evidence,
                'identifiers': {}, 'legal_candidates': list(names.values())}


# Fixed Account fields used by the Control Center transfer. Document and Email
# payloads and their read-back verification live in Exporter.
WEB_DEFINITIONS = {'Account': {'fields': {
    'emailAddress': {'type': 'email'},
    'phoneNumber': {'type': 'phone'},
    'cSegment': {'type': 'enum', 'options': ['Не определено']},
}}}
WEB_LETTER = 'Account only: подтверждённый READY из Control Center'


def binding_key(row, items):
    binding = {'host': espo.website_domain(row['website']), 'company': row['company_name'],
               'materials': items, 'letter': row['letter_text']}
    return digest(json.dumps(binding, sort_keys=True, ensure_ascii=False).encode())


RETRY_INTERVAL = 15 * 60


def uncertain_write(entry, draft):
    return any(step.get('pending') and not step.get('id')
               for item in (entry, draft) for step in item.get('steps', {}).values())


def verified_recipient(row):
    return (row.get('recipient_verified') is True
            and row.get('retry_contact_verified', True) is True
            and bool(espo.ADDRESS.fullmatch(row.get('email') or '')))


def web_retry_stage(entry, draft):
    if entry.get('transfer_retry'):
        return None
    result = entry.get('result', {})
    errors = result.get('errors', [])
    read_failed = len(errors) == 1 and re.match(
        r'CRM (?:HTTP (?:429|5\d\d):|connection failed \([^)]+\):|invalid JSON(?: object)?:) GET ',
        errors[0].get('error', ''))
    rejected_filename = (draft.get('steps') == {} and
                         errors in ([{'error': 'Clinic name unsafe for PDF filename'}],
                                    [{'error': 'PDF filename too long'}]))
    if entry.get('account_id') and 'draft_contact' in entry:
        if (result.get('status') == 'ACCOUNT_VERIFIED'
                or (result.get('status') == 'HOLD' and
                    (draft.get('resume_protocol') == 1 or rejected_filename or (not draft and read_failed)))):
            return 'draft'
    if (result.get('status') == 'HOLD' and read_failed and not draft
            and entry.get('steps') in ({}, {'account': {'pending': True}})
            and not any(entry.get(k) or result.get(k) for k in
                        ('account_id', 'document_id', 'email_id', 'draft_error', 'draft_failure'))):
        return 'account'
    return None


def readiness_host(website):
    return espo.website_domain(website).rstrip('.').encode('idna').decode('ascii')


def readiness(row, root):
    """Prepare a local CRM snapshot while publishing an approved PDF."""
    items = [{k: v for k, v in item.items() if k != 'data'} for item in materials(row, root)]
    snapshot = {'materials': items,
                'company_name': row['company_name'], 'host': readiness_host(row['website']),
                'letter': row['letter_text']}
    try:
        snapshot['identity'] = identify(row, root, {}, clinic_account=True)
    except MissingPageEvidence as exc:
        snapshot['identity'] = {
            'verified': False, 'method': 'clinic_domain',
            'company_name': row['company_name'], 'brand_name': row['company_name'],
            'legal_name': None, 'legal_entity_status': 'unconfirmed',
            'reason': f'Saved page evidence missing: {exc}',
            'evidence': [], 'identifiers': {}, 'legal_candidates': [],
        }
    except IdentityHold as exc:
        snapshot['identity_error'] = str(exc)
    except (OSError, ValueError, KeyError, TypeError):
        snapshot['identity_error'] = 'Saved identity evidence missing, unreadable or malformed'
    return snapshot


class Prepare(espo.Exporter):
    def ensure(self, entry, step, kind, payload, field='name'):
        if kind != 'Attachment':
            return super().ensure(entry, step, kind, payload, field)
        saved = entry['steps'].get(step)
        if saved:
            if not saved.get('id'):
                raise espo.Hold('Uncertain Attachment POST; reconcile before retry')
            record = self.api.get(kind, saved['id'])
            if any(record.get(k) != v for k, v in payload.items() if k != 'file'):
                raise espo.Hold('Attachment verification mismatch')
            return record
        entry['steps'][step] = {'pending': True}
        espo.save(self.journal, self.state)
        response = self.api.request('POST', kind, payload)
        entry['steps'][step] = {'id': response['id']}
        espo.save(self.journal, self.state)
        return self.ensure(entry, step, kind, payload, field)

    def ensure_note(self, entry, step, payload):
        if entry.get('note_skipped'):
            raise espo.Hold(entry['note_skipped'])
        saved = entry['steps'].get(step)
        attempted = any(key.startswith('note-') or key == 'note' for key in entry['steps'])
        if saved and saved.get('id'):
            record = self.api.get('Note', saved['id'])
        else:
            found = self.api.find('Note', 'post', payload['post'].split('\n', 1)[0], operator='contains')
            if len(found) > 1:
                raise espo.Hold('Ambiguous Note recovery')
            if found:
                record = self.api.get('Note', found[0]['id'])
            elif attempted:
                raise espo.Hold('Uncertain/previous Note attempt; no repeat POST')
            else:
                entry['steps'][step] = {'pending': True}
                espo.save(self.journal, self.state)
                response = self.api.request('POST', 'Note', payload)
                entry['steps'][step]['id'] = response['id']
                espo.save(self.journal, self.state)
                record = self.api.get('Note', response['id'])
        if any(record.get(k) != v for k, v in payload.items()):
            raise espo.Hold('Note verification mismatch')
        entry['steps'][step] = {'id': record['id']}
        espo.save(self.journal, self.state)
        return record['id']

    def account(self, row, entry, marker, *, preview=False, reconciliation=None):
        host = espo.website_domain(row['website'])
        website_matches = self.api.find('Account', 'website', host, operator='contains')
        candidates = [c for c in website_matches if espo.website_domain(c.get('website')) == host]
        candidates += self.api.find('Account', 'name', row['company_name'])
        saved_id = entry.get('account_id') or entry.get('steps', {}).get('account', {}).get('id')
        if entry.get('network'):
            network = entry['network']
            domain = main_domain(row['website'])
            related = (list(website_matches) if domain == host
                       else self.api.find('Account', 'website', domain, operator='contains'))
            for key in network_keys(network):
                if key.startswith('name:'):
                    related += self.api.find('Account', 'name', key[5:], operator='contains')
            for candidate in related:
                candidate_row = dict(company_name=candidate.get('name', ''), website=candidate.get('website', ''))
                if network_keys(network) & network_keys(candidate_row):
                    if espo.website_domain(candidate.get('website')) != host:
                        raise espo.Hold('DUPLICATE_NETWORK: existing Account ' + candidate['id'])
                    candidates.append(candidate)
        candidate_ids = {c['id'] for c in candidates}
        if saved_id:
            candidate_ids.add(saved_id)
        if len(candidate_ids) > 1:
            raise IdentityHold('Ambiguous Account; reconcile verified identity')
        if candidate_ids:
            account = self.api.get('Account', next(iter(candidate_ids)))
            if identity_name(account.get('name', '')) != identity_name(row['company_name']) or espo.website_domain(account.get('website')) != host:
                raise IdentityHold('Account identity conflict; no duplicate or reassignment allowed')
            account_id = account['id']
        else:
            if preview:
                return None
            if reconciliation is not None:
                errors = entry.get('result', {}).get('errors', [])
                fingerprint = digest(json.dumps(entry, sort_keys=True, ensure_ascii=False).encode())
                if (reconciliation.get('entry_sha256') != fingerprint
                        or reconciliation.get('account_absent_confirmed') is not True
                        or not all(isinstance(reconciliation.get(k), str) and reconciliation[k].strip()
                                   for k in ('operator', 'checked_at', 'evidence'))
                        or entry.get('result', {}).get('status') != 'HOLD'
                        or not any('CRM HTTP 400: POST Account;' in e.get('error', '') for e in errors)
                        or entry.get('steps') != {'account': {'pending': True}}
                        or any(entry.get(k) or entry.get('result', {}).get(k) for k in
                               ('account_id', 'document_id', 'email_id', 'draft_error', 'draft_failure'))):
                    raise espo.Hold('Invalid/stale operator CRM reconciliation; no retry')
                # Consume approval durably before POST; pending is never cleared.
                entry.setdefault('account_retry_reconciliations', []).append(dict(reconciliation))
                espo.save(self.journal, self.state)
                payload = {'name': row['company_name'], 'website': row['website'],
                           'description': marker, **self.contacts({'phones': []}, {})}
                found = self.api.find('Account', 'description', marker)
                if found:
                    raise espo.Hold('Existing Account marker; reconcile before retry')
                response = self.api.request('POST', 'Account', payload)
                self.created.add('Account')
                entry['steps']['account']['id'] = response['id']
                espo.save(self.journal, self.state)
            account = self.ensure(entry, 'account', 'Account', {
                'name': row['company_name'], 'website': row['website'], 'description': marker,
                **self.contacts({'phones': []}, {})}, 'description')
            account_id = account['id']
        if entry.get('account_id', account_id) != account_id:
            raise espo.Hold('Saved Account binding changed')
        if preview:
            return account
        entry['account_id'] = account_id
        espo.save(self.journal, self.state)
        return account

    def document(self, entry, account, marker, item, definitions):
        fields = definitions.get('Document', {}).get('fields', {})
        if any(k not in fields for k in ('name', 'file', 'publishDate', 'accounts')):
            raise espo.Hold('Document schema unsupported; material retained locally')
        step = 'material-' + digest(item['path'].encode())
        name = marker + '-' + digest((item['path'] + item['sha256']).encode())[:20]
        existing = self.api.request('GET', 'Account/' + account + '/documents')
        if not isinstance(existing.get('list'), list) or existing.get('total', len(existing['list'])) > len(existing['list']):
            raise espo.Hold('Incomplete Account documents search')
        matches = [doc for doc in existing['list'] if doc.get('name') == name]
        if len(matches) > 1:
            raise espo.Hold('Ambiguous material Document')
        saved = entry['steps'].get(step, {})
        if matches or saved.get('id'):
            document = self.api.get('Document', saved.get('id') or matches[0]['id'])
            links = self.api.request('GET', 'Document/' + document['id'] + '/accounts')
            if (document.get('name') != name or
                    {r.get('id') for r in links.get('list', [])} != {account} or
                    digest(self.api.file(document.get('fileId'))) != item['sha256']):
                raise espo.Hold('Existing material binding/SHA-256 mismatch')
            attachment = document['fileId']
            saved_file = entry['steps'].get(step + '-file', {}).get('id')
            if saved_file and saved_file != attachment:
                raise espo.Hold('Saved Attachment binding changed')
            entry['steps'][step] = {'id': document['id']}
            entry['steps'][step + '-file'] = {'id': attachment}
            espo.save(self.journal, self.state)
            return {'document_id': document['id'], 'attachment_id': attachment}
        mime = 'application/pdf'
        attachment = self.ensure(entry, step + '-file', 'Attachment', {
            'name': name + '-' + Path(item['path']).name, 'type': mime,
            'role': 'Attachment', 'relatedType': 'Document', 'field': 'file',
            'file': 'data:' + mime + ';base64,' + base64.b64encode(item['data']).decode()})['id']
        document = self.ensure(entry, step, 'Document', {
            'name': name, 'fileId': attachment, 'publishDate': entry['publish_date'],
            'accountsIds': [account]})['id']
        links = self.api.request('GET', 'Document/' + document + '/accounts')
        if {r.get('id') for r in links.get('list', [])} != {account}:
            raise espo.Hold('Document belongs to different/ambiguous Account; unchanged')
        if digest(self.api.file(attachment)) != item['sha256']:
            raise espo.Hold('Uploaded material SHA-256 mismatch')
        return {'document_id': document, 'attachment_id': attachment}


def run(rows, root, journal, *, confirm=False, api=None, check_crm=False, accounts_only=False, prepare_drafts=False, account_reconciliations=None, auto_continue=False, retry=None):
    results = []
    journal.parent.mkdir(parents=True, exist_ok=True)
    with journal.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = json.loads(journal.read_text()) if journal.exists() else {}
        for row in rows:
            result = {'id': row.get('id') if isinstance(row, dict) else None, 'status': 'HOLD', 'errors': [], 'warnings': [], 'materials': []}
            record_result = True
            worker = exporter = failure = None
            try:
                if not isinstance(row, dict):
                    raise espo.Hold('Row must be an object')
                if sum(isinstance(r, dict) and r.get('id') == row.get('id') for r in rows) != 1:
                    raise espo.Hold('Duplicate manifest id')
                web = prepare_drafts or (accounts_only and account_reconciliations is None)
                entry = state.get(row['id'], {})
                saved_retry = entry.get('transfer_retry')
                stage = 'draft' if prepare_drafts else 'account'
                if retry is not None and saved_retry != retry:
                    record_result = False
                    raise espo.Hold('CRM continuation is no longer pending')
                if confirm and saved_retry and (retry is None or saved_retry['at'] > time.time()
                                                or stage != saved_retry['stage']):
                    record_result = False
                    raise espo.Hold('CRM continuation is waiting for its retry interval')
                if retry is not None:
                    # Claim the attempt under the same lock used for the CRM writes.
                    entry['transfer_retry'] = {**retry, 'at': time.time() + RETRY_INTERVAL}
                    espo.save(journal, state)
                    approval = digest(json.dumps(row, sort_keys=True, ensure_ascii=False).encode())
                    if approval != retry['approval']:
                        raise espo.Hold('Approved proposal, organization or recipient changed or is no longer available')
                    if (not verified_recipient(row)
                            or entry.get('draft_contact', entry.get('network', {}).get('email')) != row['email']
                            or uncertain_write(entry, state.get(row['id'] + ':draft', {}))):
                        raise espo.Hold('CRM continuation requires unchanged confirmed recipient and no uncertain POST')
                if accounts_only or prepare_drafts:
                    decision = select_networks([r for r in rows if isinstance(r, dict)], state)[row['id']]
                    if decision['status'] == 'DUPLICATE_NETWORK':
                        if retry is not None:
                            raise IdentityHold('Network representative changed; reconcile organization')
                        result.update(decision)
                        result['errors'].append({'error': 'Network representative: ' + decision['representative_name']})
                        continue
                host = espo.website_domain(row['website'])
                if web:
                    record_result = retry is not None
                    snapshot = row.get('crm_readiness') or {}
                    if (not isinstance(snapshot, dict)
                            or snapshot.get('company_name') != row['company_name']
                            or snapshot.get('host') != readiness_host(row['website'])
                            or snapshot.get('letter') != row['letter_text']):
                        raise IdentityHold('CRM readiness missing or belongs to a different organization')
                    identity = snapshot.get('identity')
                    recorded = snapshot.get('materials')
                    if not isinstance(recorded, list) or not recorded:
                        raise IdentityHold('Invalid saved CRM readiness')
                    validation_row = row if prepare_drafts else {**row, 'email': '', 'phones': []}
                    data, sha = espo.validate({**validation_row, 'export_approved': True}, root)
                    pdf = {'path': str((root / row['pdf_path']).resolve()), 'sha256': sha, 'pdf': True}
                    if sha != row['pdf_sha256'] or pdf != recorded[0]:
                        raise espo.Hold('PDF differs from recorded readiness')
                    items = [{**pdf, 'data': data}]
                    key = binding_key(row, recorded)
                else:
                    items = materials(row, root)
                result['materials'] = [{k: v for k, v in item.items() if k != 'data'} for item in items]
                result['identity_verified'] = row.get('identity_verified') is True
                if not web:
                    key = binding_key(row, result['materials'])
                changed = bool(entry and entry.get('binding') != key)
                reprepare = (changed and (accounts_only or prepare_drafts)
                             and row['id'].startswith('web-account-')
                             and row['id'] + ':draft' not in state
                             and bool(entry.get('account_id'))
                             and entry.get('steps') == {'account': {'id': entry['account_id']}}
                             and not entry.get('draft_error'))
                if changed and (retry is not None or not reprepare):
                    raise espo.Hold('Manifest changed under saved ID; reconcile journal')
                record_result = True
                if web:
                    if snapshot.get('identity_error'):
                        if confirm:
                            state.setdefault(row['id'], {'binding': key, 'steps': {}})
                        raise IdentityHold(snapshot['identity_error'])
                    if (not isinstance(identity, dict) or type(identity.get('verified')) is not bool
                            or not isinstance(identity.get('company_name'), str)
                            or not identity['company_name'].strip()):
                        raise IdentityHold('Invalid saved CRM readiness')
                    previous = entry.get('result', {}).get('identity')
                    if (not changed and entry.get('account_id') and isinstance(previous, dict)
                            and previous.get('verified') is True and previous.get('company_name')
                            and identity.get('reason') == 'No legal identity evidence on saved same-domain pages'):
                        identity = previous
                    result['identity'] = identity
                else:
                    try:
                        result['identity'] = identify(row, root, entry, clinic_account=accounts_only)
                    except (OSError, ValueError, KeyError, TypeError):
                        raise IdentityHold('Saved identity evidence missing, unreadable or malformed') from None
                result['identity_verified'] = result['identity']['verified']
                if not result['identity_verified']:
                    result['warnings'].append({'error': 'Legal entity unconfirmed; clinic Account only'})
                if not confirm:
                    if check_crm:
                        if api is None:
                            api = espo.API()
                        worker = Prepare(api, journal, state, {'Account': {'fields': {}}})
                        account_record = worker.account(
                            {**row, 'company_name': result['identity']['company_name']},
                            entry, '', preview=True)
                        result['account_id'] = account_record['id'] if account_record else None
                        result['crm_identity_checked'] = True
                    result['status'] = 'PREVIEW'
                    continue
                if (accounts_only or prepare_drafts) and 'draft_contact' in entry:
                    if entry['draft_contact'] != row.get('email', ''):
                        raise espo.Hold('Confirmed email changed; reconcile journal before retry')
                if prepare_drafts:
                    previous = entry.get('result', {})
                    saved_draft = state.get(row['id'] + ':draft', {})
                    saved_binding = saved_draft.get('binding', {})
                    # Only the original pre-write binding failure proves where export stopped.
                    binding_failure = (previous.get('status') == 'HOLD'
                                       and previous.get('identity_verified') is True
                                       and entry.get('account_id')
                                       and previous.get('account_id') == entry.get('account_id')
                                       and previous.get('errors') == [{'error': 'Account binding changed'}]
                                       and saved_draft.get('account_id') == entry.get('account_id')
                                       and entry.get('steps') == {}
                                       and saved_draft.get('steps') == {}
                                       and saved_draft.get('sha256') == items[0]['sha256']
                                       and isinstance(saved_binding, dict)
                                       and identity_name(saved_binding.get('company_name', ''))
                                       == identity_name(result['identity']['company_name'])
                                       and all(saved_binding.get(k) == row.get(k, '')
                                               for k in ('website', 'email')))
                    resumable = (bool(saved_retry and saved_retry['stage'] == 'draft')
                                 or saved_draft.get('resume_protocol') == 1
                                 or (previous.get('status') == 'HOLD'
                                     and web_retry_stage(entry, saved_draft) == 'draft'))
                    if entry.get('draft_error') and not (binding_failure or resumable):
                        result['errors'].extend(entry.get('draft_failure') or previous.get('errors') or [])
                        raise espo.Hold('Previous draft failure; outcome unknown. Сверьте Account, Document/PDF и Email в CRM с журналом; пустые steps не разрешают повтор POST. Не сбрасывайте draft_error.')
                    if (saved_draft and not (resumable or binding_failure)
                            and previous.get('status') not in ('DRAFT_VERIFIED', 'DOCUMENT_VERIFIED_NO_DRAFT')):
                        raise espo.Hold('Legacy draft attempt has no durable recovery protocol; сверьте Document, Email и вложения в CRM, повтор POST заблокирован')
                    if (previous.get('status') not in ('ACCOUNT_VERIFIED', 'DRAFT_VERIFIED', 'DOCUMENT_VERIFIED_NO_DRAFT') and not (binding_failure or resumable or reprepare)) or not entry.get('account_id'):
                        raise espo.Hold('ACCOUNT_VERIFIED required before preparing draft')
                    if api is None:
                        api = espo.API()
                    definitions = WEB_DEFINITIONS
                    worker = Prepare(api, journal, state, definitions)
                    verified_row = {**row, 'company_name': result['identity']['company_name']}
                    account_record = worker.account(verified_row, entry, '', preview=True)
                    if not account_record:
                        raise IdentityHold('Saved Account no longer matches the confirmed organization')
                    # The exporter requires the exact CRM spelling after our normalized identity check.
                    account = account_record['id']
                    if reprepare:
                        entry.setdefault('previous_bindings', []).append(entry['binding'])
                        entry['binding'] = key
                    verified_row['company_name'] = account_record['name']
                    result['account_id'] = account
                    known_email = saved_draft.get('steps', {}).get('email', {}).get('id')
                    for email in ([] if saved_draft.get('steps', {}).get('email') else api.find('Email', 'parentId', account)):
                        if email.get('parentType') == 'Account' and email.get('status') in {'Draft', 'Sent'} and email['id'] != known_email:
                            raise espo.Hold('Existing Account Email; reconcile before preparing another approach')
                    # Reuse the existing exporter and its durable steps in the same locked journal.
                    draft_id = row['id'] + ':draft'
                    draft = state.setdefault(draft_id, {'sha256': items[0]['sha256'], 'steps': {},
                                                       'account_id': account})
                    if draft.get('account_id') != account:
                        raise espo.Hold('Draft Account binding changed')
                    export_row = {**verified_row, 'id': draft_id, 'export_approved': True,
                                  'brand_name': row['company_name']}
                    saved_binding = draft.get('binding')
                    export_binding = {k: export_row.get(k, '') for k in ('company_name', 'website', 'email')}
                    if (binding_failure and saved_binding
                            and identity_name(saved_binding.get('company_name', '')) == identity_name(export_binding['company_name'])
                            and all(saved_binding.get(k) == export_binding[k] for k in ('website', 'email'))):
                        draft['binding'] = export_binding
                    material_step = 'material-' + digest(items[0]['path'].encode())
                    existing_document = entry.get('steps', {}).get(material_step, {}).get('id')
                    if existing_document:
                        export_row['existing_document_id'] = existing_document
                    draft['resume_protocol'] = 1
                    espo.save(journal, state)
                    template = espo.template_at(api, None)
                    exporter = espo.Exporter(api, journal, state, definitions)
                    result.update(exporter.export(
                        export_row, items[0]['data'], items[0]['sha256'], template, account_record=account_record))
                    if retry is not None:
                        result['transfer_resumed'] = True
                    entry.pop('draft_error', None)
                    continue
                if api is None:
                    api = espo.API()
                definitions = WEB_DEFINITIONS if web else api.request('GET', 'Metadata').get('entityDefs', {})
                if not web and any(k not in definitions.get('Account', {}).get('fields', {})
                                   for k in ('name', 'website', 'description')):
                    raise espo.Hold('Required CRM schema unavailable: Account')
                entry = state.setdefault(row['id'], {'binding': key, 'steps': {},
                                                    'publish_date': date.today().isoformat()})
                if accounts_only:
                    entry.setdefault('network', {k: row.get(k, '') for k in ('company_name', 'website', 'email')})
                worker = Prepare(api, journal, state, definitions)
                marker = 'LexRadar-REVIEW-' + digest((row['id'] + key).encode())
                if not result['identity_verified']:
                    marker += '\nЮридическое лицо не подтверждено. Реквизиты не установлены.'
                reconciliation = (account_reconciliations or {}).get(row['id'])
                if reconciliation is not None and (changed or row['id'] + ':draft' in state
                                                    or not accounts_only or prepare_drafts):
                    raise espo.Hold('Account retry requires unchanged binding, accounts_only and no draft')
                account = worker.account({**row, 'company_name': result['identity']['company_name']}, entry, marker,
                                         reconciliation=reconciliation)['id']
                result['account_id'] = account
                if accounts_only:
                    if reprepare:
                        entry.setdefault('previous_bindings', []).append(entry['binding'])
                        entry['binding'] = key
                    entry.setdefault('draft_contact', row.get('email', ''))
                    result['status'] = 'ACCOUNT_VERIFIED'
                    continue
                for item, outcome in zip(items, result['materials']):
                    if not item.get('pdf'):
                        outcome['storage'] = 'server_only'
                        if 'error' in item:
                            result['warnings'].append({'path': item['path'], 'error': item['error']})
                        continue
                    try:
                        skipped = entry.get('skipped', {}).get(item['path'])
                        if skipped and skipped != 'CRM HTTP 403: GET Attachment; inspect CRM before retry':
                            raise espo.Hold(skipped)
                        if 'error' in item:
                            raise espo.Hold(item['error'])
                        outcome.update(worker.document(entry, account, marker, item, definitions))
                        entry.get('skipped', {}).pop(item['path'], None)
                        espo.save(journal, state)
                    except espo.Hold as exc:
                        outcome['error'] = str(exc)
                        entry.setdefault('skipped', {})[item['path']] = str(exc)
                        espo.save(journal, state)
                        result['errors'].append({'path': item['path'], 'error': str(exc)})
                if not result['materials'][0].get('document_id'):
                    raise espo.Hold('Required PDF Document not verified')
                post = marker + '\nPENDING_REVIEW\nНЕ ОТПРАВЛЯТЬ. Требуется проверка.\n' + row['letter_text']
                post += '\n\nЛокальные доказательства и результаты переноса:\n' + json.dumps(result['materials'], ensure_ascii=False, indent=2)
                # Each immutable outcome gets its own marker, so a partial retry cannot duplicate a Note.
                note_step = 'note-' + digest(post.encode())
                post = marker + '-' + digest(post.encode()) + '\n' + post
                try:
                    if any(k not in definitions.get('Note', {}).get('fields', {})
                           for k in ('type', 'post', 'parent')):
                        result['warnings'].append({'error': 'Note skipped: CRM schema unavailable'})
                    else:
                        result['note_id'] = worker.ensure_note(entry, note_step, {
                            'type': 'Post', 'parentType': 'Account', 'parentId': account, 'post': post})
                except (espo.Hold, OSError, ValueError, KeyError, TypeError) as exc:
                    message = str(exc) if isinstance(exc, espo.Hold) else 'Local/API failure; inspect journal'
                    entry['note_skipped'] = message
                    espo.save(journal, state)
                    result['warnings'].append({'error': 'Note skipped: ' + message})
                result['status'] = 'PENDING_REVIEW' if result['materials'][0].get('document_id') else 'HOLD'
                entry['result'] = result
                espo.save(journal, state)
            except IdentityHold as exc:
                result['status'] = 'HOLD_IDENTITY'
                result['identity_verified'] = False
                result['errors'].append({'error': str(exc)})
            except espo.Hold as exc:
                failure = exc
                result['errors'].append({'error': str(exc)})
            except (OSError, ValueError, KeyError, TypeError):
                result['errors'].append({'error': 'Local/API failure; inspect journal before retry'})
            finally:
                if accounts_only or prepare_drafts:
                    result['created'] = sorted({kind for stage in (worker, exporter) if stage
                                                for kind in stage.created})
                    result['pdf_verified'] = bool(exporter and exporter.pdf_verified)
                if confirm and record_result and result['status'] != 'DUPLICATE_NETWORK' and isinstance(row, dict) and row.get('id') in state:
                    if prepare_drafts:
                        draft = state.get(row['id'] + ':draft', {})
                        if draft.get('account_id'):
                            result.setdefault('account_id', draft['account_id'])
                        for step, field in (('document', 'document_id'), ('email', 'email_id')):
                            saved_id = draft.get('steps', {}).get(step, {}).get('id')
                            if saved_id:
                                result.setdefault(field, saved_id)
                        if result['errors'] and (draft or state[row['id']].get('account_id')):
                            state[row['id']]['draft_error'] = True
                            state[row['id']].setdefault('draft_failure', result['errors'])
                    entry = state[row['id']]
                    if espo.record_api_failures(api, entry):
                        last_failure = entry['api_failures'][-1]
                        if last_failure['technical']:
                            result['technical_failure_at'] = last_failure['at']
                    if result['status'].startswith('HOLD'):
                        temporary = (isinstance(failure, espo.APIError) and failure.temporary
                                     and not uncertain_write(entry, state.get(row['id'] + ':draft', {}))
                                     and (not auto_continue or verified_recipient(row)))
                        result['hold_kind'] = 'temporary' if temporary else 'blocking'
                        if temporary and (auto_continue or retry is not None) and verified_recipient(row):
                            entry['transfer_retry'] = {
                                'stage': stage, 'at': time.time() + RETRY_INTERVAL,
                                'approval': digest(json.dumps(row, sort_keys=True, ensure_ascii=False).encode())}
                        else:
                            entry.pop('transfer_retry', None)
                    elif retry is not None and result['status'] == 'ACCOUNT_VERIFIED':
                        entry['transfer_retry'] = {**retry, 'stage': 'draft',
                                                   'at': time.time() + RETRY_INTERVAL}
                    else:
                        entry.pop('transfer_retry', None)
                    state[row['id']]['result'] = result
                    espo.save(journal, state)
                elif not confirm and getattr(api, 'failures', None):
                    espo.record_api_failures(api, result)
                results.append(result)
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest', type=Path)
    parser.add_argument('--account-reconciliation', type=Path, help='Operator confirmation JSON keyed by manifest ID; Account-only retry')
    parser.add_argument('--check-crm', action='store_true', help='Read-only Account identity check during preview')
    parser.add_argument('--confirm-prepare-crm', action='store_true')
    parser.add_argument('--journal', type=Path, default=Path.home() / '.local/state/lexradar/crm-prepare.json')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        results = run(espo.read_manifest(args.manifest), args.manifest.resolve().parent,
                      args.journal, confirm=args.confirm_prepare_crm, check_crm=args.check_crm,
                      accounts_only=bool(args.account_reconciliation),
                      account_reconciliations=json.loads(args.account_reconciliation.read_text()) if args.account_reconciliation else None)
        espo.save(args.output, results)
        print(json.dumps({'mode': 'CRM_PREPARE_ONLY', 'rows': len(results),
                          'statuses': dict(Counter(r['status'] for r in results)),
                          'automatic_confirmations': sum(r.get('identity', {}).get('method') in ('saved_site', 'saved_verified_binding') for r in results),
                          'identity_requires_manual': sum(r['status'] == 'HOLD_IDENTITY' for r in results),
                          'manual_intervention': sum(r['status'].startswith('HOLD') for r in results),
                          'hold_reasons': dict(Counter(e['error'] for r in results if r['status'].startswith('HOLD') for e in r['errors'])),
                          'output': str(args.output)}, ensure_ascii=False))
        return int(any(r['status'].startswith('HOLD') for r in results))
    except (espo.Hold, OSError, ValueError):
        print('Invalid manifest/journal or output unavailable')
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
