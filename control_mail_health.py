"""Consume read-only EspoCRM mail observations without handling mail credentials."""
import json
import os
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode, urlsplit
from urllib.request import Request

from control_pages import esc
from src.lexradar import espo_export as espo

UTC = timezone.utc
POLL_INTERVAL = timedelta(seconds=60)
OBSERVATION_MAX_AGE = timedelta(minutes=15)
FRESH = OBSERVATION_MAX_AGE + timedelta(minutes=5)
REASONS = {
    'AUTH': 'Ошибка авторизации',
    'TLS': 'Ошибка защищённого соединения',
    'CONNECT': 'Почтовый сервер недоступен',
    'TIMEOUT': 'Почтовый сервер не ответил вовремя',
    'UNAVAILABLE': 'Проверка недоступна',
    'DISABLED': 'Адаптер проверки не подключён',
}


def timestamp(value):
    try:
        result = datetime.fromisoformat(value)
        return result.astimezone(UTC) if result.tzinfo else None
    except (ValueError, TypeError):
        return None


def read(path):
    try:
        data = json.loads(path.read_text())
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def observation(raw, protocol, now):
    item = raw.get(protocol)
    if isinstance(item, dict):
        checked = timestamp(item.get('checked_at'))
        status, reason = item.get('status'), item.get('reason')
        if checked and now - OBSERVATION_MAX_AGE <= checked <= now:
            if status == 'OK' and reason is None:
                return status, '', checked.isoformat()
            if status == 'ERROR' and reason in ('AUTH', 'TLS', 'CONNECT', 'TIMEOUT'):
                return status, REASONS[reason], checked.isoformat()
    return 'UNKNOWN', REASONS['UNAVAILABLE'], None


def live_observations(api):
    try:
        raw = api.request("GET", "LexRadarMailHealth")
    except espo.Hold:
        raw = {}
    now = datetime.now(UTC)
    return {protocol: dict(zip(("status", "reason", "checked_at"), observation(raw, protocol, now)))
            for protocol in ("imap", "smtp")}


def smtp_failures(raw, now):
    items = raw.get('smtp_failures')
    if not isinstance(items, list):
        return {}
    failures = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        eid, slot = item.get('email_id'), item.get('send_at')
        failed = timestamp(item.get('failed_at'))
        if (isinstance(eid, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,64}', eid)
                and isinstance(slot, str) and re.fullmatch(r'\d{4}-\d\d-\d\d \d\d:\d\d:\d\d', slot)
                and item.get('reason') in ('AUTH', 'TLS', 'CONNECT', 'TIMEOUT')
                and failed and now - timedelta(days=30) <= failed <= now):
            failures[(eid, slot)] = failed.isoformat()
    return failures


def notify(message):
    token = os.environ.get('LEXRADAR_TELEGRAM_BOT_TOKEN', '')
    chat = os.environ.get('LEXRADAR_TELEGRAM_CHAT_ID', '')
    if not re.fullmatch(r'\d+:[A-Za-z0-9_-]+', token) or not re.fullmatch(r'-?\d+', chat):
        return 'Telegram не настроен'
    request = Request('https://api.telegram.org/bot' + token + '/sendMessage',
                      data=urlencode({'chat_id': chat, 'text': message}).encode())
    try:
        with espo.build_opener(espo.NoRedirect).open(request, timeout=10) as response:
            if json.load(response).get('ok') is True:
                return ''
    except Exception:
        pass
    return 'Доставка уведомления Telegram не подтверждена'


def poll(path, api=None):
    now = datetime.now(UTC)
    saved = read(path)
    enabled = os.environ.get('LEXRADAR_MAIL_HEALTH') == '1'
    last = timestamp(saved.get('attempted_at'))
    if saved.get('enabled') is enabled and last and timedelta(0) <= now - last < POLL_INTERVAL:
        return
    raw = {}
    if enabled:
        try:
            if api is None:
                url = urlsplit(os.environ.get('LEXRADAR_MAIL_HEALTH_ORIGIN', ''))
                if (url.scheme != 'https' or not url.hostname or url.username is not None
                        or url.path not in ('', '/') or url.query or url.fragment):
                    raise ValueError('HTTPS EspoCRM origin required')
                api = espo.API(base_url=f'https://{url.netloc}/api/v1/')
            raw = api.request('GET', 'LexRadarMailHealth')
            if not isinstance(raw, dict):
                raw = {}
        except Exception:
            pass
    messages = []
    for protocol in ('smtp', 'imap'):
        previous = saved.get(protocol, {})
        status, reason, checked = observation(raw, protocol, datetime.now(UTC))
        observed = timestamp(checked)
        previous_observed = timestamp(previous.get('last_observed_at'))
        if observed and previous_observed and observed < previous_observed:
            status, reason, checked = 'UNKNOWN', REASONS['UNAVAILABLE'], None
        if not enabled:
            reason = REASONS['DISABLED']
        outage = previous.get('outage_since')
        if status == 'ERROR' and not outage:
            outage = checked
            messages.append(f'LexRadar · {protocol.upper()} — авария. {reason}.' +
                            (' Контроль ответов и недоставок недоступен.' if protocol == 'imap' else ''))
        elif status == 'OK' and outage:
            messages.append(f'LexRadar · {protocol.upper()} — работа восстановлена.')
            outage = None
        saved[protocol] = {
            'status': status, 'reason': reason, 'checked_at': checked,
            'last_observed_at': checked or previous.get('last_observed_at'),
            'last_ok': checked if status == 'OK' else previous.get('last_ok'),
            'outage_since': outage,
            'outage_reason': (reason if status == 'ERROR' else previous.get('outage_reason')) if outage else None,
        }
    failures = smtp_failures(raw, datetime.now(UTC))
    saved.update(enabled=enabled, attempted_at=now.isoformat(),
                 smtp_failures=[dict(email_id=eid, send_at=slot, failed_at=failed)
                                for (eid, slot), failed in failures.items()])
    # Persist transitions before sending to avoid duplicates after an uncertain delivery.
    if messages:
        saved['telegram_error'] = 'Доставка уведомления Telegram не подтверждена'
    espo.save(path, saved)
    if messages:
        saved['telegram_error'] = notify('\n'.join(messages))
        espo.save(path, saved)


