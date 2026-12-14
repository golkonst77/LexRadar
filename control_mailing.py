"""Durable cumulative CRM queue. Legacy mailer files and its deals are read-only."""
import fcntl
import hashlib
import importlib
import json
import os
import sqlite3
import threading
from collections import Counter
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

from src.lexradar import espo_export as espo
from src.lexradar.contact_admission import INDIVIDUAL, OWNER_POSITION
from control_pages import esc
from control_dossiers import pdf_hash
from control_results import read_file
import control_mail_health as mail_health

LEGACY = Path('/home/golkonst/lexradar-mailer')
JOURNAL = Path.home() / '.local/state/lexradar/crm-prepare.json'
MOSCOW = ZoneInfo('Europe/Moscow')
UTC = timezone.utc
UNKNOWN_PUT = 'Неизвестный исход PUT при назначении sendAt'
NO_PERMISSION = 'Требуется подтверждённое основание допуска'
DRAFT_IGNORED = {'sendAt', 'modifiedAt', 'modifiedById', 'modifiedByName'}
PAUSE_PENDING = 'Приостановка не подтверждена; требуется сверка'
RECOVERY_INTERVAL = timedelta(minutes=15)
SETTINGS_PATH = Path(__file__).resolve().parent / '.control-center-state/mailing-settings.json'


def legacy_modules():
    if str(LEGACY) not in sys.path:
        sys.path.insert(0, str(LEGACY))
    return importlib.import_module('mailer_v2'), importlib.import_module('lexradar_deals')


def validate_settings(settings):
    error = 'Некорректные настройки расписания рассылки'
    if not isinstance(settings, dict) or set(settings) != {
            'interval_minutes', 'weekdays', 'start_time', 'end_time', 'timezone'}:
        raise ValueError(error)
    interval, weekdays = settings['interval_minutes'], settings['weekdays']
    if (type(interval) is not int or not 5 <= interval <= 120
            or not isinstance(weekdays, list) or not weekdays
            or any(type(day) is not int or not 1 <= day <= 7 for day in weekdays)
            or len(set(weekdays)) != len(weekdays)
            or settings['timezone'] != 'Europe/Moscow'):
        raise ValueError(error)
    for key in ('start_time', 'end_time'):
        value = settings[key]
        if not isinstance(value, str) or not espo.re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', value):
            raise ValueError(error)
    if settings['start_time'] >= settings['end_time']:
        raise ValueError(error)
    return settings


def load_settings(path=SETTINGS_PATH):
    try:
        settings = json.loads(Path(path).read_text(encoding='utf-8'))
    except FileNotFoundError:
        settings = dict(interval_minutes=15, weekdays=[1, 2, 3, 4, 5, 6],
                        start_time='09:00', end_time='18:00', timezone='Europe/Moscow')
    except (OSError, ValueError) as exc:
        raise ValueError('Не удалось прочитать настройки расписания рассылки') from exc
    return validate_settings(settings)


def next_slot(now, used, settings_path=SETTINGS_PATH, *, reserved=()):
    settings = load_settings(settings_path)
    start, end = (int(settings[key][:2]) * 60 + int(settings[key][3:])
                  for key in ('start_time', 'end_time'))
    interval = settings['interval_minutes']
    if interval == 15:
        start += -start % interval
    # Append after every existing future sendAt, including the protected old batch.
    after = max([now + timedelta(minutes=10), *used])
    local = after.astimezone(MOSCOW)
    for day in range(366):
        date = local.date() + timedelta(days=day)
        if date.isoweekday() in settings['weekdays']:
            for minute in range(start, end, interval):
                slot = datetime(date.year, date.month, date.day, minute // 60,
                                minute % 60, tzinfo=MOSCOW)
                if (slot > after and slot not in reserved
                        and all(slot - occupied >= timedelta(minutes=interval) for occupied in used)):
                    return slot.astimezone(UTC).strftime('%Y-%m-%d %H:%M:%S')
    raise ValueError('Нет свободного слота в течение года')


def all_rows(api, kind):
    rows = []
    for offset in range(0, 100000, 200):
        select = '&select=id,name,accountId,description,stage' if kind == 'Opportunity' else ''
        data = api.request('GET', f'{kind}?maxSize=200&offset={offset}&orderBy=id&order=asc' + select)
        page = data.get('list')
        if not isinstance(page, list) or any(not isinstance(r, dict) or not r.get('id') for r in page):
            raise ValueError('Неполный ответ CRM')
        rows.extend(page)
        if len({r['id'] for r in rows}) != len(rows):
            raise ValueError('Повтор страницы CRM')
        if len(page) < 200:
            if isinstance(data.get('total'), int) and data['total'] > len(rows):
                raise ValueError('Неполный список CRM')
            return rows
    raise ValueError('Слишком большой список CRM')


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def draft_hash(email):
    return digest({k: v for k, v in email.items() if k not in DRAFT_IGNORED})


REPEAT_DRAFT_MARKER = '<!-- lexradar-repeat-v1 -->'


def repeat_transfers(directory, origin, *, required=False):
    path = directory / 'second-touch-transfer.json'
    try:
        entries = json.loads(path.read_text())
    except FileNotFoundError:
        if required:
            raise
        return {}
    return {key: entry for key, entry in entries.items()
            if entry.get('target', {}).get('url') == origin and entry.get('steps', {}).get('email', {}).get('id')}


def repeat_draft_matches(entry, email):
    steps = entry['steps']
    copies = {step.get('id') for name, step in steps.items() if name.endswith('_email_attachment')}
    return (entry.get('status') == 'DRAFT_VERIFIED' and steps['email']['id'] == email['id']
            and email.get('status') == 'Draft' and not email.get('dateSent')
            and email.get('parentType') == 'Account' and email.get('parentId')
            and email.get('from') == espo.SENDER and copies and None not in copies
            and copies == set(email.get('attachmentsIds') or ()))


