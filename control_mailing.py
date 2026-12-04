"""Durable cumulative CRM queue. Legacy mailer files and its deals are read-only."""
import fcntl
import hashlib
import importlib
import json
import sqlite3
import threading
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

from src.lexradar import espo_export as espo
from control_pages import esc

LEGACY = Path('/home/golkonst/lexradar-mailer')
JOURNAL = Path.home() / '.local/state/lexradar/crm-prepare.json'
MOSCOW = ZoneInfo('Europe/Moscow')
UTC = timezone.utc
UNKNOWN_PUT = 'Неизвестный исход PUT при назначении sendAt'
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


def next_slot(now, used, settings_path=SETTINGS_PATH):
    settings = load_settings(settings_path)
    start, end = (int(settings[key][:2]) * 60 + int(settings[key][3:])
                  for key in ('start_time', 'end_time'))
    interval = settings['interval_minutes']
    # Append after every existing future sendAt, including the protected old batch.
    after = max([now + timedelta(minutes=10), *used])
    local = after.astimezone(MOSCOW)
    for day in range(366):
        date = local.date() + timedelta(days=day)
        if date.isoweekday() in settings['weekdays']:
            for minute in range(start, end, interval):
                slot = datetime(date.year, date.month, date.day, minute // 60,
                                minute % 60, tzinfo=MOSCOW)
                if slot > after and all(slot - occupied >= timedelta(minutes=interval) for occupied in used):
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