def status(data, protocol, now):
    item = data.get(protocol, {})
    observed = timestamp(item.get('checked_at'))
    if not observed or not timedelta(0) <= now - observed <= FRESH:
        return 'UNKNOWN'
    return item.get('status', 'UNKNOWN')


def status_html(protocol, current):
    colors = {'OK': '#166534', 'ERROR': '#991b1b', 'UNKNOWN': '#4b5563'}
    current = current if current in colors else 'UNKNOWN'
    return f'<strong style="color:{colors[current]}">{esc(protocol.upper())} · {current}</strong>'


def recovery_confirmed(health, now, failed_at, email, eid):
    last_ok = timestamp(health.get('smtp', {}).get('last_ok'))
    failure = timestamp(failed_at)
    return bool(status(health, 'smtp', now) == 'OK'
                and last_ok and failure and now - timedelta(days=30) <= failure < last_ok <= now
                and email.get('id') == eid and email.get('status') == 'Draft'
                and 'sendAt' in email and email['sendAt'] in (None, '')
                and 'dateSent' in email and email['dateSent'] in (None, ''))


def html(path, queue):
    data = read(path)
    now = datetime.now(UTC)
    parts = ['<article><h2>Почтовый сервис</h2>']
    warning = ' role="alert" style="border-left:4px solid #b91c1c;padding:.5rem;color:#991b1b;background:#fef2f2"'
    for protocol in ('smtp', 'imap'):
        item = data.get(protocol, {})
        current = status(data, protocol, now)
        outage = timestamp(item.get('outage_since'))
        detail = ''
        if current != 'OK':
            detail += ' · ' + (item.get('reason') or 'Нет свежей проверки')
        if outage:
            minutes = max(0, int((now - outage).total_seconds() // 60))
            if current == 'UNKNOWN' and item.get('outage_reason') != item.get('reason'):
                detail += ' · последняя подтверждённая причина: ' + (item.get('outage_reason') or 'неизвестна')
            detail += f' · сбой длится {minutes // 60} ч {minutes % 60:02d} мин'
        if protocol == 'imap' and current != 'OK':
            detail += ' · контроль ответов и недоставок недоступен'
        parts.append(f'<p{warning if current == "ERROR" else ""}>'
                     f'{status_html(protocol, current)}{esc(detail)}</p>')
    missing = [row['mail_slot_missing'] for row in queue.values() if row.get('mail_slot_missing')]
    if missing:
        confirmed = sum(bool((event := timestamp(item.get('smtp_failed_at')))
                             and timedelta(0) <= now - event <= FRESH) for item in missing)
        if confirmed:
            parts.append(f'<p{warning}>Подтверждённые отказы SMTP по пропавшим слотам '
                         f'за последние 20 минут · {confirmed}</p>')
        if len(missing) > confirmed:
            parts.append(f'<p>Слоты на сверке · {len(missing) - confirmed}. '
                         'Дата обнаружения не подтверждает время исчезновения.</p>')
    recent = timestamp(data.get('attempted_at'))
    failures = {item['email_id'] for item in data.get('smtp_failures', [])
                if timestamp(item['failed_at']) and now - timestamp(item['failed_at']) <= FRESH}
    if recent and now - recent <= FRESH and len(failures) >= 3:
        parts.append(f'<p{warning}>Систематические ошибки SMTP · писем за последние 20 мин {len(failures)}</p>')
    if data.get('telegram_error'):
        parts.append('<p>' + esc(data['telegram_error']) + '</p>')
    return ''.join(parts) + '</article>'