class Mailing:
    def __init__(self, directory, journal=JOURNAL, legacy=LEGACY):
        self.directory = Path(directory)
        self.path = self.directory / 'mailing.json'
        self.health_path = self.directory / 'mail-health.json'
        self.journal, self.legacy = Path(journal), Path(legacy)
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.thread = None
        self.error = ''
        self.attempted_at = None
        self.checked_at = None

    @contextmanager
    def locked(self, read_only=False):
        if not read_only:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (self.directory / 'mailing.lock').open('r' if read_only else 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = json.loads(self.path.read_text()) if self.path.exists() else {}
            if not isinstance(state, dict):
                raise ValueError('Повреждён журнал очереди')
            yield state

    def load_settings(self):
        return load_settings(self.directory / 'mailing-settings.json')

    def save_settings(self, settings):
        settings = validate_settings(settings)
        with self.locked():
            espo.save(self.directory / 'mailing-settings.json', settings)

    def select(self, selected, included):
        with self.locked() as state:
            path = self.directory / 'mailing-selection.json'
            choices = json.loads(path.read_text()) if path.exists() else {}
            if not isinstance(choices, dict):
                raise ValueError('Повреждён выбор рассылки')
            choices.update({'web-account-' + lead: lead in included for lead in selected})
            espo.save(path, choices)
            for row in state.values():
                if row.get('source_id') in choices:
                    row['mailing_enabled'] = choices[row['source_id']] is True
            espo.save(self.path, state)

    def permission(self, eid):
        try:
            permissions = json.loads((self.directory / 'mailing-permissions.json').read_text())
        except FileNotFoundError:
            return {}
        permission = permissions.get(eid, {}) if isinstance(permissions, dict) else None
        if not isinstance(permission, dict):
            raise ValueError('Повреждён журнал оснований контакта')
        return permission

    def send_authorized(self, eid, account_id, email, row=None, draft=None):
        if draft and row and row.get('admission', {}).get('automatic') is True:
            return self.auto_admission(eid, row, draft) == row['admission']
        return bool(self.admission(eid, account_id, email, row))

    def admission(self, eid, account_id, email, row=None):
        if not all(isinstance(value, str) and value.strip() for value in (eid, account_id, email)):
            return None
        try:
            permission = self.permission(eid)
        except (OSError, ValueError):
            return None
        if not (permission.get('account_id') == account_id
                and isinstance(permission.get('email'), str)
                and permission['email'].strip().casefold() == email.strip().casefold()
                and isinstance(permission.get('evidence_source'), str)
                and permission['evidence_source'].strip()
                and not permission.get('refused')):
            return None
        basis = permission.get('basis', 'advertising_consent')
        if basis == 'advertising_consent' and permission.get('advertising_send_authorized') is True:
            return dict(basis=basis, evidence_source=permission['evidence_source'])
        if (basis == INDIVIDUAL and row and row.get('id') == eid
                and str(row.get('source_id', '')).startswith('web-account-')
                and row.get('recipient_verified') is True
                and espo.re.fullmatch(r'[a-f0-9]{64}', row.get('pdf_sha256') or '')
                and permission.get('pdf_sha256') == row['pdf_sha256']
                and all(permission.get(key) is True for key in
                        ('first_contact', 'individual_proposal', 'actual_audit', 'recipient_matches'))
                and permission.get('refused') is False
                and all(isinstance(permission.get(key), str) and permission[key].strip() for key in
                        ('operator', 'audit_source', 'website'))
                and espo.website_domain(permission['website'])):
            return {**{key: permission[key] for key in
                       ('basis', 'evidence_source', 'operator', 'audit_source', 'website', 'pdf_sha256')},
                    'position': OWNER_POSITION}
        return None

    def auto_admission(self, eid, row, email):
        source = row.get('source_id') or ''
        sha = row.get('pdf_sha256') or ''
        if (not source.startswith('web-account-') or row.get('recipient_verified') is not True
                or not espo.re.fullmatch(r'[0-9a-f]{64}', sha)
                or row.get('id') != eid or email.get('id') != eid):
            return None
        try:
            journal = json.loads(self.journal.read_text())
            entry, draft = journal[source], journal[source + ':draft']
            result, binding = entry['result'], draft['binding']
            website = binding['website']
            domain = espo.website_domain(website)
            template = espo.template_at(None, None)
            subject = template['name'].replace('{company_name}', draft['presentation_name'])
            if draft.get('presentation_version') != 2:
                marker = hashlib.sha256((source + ':draft:' + sha).encode()).hexdigest()
                subject += ' [LexRadar-' + marker + ']'
            if (not domain or result['status'] != 'DRAFT_VERIFIED' or result['pdf_verified'] is not True
                    or any(result[key] != value for key, value in (
                        ('email_id', eid), ('account_id', row['account_id']), ('document_id', row['document_id'])))
                    or draft['account_id'] != row['account_id'] or draft['sha256'] != sha
                    or draft['steps']['email']['id'] != eid
                    or binding['company_name'] != row['name']
                    or binding['email'].strip().casefold() != row['email']
                    or entry['draft_contact'].strip().casefold() != row['email']
                    or draft['template'] != template or email.get('name') != subject
                    or email.get('body') != template['body'] or email.get('isHtml') is not template['isHtml']):
                return None
            material = result['materials'][0]
            root = self.directory.absolute()
            pdf = Path(material['path']).relative_to(root)
            if material['pdf'] is not True or material['sha256'] != sha or pdf_hash(root, pdf) != sha:
                return None
            review = json.loads(read_file(root, pdf.with_name('review.json'), 1_000_000))
            packet = json.loads(read_file(root, pdf.with_name('packet.json'), 8_000_000))
            manifest = pdf.parent / 'dossier' / 'collection.json'
            audit = read_file(root, manifest, 20_000_000)
            if (review['qualification'] != 'READY' or review['pdf_ready'] is not True
                    or review['control_center']['hashes']['pdf'] != sha
                    or espo.website_domain(json.loads(audit)['target_url']) != domain
                    or hashlib.sha256(audit).hexdigest() != packet['manifest_sha256']
                    or review['packet_sha256'] != packet['sha256']
                    or hashlib.sha256(packet['payload'].encode()).hexdigest() != packet['sha256']):
                return None
        except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError):
            return None
        return dict(basis=INDIVIDUAL, position=OWNER_POSITION, automatic=True,
                    website=website, pdf_sha256=sha, audit_source=manifest.as_posix(),
                    evidence_source=packet['sha256'])

    def check_individual(self, account, row, admission):
        if (account.get('id') != row['account_id'] or account.get('name') != row['name']
                or espo.website_domain(account.get('website')) != espo.website_domain(admission['website'])):
            raise ValueError('Сайт аудита или организация не совпадают с Account')

    def check_first_contact_stops(self, row):
        if self.permission(row['id']).get('refused'):
            raise ValueError('Для Email сохранён отказ от контакта')
        inbound = self.directory / 'inbound-reconciliation.json'
        if inbound.exists():
            events = json.loads(inbound.read_text()).get('stop_events', [])
            if any(event.get('reason') in ('refusal', 'dsn_permanent', 'dsn_temporary')
                   and (event.get('account_id') == row['account_id'] or event.get('recipient') == row['email'])
                   for event in events):
                raise ValueError('В журнале входящих сохранён отказ или недоставка')

    def check_refusal(self, account, row):
        if account.get('optOut') or account.get('doNotEmail') or account.get('emailAddressIsOptedOut'):
            raise ValueError('Для Account сохранён отказ от писем')
        if any(isinstance(item, dict)
               and str(item.get('emailAddress', '')).strip().lower() == row['email']
               and (item.get('optOut') or item.get('invalid'))
               for item in account.get('emailAddressData') or []):
            raise ValueError('Для адресата сохранён отказ или адрес недействителен')
        path = self.directory / 'followup.sqlite3'
        if path.exists():
            with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
                if db.execute('SELECT 1 FROM blocked WHERE account_id=?', (row['account_id'],)).fetchone():
                    raise ValueError('Для Account сохранён отказ от контактов')

    def add(self, state, result, row):
        if result.get('status') != 'DRAFT_VERIFIED' or not result.get('email_id'):
            return
        eid = result['email_id']
        path = self.directory / 'mailing-selection.json'
        choices = json.loads(path.read_text()) if path.exists() else {}
        included = choices.get(row.get('id'), True) is True
        if eid in state:
            state[eid]['source_id'] = row.get('id')
            state[eid]['mailing_enabled'] = included
        if not included:
            return
        archive_path = self.path.with_name('mailing-archive.json')
        if archive_path.exists() and eid in json.loads(archive_path.read_text()):
            return
        if not all(isinstance(result.get(k), str) and espo.re.fullmatch(r'[A-Za-z0-9_-]+', result[k]) for k in ('account_id', 'document_id', 'email_id')):
            raise ValueError('Нет подтверждённых Account/Document')
        email = row.get('email', '').lower()
        resumed = result.get('transfer_resumed') is True
        record = dict(id=eid, source_id=row.get('id'), mailing_enabled=included, name=row.get('company_name', ''), email=email,
                      account_id=result['account_id'], document_id=result['document_id'],
                      recipient_verified=row.get('recipient_verified') is True,
                      pdf_sha256=row.get('pdf_sha256', ''), observed_draft=False, status='QUEUED',
                      reason='', slot=None)
        if eid not in state:
            if resumed:
                record['transfer_resumed'] = True
            state[eid] = record
        elif any(state[eid].get(k) != record[k] for k in ('account_id', 'document_id', 'email')):
            state[eid].update(status='HOLD', reason='Изменена привязка очереди', binding_hold=True)

    def enqueue(self, result, row):
        with self.locked() as state:
            self.add(state, result, row)
            espo.save(self.path, state)
        self.wake.set()

    def recover(self, state):
        if not self.journal.exists():
            return
        with self.journal.with_suffix('.lock').open('r') as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            journal = json.loads(self.journal.read_text())
        for key, entry in journal.items():
            if key.startswith('web-account-') and not key.endswith(':draft'):
                result = entry.get('result', {})
                draft = journal.get(key + ':draft', {})
                binding = draft.get('binding', {})
                self.add(state, result, dict(id=key, company_name=binding.get('company_name', ''),
                    email=binding.get('email', ''), recipient_verified=bool(entry.get('draft_contact')),
                    pdf_sha256=draft.get('sha256', '')))

    def pause_unadmitted(self, confirmation=None, api=None):
        mailer, _ = legacy_modules()
        with self.locked(read_only=True) as state, (self.legacy / '.mailer.lock').open('r') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            protected = {r['id'] for r in json.loads((self.legacy / 'batch.json').read_text())}
            protected.update(json.loads((self.legacy / 'deals-state.json').read_text()))
            archive = self.path.with_name('mailing-archive.json')
            if archive.exists():
                protected.update(json.loads(archive.read_text()))
            api = api or espo.API()
            listed = {email['id']: email for email in all_rows(api, 'Email')}
            plan, results = {}, {}
            for eid, row in sorted(state.items()):
                pending = row.get('pause_pending')
                item = listed.get(eid, {})
                if not (pending or row.get('status') == 'SCHEDULED'
                        or (item.get('status') == 'Draft' and item.get('sendAt'))):
                    continue
                if eid in protected:
                    results[eid] = ('PROTECTED', '')
                    continue
                try:
                    email = api.get('Email', eid)
                except Exception:
                    results[eid] = ('HOLD', 'Email недоступен')
                    continue
                slot = email.get('sendAt')
                if email.get('status') == 'Sent':
                    results[eid] = ('SENT', '')
                elif (email.get('status') != 'Draft' or 'dateSent' not in email
                      or email['dateSent'] not in (None, '') or 'sendAt' not in email
                      or row.get('dateSent') or row.get('id') != eid or row.get('binding_hold')
                      or email.get('parentType') != 'Account' or not row.get('account_id')
                      or email.get('parentId') != row['account_id']
                      or email.get('accountId') not in (None, '', row['account_id'])
                      or not row.get('email') or mailer.address(email) != row['email']):
                    results[eid] = ('HOLD', 'Не подтверждены Draft и привязка Email/Account')
                elif not slot and not pending:
                    results[eid] = ('NO_SLOT', '')
                elif pending and (draft_hash(email) != pending['draft_sha256']
                                  or (slot and slot != pending['sendAt'])):
                    results[eid] = ('HOLD', 'После намерения приостановки Email изменился')
                elif (not pending or slot) and self.send_authorized(eid, row['account_id'], row['email'], row, email):
                    results[eid] = ('HOLD' if pending else 'AUTHORIZED',
                                    PAUSE_PENDING if pending else '')
                else:
                    if slot:
                        mailer.utc(slot)
                    plan[eid] = email
                    results[eid] = ('PAUSE' if slot else 'RECONCILE', slot or '')
            token = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
            if confirmation is None:
                return token, results
            if confirmation != token:
                raise ValueError('План приостановки изменился; повторите предпросмотр')
            for eid, email in plan.items():
                row = state[eid]
                if api.get('Email', eid) != email:
                    raise ValueError('Email изменён; повторите предпросмотр')
                slot = email['sendAt']
                if slot and self.send_authorized(eid, row['account_id'], row['email'], row, email):
                    raise ValueError('Допуск изменился; повторите предпросмотр')
                if slot:
                    row.setdefault('pause_pending', {
                        'sendAt': slot, 'slot': row.get('slot'),
                        'schedule_intent': row.get('schedule_intent'),
                        'schedule_retry_at': row.get('schedule_retry_at'),
                        'status': row['status'], 'reason': row.get('reason'),
                        'at': mailer.stamp(datetime.now(UTC)),
                        'draft_sha256': draft_hash(email),
                    })
                    row.update(status='HOLD', reason=PAUSE_PENDING)
                    espo.save(self.path, state)
                    api.request('PUT', 'Email/' + eid, {'sendAt': None})
                    checked = api.get('Email', eid)
                    if checked.get('sendAt', False) not in (None, '') or draft_hash(checked) != draft_hash(email):
                        raise ValueError(PAUSE_PENDING)
                checked_at = mailer.stamp(datetime.now(UTC))
                row.setdefault('pause_history', []).append(
                    dict(row.pop('pause_pending'), confirmed_at=checked_at))
                row.pop('schedule_intent', None)
                row.pop('schedule_retry_at', None)
                row.update(status='WAITING_APPROVAL', slot=None, reason=NO_PERMISSION, checked_at=checked_at)
                espo.save(self.path, state)
                results[eid] = ('PAUSED', '')
            return token, results

    def deal(self, api, row, stages, deals, verify_only=False):
        if row.get('opportunity_id'):
            deal = api.get('Opportunity', row['opportunity_id'])
            if deal.get('accountId') != row['account_id'] or not deal.get('name', '').startswith('LexRadar ·'):
                raise ValueError('Изменена привязка сделки')
            if deal.get('stage') not in (stages.PREPARED, stages.SENT):
                raise ValueError('Сделка вручную переведена на другую стадию')
            if not verify_only and row['status'] == 'SENT' and deal.get('stage') == stages.PREPARED:
                api.request('PUT', 'Opportunity/' + deal['id'], {'stage': stages.SENT})
                if api.get('Opportunity', deal['id']).get('stage') != stages.SENT:
                    raise ValueError('Стадия сделки не подтверждена')
            return
        if verify_only:
            raise ValueError('Не подтверждена прежняя сделка')
        marker = 'LexRadar queue Email/' + row['id']
        matches = [d for d in deals if d.get('description') == marker and d.get('accountId') == row['account_id']]
        if len(matches) == 1:
            row['opportunity_id'] = matches[0]['id']
            espo.save(self.path, self.state)
            return self.deal(api, row, stages, deals)
        if matches or row.get('deal_intent') or any(d.get('accountId') == row['account_id']
                and d.get('name', '').startswith('LexRadar ·') for d in deals):
            raise ValueError('Требуется сверка существующей сделки/неизвестного POST')
        row['deal_intent'] = True
        espo.save(self.path, self.state)
        created = api.request('POST', 'Opportunity', dict(name='LexRadar · ' + row['name'],
            accountId=row['account_id'], stage=stages.PREPARED, amount=0,
            closeDate=(datetime.now(MOSCOW).date() + timedelta(days=30)).isoformat(), description=marker))
        row['opportunity_id'] = created['id']
        espo.save(self.path, self.state)
        deals.append(created)
        self.deal(api, row, stages, deals)

    def cycle(self, api=None, apply=True, recovery=False, confirmation=None, restore=False):
        recovery = recovery or restore
        mailer, stages = legacy_modules()
        with self.locked(read_only=recovery and not apply) as state:
            self.state = state
            archive_path = self.path.with_name('mailing-archive.json')
            archived = set(json.loads(archive_path.read_text())) if archive_path.exists() else set()
            if not recovery:
                self.recover(state)
                for eid in archived:
                    state.pop(eid, None)
            old = {r['id']: r for r in json.loads((self.legacy / 'batch.json').read_text())}
            old_relations = json.loads((self.legacy / 'deals-state.json').read_text())
            candidates = {
                eid for eid, row in state.items()
                if eid not in old and eid not in old_relations and eid not in archived
                and (restore or not row.get('pause_pending'))
                and (
                    (restore and (row.get('pause_pending') or row.get('pause_history')
                                  or row.get('schedule_intent') or row.get('slot'))
                     and row.get('status') in ('WAITING_APPROVAL', 'HOLD', 'QUEUED', 'SCHEDULED')
                     and not row.get('dateSent'))
                    or (recovery and not restore and (row.get('schedule_intent') or row.get('slot'))
                     and row.get('status') in ('HOLD', 'QUEUED', 'SCHEDULED')
                     and not row.get('dateSent'))
                    or (not recovery and row.get('schedule_intent') and row.get('status') in ('HOLD', 'QUEUED')
                        and (row.get('schedule_retry_at') or not (row.get('slot') or row.get('dateSent'))))
                )
            }
            if not recovery:
                for eid, item in old.items():
                    if eid in archived:
                        continue
                    state.setdefault(eid, dict(id=eid, name=item.get('name', ''), email='',
                                              status='HOLD', reason='Состояние CRM ещё не подтверждено', slot=None))
                espo.save(self.path, state)
            api = api or espo.API()
            config = mailer.config_at(self.legacy)
            health = mail_health.read(self.health_path)
            failures = {(item['email_id'], item['send_at']): item['failed_at']
                        for item in health.get('smtp_failures', [])}
            results = {}
            # Share the existing mailer's lock, without writing its files.
            with (self.legacy / '.mailer.lock').open('r') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                emails = all_rows(api, 'Email')
                listed = {e['id']: e for e in emails}
                if recovery and not restore:
                    candidates = {
                        eid for eid in candidates
                        if state[eid]['status'] != 'SCHEDULED'
                        or listed.get(eid, {}).get('status') != 'Draft'
                        or not listed[eid].get('sendAt')
                    }
                    token = hashlib.sha256(json.dumps(sorted(candidates)).encode()).hexdigest()
                    if apply and confirmation != token:
                        raise ValueError('Состав партии изменился; повторите предпросмотр')
                    if not candidates:
                        return token, {}
                deals = all_rows(api, 'Opportunity') if apply and not recovery else []
                if (apply or recovery) and any(eid not in old and eid not in old_relations for eid in state):
                    options = api.request('GET', 'Metadata').get('entityDefs', {}).get('Opportunity', {}).get('fields', {}).get('stage', {}).get('options', [])
                    if stages.PREPARED not in options or stages.SENT not in options:
                        raise ValueError('Стадии сделки не подтверждены Metadata')
                targets = candidates if recovery else state.keys()
                selection = self.directory / 'mailing-selection.json'
                choices = json.loads(selection.read_text()) if selection.exists() else {}
                if not isinstance(choices, dict):
                    raise ValueError('Повреждён выбор рассылки')
                items, plan = {}, {}
                deferred = set()
                for eid, row in state.items():
                    if eid not in targets:
                        continue
                    retry_at = row.get('schedule_retry_at')
                    if eid in candidates and not recovery and not retry_at:
                        deferred.add(eid)
                        continue
                    if not restore and eid in candidates and retry_at and datetime.now(UTC) < mailer.utc(retry_at):
                        deferred.add(eid)
                        results[eid] = ('HOLD', 'Ещё не наступил срок повторной сверки')
                        continue
                    if not restore and eid in candidates and apply and (retry_at or recovery):
                        row['schedule_retry_at'] = mailer.stamp(datetime.now(UTC) + RECOVERY_INTERVAL)
                        espo.save(self.path, state)
                    try:
                        items[eid] = api.get('Email', eid)
                    except Exception:
                        continue
                counts = Counter()
                other_counts = Counter(mailer.address(email) for email in emails
                                       if email['id'] not in state and email.get('status') in ('Draft', 'Sent'))
                for eid, row in state.items():
                    email = items.get(eid, listed.get(eid, {}))
                    if email.get('status') in ('Draft', 'Sent'):
                        counts[mailer.address(email) or row.get('email', '')] += 1
                    elif eid not in items and row.get('email'):
                        # An unreadable queue member may still block another letter.
                        counts[row['email']] += 1
                account_emails = {}
                for email in emails:
                    if email.get('status') in ('Draft', 'Sent'):
                        account_id = email.get('accountId') or (
                            email.get('parentId') if email.get('parentType') == 'Account' else None)
                        account_emails.setdefault(account_id, set()).add(email['id'])
                used = []
                if restore:
                    used, reserved = self.first_touch_occupancy(api, mailer, state)
                for eid, row in state.items():
                    if eid not in targets or eid in deferred:
                        continue
                    if row.get('pause_pending'):
                        if restore:
                            results[eid] = ('HOLD', PAUSE_PENDING)
                        continue
                    if restore:
                        row = dict(row)
                    recovering = eid in candidates and (recovery or row.get('schedule_retry_at'))
                    try:
                        if eid not in items:
                            row.pop('checked_at', None)
                            row.update(status='HOLD', reason=UNKNOWN_PUT if eid in candidates else
                                       'Письмо отсутствует или недоступно в CRM; требуется сверка')
                            continue
                        email = items[eid]
                        missing = row.get('mail_slot_missing')
                        if not recovery and apply:
                            if (row.get('slot') and not row.get('pause_history') and email.get('id') == eid
                                    and email.get('status') == 'Draft'
                                    and 'dateSent' in email and email['dateSent'] in (None, '')
                                    and 'sendAt' in email and email['sendAt'] in (None, '')):
                                missing = row.setdefault('mail_slot_missing', {
                                    'original_slot': row['slot'], 'detected_at': datetime.now(UTC).isoformat(),
                                })
                            if missing and email.get('id') == eid and (
                                    (email.get('status') == 'Sent' and email.get('dateSent') and not email.get('sendAt'))
                                    or (email.get('status') == 'Draft' and email.get('sendAt'))):
                                row.setdefault('mail_slot_history', []).append(
                                    dict(row.pop('mail_slot_missing'), observed_status=email['status'],
                                         observed_slot=email.get('sendAt')))
                                missing = None
                            if missing:
                                failed_slot = missing.get('replacement_intent', missing['original_slot'])
                                failed = failures.get((eid, failed_slot))
                                if failed:
                                    missing['smtp_failed_at'] = failed
                                technical = (eid not in old and eid not in old_relations
                                             and mail_health.recovery_confirmed(
                                                 health, datetime.now(UTC), missing.get('smtp_failed_at'), email, eid)
                                             and not row.get('dateSent')
                                             and not row.get('pause_history')
                                             and os.environ.get('LEXRADAR_MAIL_HEALTH') == '1')
                                if not technical:
                                    row.update(status='HOLD', reason='Ранее назначенный sendAt отсутствует; требуется сверка')
                                    continue
                                if row.get('scheduled_draft_sha256') and draft_hash(email) != row['scheduled_draft_sha256']:
                                    raise ValueError('Черновик изменился после назначения слота')
                                recovering = True
                        if ((row.get('schedule_intent') or (row.get('slot') and eid not in old and eid not in old_relations))
                                and eid not in candidates and not recovering
                                and email.get('status') == 'Draft' and not email.get('sendAt')):
                            row.update(status='HOLD', checked_at=mailer.stamp(datetime.now(UTC)),
                                       reason='Ранее подтверждённое назначение исчезло; требуется ручная сверка')
                            continue
                        if recovering and email.get('status') == 'Draft':
                            if row.get('id') != eid or email.get('id') != eid or email.get('accountId') not in (None, '', row['account_id']):
                                raise ValueError('Изменена привязка Email/Account')
                            if email.get('dateSent') not in (None, '') or 'dateSent' not in email or 'sendAt' not in email:
                                raise ValueError('CRM не подтвердила состояние Draft')
                            if email['sendAt'] not in (None, ''):
                                mailer.utc(email['sendAt'])
                            if not row.get('schedule_intent') and row.get('slot'):
                                row['schedule_intent'] = row['slot']
                        row.update(email=mailer.address(email) if eid in old else row['email'],
                                   slot=email.get('sendAt'), checked_at=mailer.stamp(datetime.now(UTC)))
                        row['status'] = ('SENT' if email.get('status') == 'Sent' else
                                         'SCHEDULED' if email.get('status') == 'Draft' and email.get('sendAt') else 'QUEUED')
                        if row['status'] == 'SENT':
                            row['dateSent'] = email.get('dateSent')
                        row['reason'] = ''
                        if row['status'] == 'SCHEDULED' and mailer.utc(row['slot']) < datetime.now(UTC) - timedelta(minutes=20):
                            row['reason'] = 'Слот прошёл; CRM ещё не подтвердила Sent'
                        if eid in old or eid in old_relations:
                            if row['status'] == 'QUEUED':
                                row.update(status='HOLD', reason='Старая партия: автоматическое изменение запрещено')
                            continue
                        if email.get('status') == 'Sent' and not row.get('observed_draft'):
                            # Historical Sent records are read-only, including their deals.
                            continue
                        if email.get('status') == 'Draft':
                            row['observed_draft'] = True
                        if row.get('binding_hold'):
                            raise ValueError('Изменена привязка очереди')
                        if email.get('parentType') != 'Account' or email.get('parentId') != row['account_id'] or mailer.address(email) != row['email']:
                            raise ValueError('Изменён Account/получатель')
                        if email.get('status') not in ('Draft', 'Sent'):
                            raise ValueError('Неожиданный статус Email')
                        included = choices.get(row.get('source_id'), row.get('mailing_enabled', True))
                        if included is not True and row['status'] not in ('SENT', 'SCHEDULED'):
                            row.update(status='HOLD' if recovering else 'EXCLUDED',
                                       reason='Оператор исключил из автоматической рассылки')
                            continue
                        if row['status'] in ('SENT', 'SCHEDULED'):
                            row.pop('schedule_retry_at', None)
                            if row['status'] == 'SCHEDULED' and row.get('schedule_intent'):
                                row['schedule_intent'] = row['slot']
                            if apply and not recovery:
                                self.deal(api, row, stages, deals)
                            continue
                        if row.get('schedule_intent') and not recovering:
                            raise ValueError(UNKNOWN_PUT)
                        if email.get('dateSent') or 'dateSent' not in email or 'sendAt' not in email:
                            raise ValueError('CRM не подтвердила Draft без dateSent и sendAt')
                        if recovering and row.get('dateSent'):
                            raise ValueError('В журнале уже есть дата отправки')
                        if not restore and row.get('pause_history') and not row.get('schedule_intent'):
                            row.update(status='WAITING_APPROVAL', reason='Требуется подтверждение восстановления партии')
                            continue
                        automatic = (not restore and str(row.get('source_id') or '').startswith('web-account-')
                                     and (not recovering or row.get('admission', {}).get('automatic') is True))
                        admission = (self.auto_admission(eid, row, email) if automatic else
                                     self.admission(eid, row['account_id'], row['email'], row))
                        if not admission or (restore and admission['basis'] != INDIVIDUAL):
                            row.update(status='HOLD' if automatic or recovering else 'WAITING_APPROVAL',
                                       reason='Не подтверждены материалы или основание первого касания'
                                       if automatic else NO_PERMISSION)
                            continue
                        individual = admission['basis'] == INDIVIDUAL
                        if (individual and recovering and not restore
                                and row.get('admission', {}).get('basis') != INDIVIDUAL):
                            raise ValueError('Требуется подтверждение восстановления партии')
                        if recovering:
                            self.deal(api, row, stages, deals, verify_only=True)
                        if not row.get('recipient_verified'):
                            raise ValueError('Адресат не подтверждён')
                        if individual and (email.get('id') != eid
                                           or email.get('accountId') not in (None, '', row['account_id'])):
                            raise ValueError('Изменена привязка Email/Account')
                        validation, reason = mailer.validate(email, {}, config)
                        if (validation != 'READY' or counts[row['email']] > 1
                                or other_counts[row['email']]
                                or (individual and account_emails.get(row['account_id'], set()) - {eid})):
                            raise ValueError(reason if validation != 'READY' else 'Повтор адресата в очереди')
                        if not config['enabled'] or config['dry_run']:
                            row['reason'] = 'Планирование приостановлено настройками mailer'
                            if recovering:
                                row['status'] = 'HOLD'
                            continue
                        document = api.get('Document', row['document_id'])
                        files = email.get('attachmentsIds') or []
                        sha = row.get('pdf_sha256')
                        if not sha or not document.get('fileId') or len(files) != 1 or any(
                                hashlib.sha256(api.file(fid)).hexdigest() != sha for fid in [document['fileId'], *files]):
                            raise ValueError('PDF не подтверждён по SHA-256')
                        account = api.get('Account', row['account_id'])
                        if account.get('deleted'):
                            raise ValueError('Account удалён')
                        self.check_refusal(account, row)
                        self.check_first_contact_stops(row)
                        if individual:
                            self.check_individual(account, row, admission)
                            links = api.request('GET', 'Document/' + row['document_id'] + '/accounts')
                            if links.get('total') != 1 or [link.get('id') for link in links.get('list', [])] != [row['account_id']]:
                                raise ValueError('Document не привязан к Account')
                        history = row.get('pause_history')
                        if individual and history and draft_hash(email) != history[-1].get('draft_sha256'):
                            raise ValueError('Черновик изменился после приостановки')
                        if restore:
                            slot = next_slot(datetime.now(UTC), used, self.directory / 'mailing-settings.json',
                                             reserved=reserved)
                            used.append(mailer.utc(slot))
                            plan[eid] = (email, admission)
                            row.update(status='READY', reason=mailer.utc(slot).astimezone(MOSCOW).isoformat())
                            continue
                        if not apply:
                            self.available_slot(api, mailer, state, eid)
                            row.update(status='READY', reason='Можно назначить слот по штатному графику')
                            continue
                        if not recovering:
                            self.deal(api, row, stages, deals)
                        self.schedule(api, mailer, state, eid, email, admission)
                    except ValueError as exc:
                        row.update(status=row['status'] if row['status'] in ('SENT', 'SCHEDULED') else 'HOLD', reason=str(exc))
                    except Exception:
                        row.update(status=row['status'] if row['status'] in ('SENT', 'SCHEDULED') else 'HOLD',
                                   reason=UNKNOWN_PUT if recovering else 'Проверка CRM/журнала не пройдена; требуется сверка')
                    finally:
                        if recovery:
                            results[eid] = (row['status'], row['reason'])
                        if not restore and (apply or not recovery):
                            espo.save(self.path, state)
                if restore:
                    token = digest({
                        'settings': self.load_settings(),
                        'results': {eid: (status, '' if status == 'READY' else reason)
                                    for eid, (status, reason) in results.items()},
                        'plan': {eid: (email, admission, state[eid])
                                 for eid, (email, admission) in plan.items()},
                    })
                    if apply:
                        if confirmation != token:
                            raise ValueError('План восстановления изменился; повторите предпросмотр')
                        for eid, (email, admission) in plan.items():
                            row = state[eid]
                            self.schedule(api, mailer, state, eid, email, admission, restore=True)
                            results[eid] = (row['status'], mailer.utc(row['slot']).astimezone(MOSCOW).isoformat()
                                            if row['status'] == 'SCHEDULED' else row['reason'])
                            if row['status'] == 'HOLD':
                                for remaining in plan.keys() - {eid}:
                                    if results[remaining][0] == 'READY':
                                        results[remaining] = ('DEFERRED', 'Требуется новый предпросмотр')
                                break
                    return token, results
                if recovery:
                    return token, results
            self.checked_at = datetime.now(UTC)
            self.error = ''

    def first_touch_occupancy(self, api, mailer, state, eid=None):
        origin = getattr(api, 'base_url', None)
        if origin in (None, espo.API_URL):
            origin = espo.PUBLIC_API_URL
        repeats = {}
        for entry in repeat_transfers(self.directory, origin).values():
            repeat_id = entry['steps']['email']['id']
            repeats[repeat_id] = entry if repeat_id not in repeats else None
        used, reserved = [], set()
        for item in mailer.API.scheduled(api):
            slot = mailer.utc(item['sendAt'])
            entry = repeats.get(item['id'])
            if entry and item['id'] not in state:
                latest = api.get('Email', item['id'])
                if repeat_draft_matches(entry, latest) and latest.get('sendAt') == item['sendAt']:
                    reserved.add(slot)
                    continue
            used.append(slot)
        for other, row in state.items():
            if other != eid and row.get('schedule_intent'):
                used.append(mailer.utc(row['schedule_intent']))
            used.extend(mailer.utc(pause['sendAt']) for pause in row.get('pause_history', [])
                        if pause.get('sendAt'))
        return used, reserved

    def available_slot(self, api, mailer, state, eid):
        used, reserved = self.first_touch_occupancy(api, mailer, state, eid)
        return next_slot(datetime.now(UTC), used, self.directory / 'mailing-settings.json', reserved=reserved)

    def schedule(self, api, mailer, state, eid, email, admission, *, restore=False):
        row = state[eid]
        slot = self.available_slot(api, mailer, state, eid)
        config = mailer.config_at(self.legacy)
        if not config['enabled'] or config['dry_run']:
            raise ValueError('Настройки изменились')
        if api.get('Email', eid) != email:
            raise ValueError('Email изменён перед планированием')
        current_admission = (self.auto_admission(eid, row, email) if admission.get('automatic') is True else
                             self.admission(eid, row['account_id'], row['email'], row))
        if current_admission != admission:
            raise ValueError(NO_PERMISSION)
        account = api.get('Account', row['account_id'])
        if account.get('deleted'):
            raise ValueError('Account удалён')
        self.check_refusal(account, row)
        self.check_first_contact_stops(row)
        if admission['basis'] == INDIVIDUAL:
            self.check_individual(account, row, admission)
        health = mail_health.read(self.health_path)
        if (health.get('smtp', {}).get('outage_since')
                or (os.environ.get('LEXRADAR_MAIL_HEALTH') == '1'
                    and mail_health.status(health, 'smtp', datetime.now(UTC)) != 'OK')):
            raise ValueError('Планирование приостановлено до подтверждения работы SMTP')
        if restore:
            row.setdefault('admission_restore_history', []).append({
                'at': mailer.stamp(datetime.now(UTC)),
                'previous_slot': row.get('slot'),
                'previous_intent': row.get('schedule_intent'),
                'previous_status': row['status'],
                'previous_reason': row.get('reason'),
                'sendAt': slot, 'admission': admission,
            })
        if row.get('mail_slot_missing'):
            missing = row['mail_slot_missing']
            missing.setdefault('replacement_history', []).append({
                'at': datetime.now(UTC).isoformat(), 'sendAt': slot,
                'previous_failure_at': missing.pop('smtp_failed_at', None),
            })
            missing['replacement_intent'] = slot
        row.update(admission=admission, schedule_intent=slot, status='HOLD', reason=UNKNOWN_PUT,
                   scheduled_draft_sha256=draft_hash(email),
                   schedule_retry_at=mailer.stamp(datetime.now(UTC) + RECOVERY_INTERVAL))
        espo.save(self.path, state)
        try:
            api.request('PUT', 'Email/' + eid, {'sendAt': slot})
            check = api.get('Email', eid)
            if check.get('status') == 'Sent':
                row.update(status='SENT', slot=check.get('sendAt'), dateSent=check.get('dateSent'))
            elif (check.get('status') == 'Draft' and check.get('sendAt') == slot
                  and 'dateSent' in check and check['dateSent'] in (None, '')
                  and draft_hash(check) == draft_hash(email)):
                row.update(status='SCHEDULED', slot=slot)
            else:
                return
        except Exception:
            return
        row.pop('schedule_retry_at', None)
        row['reason'] = ''
        if row.get('mail_slot_missing'):
            row.setdefault('mail_slot_history', []).append(
                dict(row.pop('mail_slot_missing'), observed_status=row['status'], observed_slot=row.get('slot')))
        espo.save(self.path, state)

    def start(self, *, resume_transfers=None):
        def watch_mail():
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            while not self.stop.is_set():
                try:
                    with (self.directory / 'mail-health.lock').open('a') as lock:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        mail_health.poll(self.health_path)
                except (OSError, ValueError):
                    pass
                self.stop.wait(mail_health.POLL_INTERVAL.total_seconds())

        def work():
            while not self.stop.is_set():
                self.wake.clear()
                self.attempted_at = datetime.now(UTC)
                try:
                    self.cycle()
                except Exception:
                    self.error = 'Сверка CRM не завершена; показаны последние сохранённые данные. Планирование заблокировано.'
                if resume_transfers:
                    try:
                        resume_transfers()
                    except (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error):
                        pass
                self.wake.wait(60)
        threading.Thread(target=watch_mail, name='lexradar-mail-health', daemon=True).start()
        self.thread = threading.Thread(target=work, name='lexradar-mailing', daemon=True)
        self.thread.start()

    def health_html(self):
        return mail_health.html(self.health_path, mail_health.read(self.path))

    def close(self):
        self.stop.set()
        self.wake.set()

    @staticmethod
    def historical_hold(row):
        return row['status'] == 'HOLD' and any(row.get(key) for key in
                                              ('mail_slot_missing', 'slot', 'schedule_intent', 'pause_pending'))

    def summary(self):
        """Read the atomic saved journal without waiting for cycle's CRM lock."""
        now = datetime.now(UTC)

        def timestamp(value):
            if not value:
                return None
            parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
            return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)

        def local(value):
            return value.astimezone(MOSCOW).strftime('%d.%m.%Y %H:%M МСК') if value else '—'

        result = dict(queued='—', sent='—', sent_today='Нет данных', scheduled='—', historical_hold='—', nearest='—', finish='—',
                      reserve='—', reserve_status='Прогноз недоступен', reserve_color='#64748b',
                      checked_at='—', attempted_at=local(self.attempted_at), updated_at=local(now), stale=True,
                      freshness='Данные устарели: сохранённая сверка недоступна.')
        try:
            settings = self.load_settings()
            start, end = (int(settings[k][:2]) * 60 + int(settings[k][3:]) for k in ('start_time', 'end_time'))
            capacity = len(range(start, end, settings['interval_minutes']))
            days = ', '.join(('Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс')[d - 1] for d in settings['weekdays'])
            result['schedule'] = f"{days}, {settings['start_time']}–{settings['end_time']}, каждые {settings['interval_minutes']} мин · Europe/Moscow"
        except ValueError as exc:
            result['schedule'] = str(exc)
            capacity = None
        try:
            state = json.loads(self.path.read_text())
            if not isinstance(state, dict) or any(not isinstance(r, dict) or not isinstance(r.get('status'), str)
                                                  for r in state.values()):
                return result
            rows = list(state.values())
            counts = Counter(r['status'] for r in rows)
            result.update(queued=counts['QUEUED'] + counts['SCHEDULED'] + counts['WAITING_APPROVAL'],
                          sent=counts['SENT'])
            result['historical_hold'] = sum(self.historical_hold(row) for row in rows)
            active = [row for row in rows if row['status'] not in ('SENT', 'EXCLUDED')
                      and not self.historical_hold(row)]
            checks = [timestamp(row.get('checked_at')) for row in active]
            checked = (min(checks) if all(checks) else None) if checks else self.checked_at
            stale = (bool(self.error) or checked is None or (now - checked).total_seconds() > 180
                     or any(t > now for t in checks if t))
            result.update(checked_at=local(checked), stale=stale,
                          freshness='Данные устарели или сверка неполна.' if stale else 'Данные актуальны по сохранённой сверке.')
            slots = [timestamp(r.get('slot')) for r in rows if r['status'] == 'SCHEDULED']
            slots = [s for s in slots if s and s > now]
            today = now.astimezone(MOSCOW).date()
            sent_today = unknown_sent = 0
            for row in rows:
                if row['status'] != 'SENT':
                    continue
                try:
                    date = timestamp(row.get('dateSent'))
                except (ValueError, TypeError, AttributeError):
                    date = None
                if date is None or date > now:
                    unknown_sent += 1
                elif date.astimezone(MOSCOW).date() == today:
                    sent_today += 1
            result['sent_today'] = sent_today
            if unknown_sent:
                result.update(stale=True, freshness=result['freshness'] +
                              f' «Отправлено сегодня»: данные неполны, у {unknown_sent} SENT дата отправки неизвестна или некорректна; они не учтены.')
            result.update(scheduled=sum(s.astimezone(MOSCOW).date() == today for s in slots),
                          nearest=local(min(slots)) if slots else '—')
            valid = slots and len(set(slots)) == len(slots)
            result['finish'] = local(max(slots)) if valid else 'Не определено'
            if valid and capacity:
                days = len(slots) / capacity
                result.update(reserve=f'{days:.1f}'.replace('.', ','),
                              reserve_status='Запас достаточный' if days >= 5 else 'Пора пополнять очередь' if days >= 1 else 'Срочно пополнить очередь',
                              reserve_color='#16803c' if days >= 5 else '#b77900' if days >= 1 else '#c62828')
        except (OSError, ValueError, TypeError, AttributeError):
            result.update(stale=True, freshness='Данные устарели: журнал недоступен или содержит некорректные даты.')
        return result

    def summary_html(self):
        summary = self.summary()
        content = '<article id="mailing-summary"><h2>Рассылка LexRadar</h2>'

        def metric(title, number, subtitle, key, accent=None):
            style = ('color:' + accent + ';') if accent else ''
            return ('<div style="background:#f5f7fb;border:1px solid #e6eaf0;'
                    'border-radius:12px;padding:24px;min-width:0">'
                    '<div style="font-size:22px;color:#64748b;margin-bottom:10px">' + esc(title) + '</div>'
                    '<div style="font-size:52px;font-weight:750;line-height:1.2;' + style + '" data-mailing="' + key + '">' + esc(str(number)) + '</div>'
                    '<div style="font-size:20px;color:#64748b;margin-top:8px">' + subtitle + '</div></div>')

        content += '<div style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;margin:18px 0">'
        content += metric('В очереди', summary['queued'], 'писем к отправке', 'queued')
        content += metric('Слоты на сегодня', summary['scheduled'], 'по сохранённой очереди', 'scheduled')
        content += metric('Отправлено сегодня', summary['sent_today'], 'по данным CRM', 'sent_today')
        content += metric('Запас рассылки', summary['reserve'], 'раб. дня · <span data-mailing="reserve_status">' + esc(summary['reserve_status']) + '</span>', 'reserve', summary['reserve_color'])
        content += '</div>'
        content += '<div style="border-top:1px solid #e6eaf0;padding-top:14px;margin-top:8px">'
        content += '<p style="font-weight:600;margin:0 0 6px">Завершение очереди: <span data-mailing="finish">' + esc(summary['finish']) + '</span></p>'
        content += '<p style="color:#64748b;font-size:20px;margin:0">Ближайшая отправка: <span data-mailing="nearest">' + esc(summary['nearest']) + '</span></p>'
        content += '</div>'
        content += ('<p><a href="/mailing?status=historical_hold">HOLD по прежним назначениям</a> · '
                    '<span data-mailing="historical_hold">' + esc(summary['historical_hold']) + '</span></p>')
        content += '<p>Новые назначения: <span data-mailing="schedule">' + esc(summary['schedule']) + '</span></p>'
        content += ('<p style="color:#64748b;font-size:12px">Последняя попытка: '
                    '<span data-mailing="attempted_at">' + esc(summary['attempted_at']) + '</span>'
                    ' · сохранённая сверка: <span data-mailing="checked_at">' + esc(summary['checked_at']) +
                    '</span>. <span data-mailing="freshness">' + esc(summary['freshness']) + '</span></p>')
        return content + '<a href="/mailing">Подробнее</a></article>'

    def html(self, details=False, status=''):
        def timestamp(value):
            if not value:
                return None
            parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
            return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)

        def local(value):
            return value.astimezone(MOSCOW).strftime('%d.%m.%Y %H:%M МСК') if value else '—'

        content = self.summary_html()
        if not details:
            return content
        content += '<article><h2>Очередь рассылки</h2>'
        try:
            rows = list(json.loads(self.path.read_text()).values())
            statuses = {row['status'] for row in rows}
        except (OSError, ValueError, AttributeError, TypeError, KeyError):
            return content + '<p>Журнал очереди недоступен.</p></article>'
        content += '<form method="get" action="/mailing"><label>Статус <select name="status"><option value="">Все</option>'
        if any(self.historical_hold(row) for row in rows):
            statuses.add('historical_hold')
        for value in sorted(statuses):
            label = 'HOLD по прежним назначениям' if value == 'historical_hold' else value
            content += '<option value="' + esc(value) + '"' + (' selected' if status == value else '') + '>' + esc(label) + '</option>'
        content += '</select></label> <button>Показать</button></form><table><thead><tr><th>Организация</th><th>Email</th><th>Статус</th><th>Слот</th><th>Причина</th></tr></thead><tbody>'
        for row in rows:
            historical = self.historical_hold(row)
            if status and status != row['status'] and not (status == 'historical_hold' and historical):
                continue
            try:
                slot = local(timestamp(row.get('slot')))
            except (ValueError, TypeError):
                slot = 'Не определено'
            label = 'HOLD · прежнее назначение' if historical else row['status']
            content += '<tr>' + ''.join('<td>' + esc(v) + '</td>' for v in (
                row.get('name', ''), row.get('email', ''), label, slot, row.get('reason', ''))) + '</tr>'
        return content + '</tbody></table></article>'


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--preview-recovery', action='store_true')
    mode.add_argument('--apply-recovery', metavar='PREVIEW_TOKEN')
    mode.add_argument('--preview-admission', action='store_true')
    mode.add_argument('--apply-admission', metavar='PREVIEW_TOKEN')
    mode.add_argument('--preview-restore-admission', action='store_true')
    mode.add_argument('--apply-restore-admission', metavar='PREVIEW_TOKEN')
    args = parser.parse_args()
    current = SETTINGS_PATH.parent
    if args.preview_admission or args.apply_admission is not None:
        try:
            token, results = Mailing(current).pause_unadmitted(args.apply_admission)
        except Exception as exc:
            detail = str(exc) if isinstance(exc, ValueError) else 'Проверьте CRM и журнал, затем повторите предпросмотр'
            parser.exit(1, f'Сверка приостановки не завершена. {detail}\n')
        for eid, (status, reason) in sorted(results.items()):
            print(eid, status, reason)
        print('Всего', len(results), dict(Counter(status for status, _ in results.values())))
        if args.preview_admission and any(status in ('PAUSE', 'RECONCILE') for status, _ in results.values()):
            print('Токен подтверждения', token)
    elif (args.preview_recovery or args.apply_recovery is not None
          or args.preview_restore_admission or args.apply_restore_admission is not None):
        restore = args.preview_restore_admission or args.apply_restore_admission is not None
        preview = args.preview_restore_admission or args.preview_recovery
        confirmation = args.apply_restore_admission if restore else args.apply_recovery
        try:
            token, results = Mailing(current).cycle(apply=not preview, recovery=True,
                                                     confirmation=confirmation, restore=restore)
        except Exception as exc:
            detail = str(exc) if isinstance(exc, ValueError) else 'Проверьте доступность CRM и блокировки очереди'
            parser.exit(1, f'Сверка не завершена. {detail}\n')
        for eid, (status, reason) in sorted(results.items()):
            print(eid, status, reason)
        print('Всего', len(results), dict(Counter(status for status, _ in results.values())))
        if preview and results and (not restore or any(status == 'READY' for status, _ in results.values())):
            print('Токен подтверждения', token)
    else:
        # GET-only check uses a disposable journal.
        import tempfile
        import shutil
        with tempfile.TemporaryDirectory(prefix='lexradar-mailing-check-') as temporary:
            if (current / 'mailing.json').exists():
                shutil.copy2(current / 'mailing.json', Path(temporary) / 'mailing.json')
            queue = Mailing(temporary)
            try:
                queue.cycle(apply=False)
                state = json.loads(queue.path.read_text())
                print('GET-only:', dict(Counter(r['status'] for r in state.values())))
            except Exception:
                print('HOLD: GET-проверка CRM не завершена; рабочие журналы и CRM не изменены')
                raise SystemExit(1)