class Mailing:
    def __init__(self, directory, journal=JOURNAL, legacy=LEGACY):
        self.directory = Path(directory)
        self.path = self.directory / 'mailing.json'
        self.journal, self.legacy = Path(journal), Path(legacy)
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.thread = None
        self.error = ''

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

    def send_authorized(self, eid, account_id, email):
        if not account_id or not email:
            return False
        try:
            permissions = json.loads((self.directory / 'mailing-permissions.json').read_text())
        except (OSError, ValueError):
            return False
        permission = permissions.get(eid) if isinstance(permissions, dict) else None
        return (isinstance(permission, dict)
                and permission.get('advertising_send_authorized') is True
                and permission.get('account_id') == account_id
                and isinstance(permission.get('email'), str)
                and permission['email'].strip().casefold() == email.casefold()
                and isinstance(permission.get('evidence_source'), str)
                and bool(permission['evidence_source'].strip()))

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
        if resumed and not self.send_authorized(eid, result['account_id'], email):
            return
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

    def cycle(self, api=None, apply=True, recovery=False, confirmation=None):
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
                and row.get('schedule_intent') and row.get('status') in ('HOLD', 'QUEUED')
                and (row.get('schedule_retry_at') or not (row.get('slot') or row.get('dateSent')))
            }
            if recovery:
                token = hashlib.sha256(json.dumps(sorted(candidates)).encode()).hexdigest()
                if apply and confirmation != token:
                    raise ValueError('Состав партии изменился; повторите предпросмотр')
                if not candidates:
                    return token, {}
            else:
                for eid, item in old.items():
                    if eid in archived:
                        continue
                    state.setdefault(eid, dict(id=eid, name=item.get('name', ''), email='',
                                              status='HOLD', reason='Состояние CRM ещё не подтверждено', slot=None))
                espo.save(self.path, state)
            api = api or espo.API()
            config = mailer.config_at(self.legacy)
            results = {}
            # Share the existing mailer's lock, without writing its files.
            with (self.legacy / '.mailer.lock').open('r') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                emails = all_rows(api, 'Email')
                listed = {e['id']: e for e in emails}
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
                items = {}
                deferred = set()
                for eid, row in state.items():
                    if eid not in targets:
                        continue
                    retry_at = row.get('schedule_retry_at')
                    if eid in candidates and not recovery and not retry_at:
                        deferred.add(eid)
                        continue
                    if eid in candidates and retry_at and datetime.now(UTC) < mailer.utc(retry_at):
                        deferred.add(eid)
                        results[eid] = ('HOLD', 'Ещё не наступил срок повторной сверки')
                        continue
                    if eid in candidates and apply and (retry_at or recovery):
                        row['schedule_retry_at'] = mailer.stamp(datetime.now(UTC) + RECOVERY_INTERVAL)
                        espo.save(self.path, state)
                    try:
                        items[eid] = api.get('Email', eid)
                    except Exception:
                        continue
                counts = Counter()
                for eid, row in state.items():
                    email = items.get(eid, listed.get(eid, {}))
                    if email.get('status') in ('Draft', 'Sent'):
                        counts[mailer.address(email) or row.get('email', '')] += 1
                    elif eid not in items and row.get('email'):
                        # An unreadable queue member may still block another letter.
                        counts[row['email']] += 1
                for eid, row in state.items():
                    if eid not in targets or eid in deferred:
                        continue
                    recovering = eid in candidates and (recovery or row.get('schedule_retry_at'))
                    try:
                        if eid not in items:
                            row.update(status='HOLD', reason=UNKNOWN_PUT if eid in candidates else
                                       'Письмо отсутствует или недоступно в CRM; требуется сверка')
                            continue
                        email = items[eid]
                        if (row.get('schedule_intent') and eid not in candidates
                                and email.get('status') == 'Draft' and not email.get('sendAt')):
                            row.update(status='HOLD', checked_at=mailer.stamp(datetime.now(UTC)),
                                       reason='Ранее подтверждённое назначение исчезло; требуется ручная сверка')
                            continue
                        if recovering and email.get('status') == 'Draft':
                            if row.get('id') != eid or email.get('accountId') not in (None, '', row['account_id']):
                                raise ValueError('Изменена привязка Email/Account')
                            if email.get('dateSent') not in (None, '') or 'dateSent' not in email or 'sendAt' not in email:
                                raise ValueError('CRM не подтвердила состояние Draft')
                            if email['sendAt'] not in (None, ''):
                                mailer.utc(email['sendAt'])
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
                        if row.get('transfer_resumed') and not self.send_authorized(eid, row['account_id'], row['email']):
                            row.update(status='HOLD' if recovering else 'WAITING_APPROVAL',
                                       reason='Требуется подтверждённое разрешение на отправку')
                            continue
                        if apply or recovering:
                            self.deal(api, row, stages, deals, verify_only=bool(recovering))
                        if not row.get('recipient_verified'):
                            raise ValueError('Адресат не подтверждён')
                        validation, reason = mailer.validate(email, {}, config)
                        if validation != 'READY' or counts[row['email']] > 1:
                            raise ValueError(reason if validation != 'READY' else 'Повтор адресата в очереди')
                        if not apply and not recovery:
                            continue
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
                        if api.get('Account', row['account_id']).get('deleted'):
                            raise ValueError('Account удалён')
                        used = [mailer.utc(e['sendAt']) for e in mailer.API.scheduled(api)]
                        used.extend(mailer.utc(r['schedule_intent']) for other, r in state.items()
                                    if other != eid and r.get('schedule_intent'))
                        slot = next_slot(datetime.now(UTC), used, self.directory / 'mailing-settings.json')
                        current_config = mailer.config_at(self.legacy)
                        if not current_config['enabled'] or current_config['dry_run']:
                            raise ValueError('Настройки изменились')
                        if api.get('Email', eid) != email:
                            raise ValueError('Email изменён перед планированием')
                        if not apply:
                            row.update(status='READY', reason='Можно назначить слот по штатному графику')
                            continue
                        row.update(schedule_intent=slot, status='HOLD', reason=UNKNOWN_PUT,
                                   schedule_retry_at=mailer.stamp(datetime.now(UTC) + RECOVERY_INTERVAL))
                        espo.save(self.path, state)
                        try:
                            api.request('PUT', 'Email/' + eid, {'sendAt': slot})
                            check = api.get('Email', eid)
                            if check.get('status') == 'Sent':
                                row.update(status='SENT', slot=check.get('sendAt'), dateSent=check.get('dateSent'))
                            elif (check.get('status') == 'Draft' and check.get('sendAt')
                                  and 'dateSent' in check and check['dateSent'] in (None, '')):
                                mailer.utc(check['sendAt'])
                                row.update(status='SCHEDULED', slot=check['sendAt'], schedule_intent=check['sendAt'])
                            else:
                                continue
                        except Exception:
                            continue
                        row.pop('schedule_retry_at', None)
                        row['reason'] = ''
                    except ValueError as exc:
                        row.update(status=row['status'] if row['status'] in ('SENT', 'SCHEDULED') else 'HOLD', reason=str(exc))
                    except Exception:
                        row.update(status=row['status'] if row['status'] in ('SENT', 'SCHEDULED') else 'HOLD',
                                   reason=UNKNOWN_PUT if recovering else 'Проверка CRM/журнала не пройдена; требуется сверка')
                    finally:
                        if recovery:
                            results[eid] = (row['status'], row['reason'])
                        if apply or not recovery:
                            espo.save(self.path, state)
                if recovery:
                    return token, results
            self.error = ''

    def start(self, *, resume_transfers=None):
        def work():
            while not self.stop.is_set():
                self.wake.clear()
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
        self.thread = threading.Thread(target=work, name='lexradar-mailing', daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        self.wake.set()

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

        result = dict(queued='—', sent='—', sent_today='Нет данных', scheduled='—', nearest='—', finish='—',
                      reserve='—', reserve_status='Прогноз недоступен', reserve_color='#64748b',
                      checked_at='—', updated_at=local(now), stale=True,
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
            checks = [timestamp(r.get('checked_at')) for r in rows]
            checked = min(checks) if checks and all(checks) else None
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
        content += metric('Отправится сегодня', summary['scheduled'], 'по графику', 'scheduled')
        content += metric('Отправлено сегодня', summary['sent_today'], 'по данным CRM', 'sent_today')
        content += metric('Запас рассылки', summary['reserve'], 'раб. дня · <span data-mailing="reserve_status">' + esc(summary['reserve_status']) + '</span>', 'reserve', summary['reserve_color'])
        content += '</div>'
        content += '<div style="border-top:1px solid #e6eaf0;padding-top:14px;margin-top:8px">'
        content += '<p style="font-weight:600;margin:0 0 6px">Завершение очереди: <span data-mailing="finish">' + esc(summary['finish']) + '</span></p>'
        content += '<p style="color:#64748b;font-size:20px;margin:0">Ближайшая отправка: <span data-mailing="nearest">' + esc(summary['nearest']) + '</span></p>'
        content += '</div>'
        content += '<p>Новые назначения: <span data-mailing="schedule">' + esc(summary['schedule']) + '</span></p>'
        content += '<p style="color:#64748b;font-size:12px">Данные очереди — последняя сохранённая сверка; сегодня — по Москве. <span data-mailing="freshness">' + esc(summary['freshness']) + '</span></p>'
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
            c = Counter(r['status'] for r in rows)
        except (OSError, ValueError, AttributeError, TypeError, KeyError):
            return content + '<p>Журнал очереди недоступен.</p></article>'
        content += '<form method="get" action="/mailing"><label>Статус <select name="status"><option value="">Все</option>'
        for value in sorted(c):
            content += '<option value="' + esc(value) + '"' + (' selected' if status == value else '') + '>' + esc(value) + '</option>'
        content += '</select></label> <button>Показать</button></form><table><thead><tr><th>Организация</th><th>Email</th><th>Статус</th><th>Слот</th><th>Причина</th></tr></thead><tbody>'
        for row in rows:
            if status and row['status'] != status:
                continue
            try:
                slot = local(timestamp(row.get('slot')))
            except (ValueError, TypeError):
                slot = 'Не определено'
            content += '<tr>' + ''.join('<td>' + esc(v) + '</td>' for v in (row.get('name', ''), row.get('email', ''), row['status'], slot, row.get('reason', ''))) + '</tr>'
        return content + '</tbody></table></article>'


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--preview-recovery', action='store_true')
    mode.add_argument('--apply-recovery', metavar='PREVIEW_TOKEN')
    args = parser.parse_args()
    current = SETTINGS_PATH.parent
    if args.preview_recovery or args.apply_recovery is not None:
        try:
            token, results = Mailing(current).cycle(apply=not args.preview_recovery,
                                                     recovery=True, confirmation=args.apply_recovery)
        except Exception as exc:
            detail = str(exc) if isinstance(exc, ValueError) else 'Проверьте доступность CRM и блокировки очереди'
            parser.exit(1, f'Сверка не завершена. {detail}\n')
        for eid, (status, reason) in sorted(results.items()):
            print(eid, status, reason)
        print('Всего', len(results), dict(Counter(status for status, _ in results.values())))
        if args.preview_recovery and results:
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
