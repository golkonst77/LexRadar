"""Operator view over the existing mailing queue and commercial reconciliation."""
import json
import re
import threading
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from html import escape
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from control_followup import sent_time
from control_mail_health import read, timestamp
from control_sales_dry_run import MAX_AGE, key_for
from control_second_touch import (CRM_REPORT, SCHEDULE_REPORT, OPERATOR_APPROVALS,
                                  Blocked, contact_binding, contact_candidates, draft_history,
                                  repeat_enabled, second_touch_contact_evidence)

MOSCOW = ZoneInfo('Europe/Moscow')
LABELS = ('Отправлено', 'Запланировано', 'Готово к отправке', 'Требуется действие оператора',
          'Ожидают подготовки документов', 'Ожидают срока', 'Остановлено')
STATES = ('Отправлено', 'Запланировано', 'Готово', 'Требуется проверка',
          'Ждём документы', 'Ожидает срока', 'Остановлено')


class Refresh:
    """Wake only the existing periodic loop. Coalesce clicks before it wakes."""
    def __init__(self):
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.started = self.next = None
        self.failed = False

    def begin(self, interval):
        with self.lock:
            self.wake.clear()
            self.started = datetime.now(UTC)
            self.deadline = time.monotonic() + interval
            self.next = self.started + timedelta(seconds=interval)

    def finish(self, failed, interval):
        with self.lock:
            self.failed = failed
            self.started = None
            while self.deadline <= time.monotonic():
                self.deadline += interval
                self.next += timedelta(seconds=interval)

    def waiting(self):
        delay = self.deadline - time.monotonic()
        return delay > 0 and not self.wake.wait(min(1, delay))


def worker(server):
    state = getattr(server, 'crm_repeat_state', None)
    if not getattr(server, 'maintenance', False) and (not state or state == server.state_dir):
        return getattr(server, 'repeat_refresh', None)


def request_refresh(server):
    refresh = worker(server)
    if refresh:
        with refresh.lock:
            if not refresh.started and not refresh.wake.is_set():
                refresh.wake.set()
                return True
    return False


def moscow(value):
    try:
        dt = value if isinstance(value, datetime) else sent_time(value)
        return dt.astimezone(MOSCOW).strftime('%d.%m.%Y %H:%M:%S')
    except (ValueError, TypeError):
        return '—'


@lru_cache(maxsize=2)
def metadata(path, version):
    report = read(path)
    return timestamp(report.get('checked_at')), bool(report.get('refresh_failed') or
        (version and ('rows' not in report or not timestamp(report.get('checked_at')))))


def revision(path):
    try:
        stat = path.stat()
        return f'{stat.st_ino}-{stat.st_mtime_ns}-{stat.st_size}'
    except OSError:
        return ''


def snapshot_status(server):
    state = getattr(server, 'crm_repeat_state', None) or server.state_dir
    path = state / CRM_REPORT
    version = revision(path)
    checked, failed = metadata(path, version)
    now = datetime.now(UTC)
    refresh = worker(server)
    started = upcoming = None
    if refresh:
        with refresh.lock:
            started, upcoming = refresh.started, refresh.next
            failed |= refresh.failed
            if started and upcoming < now:
                from control_second_touch import SCHEDULE_INTERVAL
                while upcoming < now:
                    upcoming += timedelta(seconds=SCHEDULE_INTERVAL)
    fresh = bool(checked and timedelta(0) <= now - checked <= MAX_AGE and not failed)
    title = ('Выполняется сверка' if started else 'Ошибка сверки' if failed else
             'Сверка завершена' if fresh else 'Данные устарели')
    return dict(title=title, checked=moscow(checked), started=moscow(started), fresh=fresh,
                elapsed=int((now-started).total_seconds()) if started else None,
                upcoming=moscow(upcoming) if upcoming else 'Не назначен',
                available=bool(refresh and not started and not refresh.wake.is_set()),
                enabled=repeat_enabled(state), version=version, now=now.timestamp(),
                queue=revision(server.mailing.path), approvals=revision(state / OPERATOR_APPROVALS),
                transfers=revision(state / 'second-touch-transfer.json'))


def classify(row, touch, status, scope, missing, now, reason):
    code = row.get('schedule_blocker') or row.get('reason')
    result = row.get('status')
    if touch == 1:
        if result == 'SENT':
            return 0, '—'
        if result == 'SCHEDULED':
            return 1, 'Проверить отправку' if code else moscow(row.get('slot'))
        if result in ('EXCLUDED', 'STOP'):
            return 6, 'Не отправлять'
        if result == 'QUEUED' and not code:
            return 5, 'Дождаться проверки перед назначением'
        if (result == 'READY' and status['fresh'] and row.get('recipient_verified') and row.get('document_id')
                and row.get('mailing_enabled', True) and (checked := timestamp(row.get('checked_at'))) and timedelta(0) <= now-checked <= MAX_AGE):
            return 2, 'Дождаться назначения'
        if str(code).startswith(('Ранее назначенный', 'Ранее подтверждённое', 'Неизвестный исход')):
            return 3, 'Сверить прежнее назначение в карточке письма'
        if 'PDF' in str(code) or 'материалы' in str(code) or not row.get('document_id'):
            return 4, 'Проверить вложение КП'
        return 3, ('Проверить адрес получателя' if not row.get('recipient_verified')
                   else 'Сверить письмо с карточкой организации')
    if row.get('last_sent', 0) >= touch:
        return 0, '—'
    if row.get('business_state') == 'STOP' or result == 'STOP' or row.get('disposition'):
        if row.get('reason') == 'call_interested':
            return 6, 'Продолжить переговоры с клиентом'
        if row.get('reason') in ('human_reply', 'replied'):
            return 6, 'Клиент ответил • передать сотруднику'
        if row.get('reason') in ('dsn_permanent', 'undeliverable'):
            return 6, 'Постоянная недоставка • уточнить адрес'
        return 6, reason(row.get('reason')) + ' • не отправлять'
    if row.get('crm_send_at') and row.get('crm_status') == 'Draft':
        return 1, moscow(row['crm_send_at'])
    if code == 'inbound_classification_unconfirmed':
        return 3, 'Проверить отправителя входящего письма'
    if code == 'local_action_requires_review':
        return 3, 'Проверить историю контактов с организацией'
    if row['email_id'] in missing or code in ('stress_test_not_generated', 'stress_test_pdf_unavailable'):
        return 4, 'Подготовить недостающие вложения'
    if not row.get('schedule_blocker') and (result == 'WAIT' or code == 'before_five_calendar_days'):
        return 5, 'Дождаться срока касания'
    if not status['fresh']:
        return 3, 'Обновить данные'
    if not scope:
        return 3, 'Сверить исходные письма с КП'
    if result == 'READY' and not row.get('schedule_blocker') and row.get('business_state') == f'sent_{touch-1}':
        expiry = timestamp(row.get('evidence_valid_until'))
        if not expiry or expiry <= now:
            return 3, 'Обновить данные'
        if (row.get('stage') == ('legal_red_team' if touch == 2 else 'final_offer')
                and row.get('crm_status') == 'Sent' and row.get('technical_ready', touch == 3) is True):
            return 2, 'Дождаться снятия паузы' if not status['enabled'] else 'Проверить назначение'
    if code in ('lawful_contact_unconfirmed', 'stage_permission_unconfirmed', 'individual_stage_review_unconfirmed'):
        return 3, 'Подтвердить основание' if touch == 2 else 'Проверить разрешение на третье касание'
    if code == 'operator_stop_facts_stale':
        return 3, 'Обновить проверку стоп-факторов'
    if code == 'historical_email_local_hold':
        return 3, 'Сверить прежнюю отправку этой организации'
    if code == 'repeat_email_exists':
        return 3, 'Проверить существующее письмо'
    if row.get('schedule_blocker'):
        return 3, 'Проверить срок и ограничения назначения'
    message = reason(code)
    if message == 'Требуется проверка' or len(message) > 85 or re.search('[a-zA-Z]{3,}', message):
        return 3, 'Сверить адрес и историю писем'
    return 3, message


def current_basis(row, package, saved, now):
    """A cached READY may outlive the operator record it was based on."""
    from src.lexradar.contact_admission import Queue, individual_review

    try:
        if any(package[k] != row[k] for k in ('email_id', 'account_id', 'recipient', 'stage')):
            return False
        record = saved[row['email_id']]
        if package['stage'] == Queue.LEGAL_RED_TEAM:
            second_touch_contact_evidence(package, record, now)
            return True
        review = record[Queue.FINAL_OFFER]
        return (package['stage'] == Queue.FINAL_OFFER
                and individual_review(review, Queue.FINAL_OFFER, row['account_id'], row['email_id'],
                                      row['recipient'], package['content_sha256'])
                and review['attachments_sha256'] == package['attachments_sha256'])
    except (Blocked, AttributeError, KeyError, TypeError, ValueError):
        return False


def organizations(handler, touch, status):
    server = handler.server
    state = getattr(server, 'crm_repeat_state', None) or server.state_dir
    report = read(state / CRM_REPORT)
    schedule = read(state / SCHEDULE_REPORT)
    missing = {a['email_id'] for a in schedule.get('actions', []) if a.get('action') == 'prepare_materials'
               and schedule.get('checked_at') == report.get('checked_at')}
    rows = report.get('rows', [])
    if revision(state / CRM_REPORT) != status['version']:
        status['fresh'] = False
    originals = {r['email_id']: r for r in rows}
    packages = {p['email_id']: p for p in report.get('technical_admission', [])}
    writable = (state == server.state_dir and not getattr(server, 'maintenance', False)
                and not getattr(server, 'local_crm_repeat', False) and report.get('root') == str(state))
    candidates = {}
    if touch == 2 and writable and 'technical_admission' in report and 'rows' in report:
        try:
            candidates = {eid: contact_binding(p) for eid, _, p in contact_candidates(report)}
        except (KeyError, TypeError, ValueError):
            writable = False
    saved = {}
    if touch > 1:
        from control_second_touch import load_reconciliation_bundle
        try:
            saved = load_reconciliation_bundle(state / OPERATOR_APPROVALS, optional=True)
        except (OSError, ValueError):
            candidates = {}
            writable = False
    can_draft = touch == 2 and writable and getattr(server, 'second_touch_draft_confirmed', False)
    try:
        history = draft_history(state / 'second-touch-transfer.json') if can_draft else {}
    except (Blocked, OSError, ValueError):
        history = None
    if touch == 1:
        rows = [dict(r, email_id=eid) for eid, r in read(server.mailing.path).items()]
    now = datetime.now(UTC)
    grouped = {}
    for row in rows:
        if touch > 1 and row.get('last_sent', 0) < touch - 1:
            continue
        key = row.get('account_id') or row['email_id']
        grouped.setdefault(key, []).append(row)
    counts, items = Counter(), []
    for group in grouped.values():
        row = max(group, key=lambda r: (r.get('status') == 'SENT', r.get('last_sent', 0)))
        eid = row['email_id']
        info = originals.get(eid, row)
        variables = packages.get(eid, {}).get('materials', {}).get('variables', {})
        email = row.get('email') or row.get('recipient') or '—'
        site = info.get('website') or variables.get('site_url') or email.partition('@')[2] or '—'
        try:
            host = urlsplit(site if '://' in site else '//' + site).hostname or site
        except ValueError:
            host = email.partition('@')[2] or '—'
        name = info.get('organization') or row.get('name') or variables.get('organization_name') or host
        index, action = classify(row, touch, status, report.get('primary_scope_verified') is True,
                                 missing, now, handler.second_touch_reason)
        if len(group) > 1 and index not in (0, 6):
            index, action = 3, 'Сверить несколько писем организации'
        if touch > 1 and index == 2 and not current_basis(row, packages.get(eid), saved, now):
            index, action = 3, 'Проверить основание и обновить данные'
        token = ''
        if can_draft and index == 2:
            entry = history.get(key_for(row['account_id'], eid, 'legal_red_team')) if history is not None else None
            if history is None or entry:
                index, action = 3, 'Сверить предыдущую передачу черновика'
            elif re.fullmatch('[a-f0-9]{64}', row.get('token') or ''):
                token = row['token']
                action = 'Подготовить черновик без отправки'
        counts[index] += 1
        previous = '—' if touch == 1 else moscow(row.get('original_sent_at' if touch == 2 else 'second_sent_at'))
        materials = ('КП подготовлено' if row.get('document_id') and index != 4 else 'Проверить КП') if touch == 1 else (
            'Отправлены' if index == 0 else 'Подготовлены' if row.get('technical_ready') or row.get('materials_ready')
            else 'Не подтверждены')
        binding = candidates.get(eid) if index not in (0, 1, 6) and len(group) == 1 else None
        value = eid + ':' + binding if binding else eid
        record = saved.get(eid, {})
        basis = record.get('contact_evidence', {})
        mode = ('review' if binding and basis.get('binding') == binding else
                'save' if binding and 'contact_evidence' not in record and 'legal_red_team' not in record else '')
        if mode == 'review':
            try:
                second_touch_contact_evidence(packages[eid], record, now)
            except (Blocked, KeyError, TypeError, ValueError):
                mode = ''
                action = 'Сверить срок и привязку основания в карточке'
        if binding and not mode and action == 'Подтвердить основание':
            action = 'Проверить сохранённое основание в карточке'
        if not binding and action == 'Подтвердить основание':
            action = 'Проверить привязку комплекта к первому письму'
        disabled = 'disabled' if touch == 2 and writable and not binding and not token else ''
        expiry = timestamp(row.get('evidence_valid_until')) if touch > 1 else timestamp(row.get('checked_at'))
        if touch == 1 and expiry:
            expiry += MAX_AGE
        until = expiry.timestamp() if index == 2 and expiry else ''
        details = ''.join('<p>' + escape(' · '.join(str(r.get(k) or '—') for k in
            ('account_id', 'email_id', 'status', 'reason', 'technical_reason', 'schedule_blocker', 'pdf_sha256', 'token'))) + '</p>'
            for r in group)
        if touch > 1:
            package = packages.get(eid, {})
            details += '<p>' + escape(' · '.join(str(package.get(k) or '—') for k in
                ('content_sha256', 'attachments_sha256'))) + '</p>'
            details += f'<a href="/mailing/repeats/candidate/{escape(eid)}">Открыть карточку</a>'
        cells = ''.join(f'<td>{escape(v)}</td>' for v in (host, email, previous, materials))
        items.append(f'''<tr data-until="{until}"><td><input type="checkbox" name="selected"
            {disabled} aria-label="{escape(name)}" value="{escape(value)}" data-mode="{mode}" data-token="{escape(token)}"></td>
            <td><strong>{escape(name)}</strong><details><summary>Подробности</summary>{details}</details></td>
            {cells}<td class="state s{index}">{STATES[index]}</td><td>{escape(action)}</td></tr>''')
    metrics = ''.join(f'<div><b>{counts[i]}</b>{title}</div>' for i, title in enumerate(LABELS))
    return metrics, ''.join(items), writable


def panel(handler, touch):
    status = snapshot_status(handler.server)
    metrics, rows, writable = organizations(handler, touch, status)
    tabs = ''.join(f'<a href="/mailing?touch={i}" aria-current="{active}">{label} касание</a>'
                   for i, label in enumerate(('Первое', 'Второе', 'Третье'), 1)
                   for active in ['page' if i == touch else 'false'])
    if touch == 2 and writable:
        actions = f'''<button name="action" value="check" formnovalidate disabled>Проверить готовность</button>
            <button type="button" id="basis" disabled>Подтвердить основание</button>
            <button type="button" id="draft" disabled>Подготовить черновики</button>
            <small id="why"></small><fieldset hidden id="confirmation">{handler.basis_fields(moscow=True)}</fieldset>'''
    else:
        actions = '<small>' + {1: 'Первое касание идёт по графику. Черновики готовятся при передаче КП.',
                               2: 'Открыт режим просмотра. Изменения недоступны.',
                               3: 'Групповое подтверждение и ручная подготовка черновиков доступны только для второго касания.'}[touch] + '</small>'
    if not rows:
        unavailable = not (status['queue'] if touch == 1 else status['version'])
        if unavailable:
            metrics = metrics.replace('<b>0</b>', '<b>—</b>')
        message = 'Нет сохранённых данных' if unavailable else 'Нет организаций для этого касания'
        rows = f'<tr><td colspan="8">{message}</td></tr>'
    status['contract'] = bool(getattr(handler.server, 'second_touch_draft_confirmed', False))
    return STYLE + f'''
    <section id="touch" data-touch="{touch}" data-status="{escape(json.dumps(status, ensure_ascii=False))}">
    <nav aria-label="Касания">{tabs}</nav>
    <article><div class="line"><strong role="status" id="phase">{status['title']}</strong>
    <span id="pause">{"Повторы разрешены" if status['enabled'] else "Повторы на паузе"}</span><button type="button" id="refresh" disabled>Обновить данные</button></div>
    <div id="times">МСК · Последняя успешная сверка {status['checked']} · Следующий проход {status['upcoming']}</div></article>
    <div id="totals">{metrics}</div>
    <form id="selection" method="post" action="/second-touch/group">
    <input type="hidden" name="csrf" value="{escape(handler.server.csrf_token)}">
    <div class="line"><input type="search" aria-label="Поиск организаций" placeholder="Организация, сайт или почта">
    <label><input type="checkbox" id="every">Все видимые</label><output></output></div>
    {actions}<div id="feedback" aria-live="polite"></div>
    <div class="table-scroll"><table><thead><tr><th></th><th>Организация</th><th>Сайт</th>
    <th>Эл. почта</th><th>Предыдущее касание</th><th>Материалы</th><th>Статус</th><th>Что сделать</th>
    </tr></thead><tbody>{rows}</tbody></table></div></form>
    <details><summary>Подробности</summary><a href="/mailing/repeats">Сверка и журнал повторов</a>
    · <a href="/second-touch">Комплекты и проверка материалов</a></details></section>
    <script nonce="{handler.followup_nonce}">{SCRIPT}</script>'''


STYLE = '''<style>
#mailing-schedule-open{float:right;background:white;color:#1d4ed8}
#touch [hidden]{display:none!important}
#touch{font-size:14px;clear:both}
#touch nav,.line{display:flex;align-items:center;gap:14px;flex-wrap:wrap}
#touch nav{border-bottom:1px solid #dbe3ee;margin-bottom:16px}
#touch nav a{padding:10px 6px;text-decoration:none;font-weight:600;color:#475569}
#touch nav [aria-current=page]{color:#1d4ed8;border-bottom:3px solid}
#touch article{padding:14px 20px}
#phase{font-size:18px}
#phase.running:before{content:"";display:inline-block;width:12px;height:12px;border:3px solid #bfdbfe;
border-top-color:#2563eb;border-radius:50%;margin-right:9px;animation:spin 1s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
#pause{background:#f1f5f9;padding:4px 10px;border-radius:6px}
#refresh{margin-left:auto}
#times,#touch small,#touch summary{color:#475569;font-size:13px}
#times{margin-top:8px}
#totals{display:grid;grid-template-columns:repeat(auto-fit,minmax(115px,1fr));gap:8px;margin:18px 0}
#totals div{background:white;border:1px solid #e2e8f0;border-radius:10px;padding:12px;line-height:1.35;color:#475569;font-size:13px}
#totals b{display:block;color:#172554;font-size:25px;margin-bottom:5px}
#totals div:nth-child(3) b,.s2{color:#047857}
#totals div:nth-child(4) b,.s3{color:#92400e}
#touch form{gap:10px;align-items:center}
#touch .line,#touch small,#touch fieldset,#touch .table-scroll,#feedback{width:100%}
#touch .table-scroll{margin:0;max-height:58vh}
#touch table{min-width:910px}
#touch th,#touch td{padding:11px 8px}
#touch th{position:sticky;top:0;background:#eef2f7}
#touch th:first-child{width:42px}
#touch td:nth-child(2),#touch td:nth-child(4){max-width:210px}
#touch summary{cursor:pointer;color:#1d4ed8}
#touch fieldset:not([hidden]){display:grid;gap:10px}
#touch .state{font-weight:600}
#feedback:empty{display:none}
</style>'''


SCRIPT = '''(() => {
 const root=document.querySelector('#touch'), find=q=>root.querySelector(q),
       f=find('form'), all=find('#every'), search=find('[type=search]'),
       refresh=find('#refresh'), basis=find('#basis'), draft=find('#draft'),
       feedback=find('#feedback'), fields=find('fieldset'), initial=JSON.parse(root.dataset.status);
 let status=initial, busy=false, loading=false, updated=Date.now();
 const boxes=()=>[...f.querySelectorAll('[name=selected]:enabled')], chosen=()=>boxes().filter(b=>b.checked);
 function select(reset=false){
   const visible=boxes().filter(b=>!b.closest('tr').hidden), selected=chosen(), n=selected.length;
   all.disabled=!visible.length; all.checked=n>0&&n===visible.length; all.indeterminate=n>0&&n<visible.length;
   find('output').textContent='Выбрано '+n+' из '+visible.length;
   if(!basis) return;
   if(reset){fields.hidden=true; f.elements.confirm.checked=f.elements.stops.checked=false;}
   const blocked=busy||status.elapsed!==null||!n||status.title==='Статус недоступен', mode=selected[0]?.dataset.mode;
   const eligible=selected.every(b=>b.value.includes(':'));
   find('[value=check]').disabled=blocked||!eligible;
   basis.disabled=blocked||!mode||!selected.every(b=>b.dataset.mode===mode);
   basis.textContent=mode==='review'?'Проверить стоп-факторы':'Подтвердить основание';
   find('[value=review]').disabled=fields.hidden||basis.disabled||mode!=='review'||!f.elements.stops.checked||!f.elements.operator.value.trim();
   const until=f.elements.until?.value;
   const outdated=until&&Date.parse(until+'+03:00')<=status.now*1000+Date.now()-updated;
   find('[value=save]').disabled=fields.hidden||basis.disabled||mode!=='save'||outdated||!f.checkValidity();
   draft.disabled=blocked||!status.fresh||!selected.every(b=>b.dataset.token);
   find('#why').textContent=busy?'Операция выполняется…':status.elapsed!==null?'Дождитесь завершения сверки.':
     !n?(visible.length?'Выберите организации для проверки.':'Нет доступных комплектов. Проверьте срок и материалы в таблице.'):[
       !eligible?'Для групповой проверки нужен комплект с подтверждённым первым письмом и наступившим сроком.':'',
       basis.disabled?'Для основания выберите доступные организации с одинаковым состоянием записи.':'',
       !initial.contract?'Подготовка черновиков заблокирована до приёмки.':draft.disabled?'Для каждого черновика нужен действующий допуск и проверенный комплект.':n>1?'Подтвердите каждый черновик отдельно.':'',
       !fields.hidden?(mode==='save'&&outdated?'Укажите будущую дату окончания.':'Заполните поля и подтвердите проверку вручную.'):''].filter(Boolean).join(' ');
 }
 function filter(){
   for(const b of f.querySelectorAll('[name=selected]')){
     const r=b.closest('tr');
     r.hidden=![r.cells[1].querySelector('strong'),r.cells[2],r.cells[3]].some(c=>c.textContent.toLowerCase().includes(search.value.trim().toLowerCase()));
     if(r.hidden)b.checked=false;
   }
   select(true);
 }
 search.oninput=filter;
 all.onchange=()=>{for(const b of boxes())b.checked=all.checked&&!b.closest('tr').hidden;select(true);};
 f.oninput=e=>{if(e.target.closest('fieldset'))select();};
 f.onchange=e=>{if(e.target.name==='selected')select(true);};
 if(basis)basis.onclick=()=>{
   fields.hidden=!fields.hidden;
   const review=chosen()[0].dataset.mode==='review';
   for(const el of fields.querySelectorAll('input'))if(!['operator','stops'].includes(el.name)){
     el.disabled=review; el.closest('label').hidden=review;
   }
   select();
 };
 function render(){
   const s=status, running=s.elapsed!==null;
   find('#phase').textContent=s.title; find('#phase').classList.toggle('running',running);
   find('#pause').textContent=s.enabled?'Повторы разрешены':'Повторы на паузе';
   refresh.disabled=busy||!s.available;
   const seconds=running?s.elapsed+Math.floor((Date.now()-updated)/1000):0;
   find('#times').textContent='МСК  ·  Последняя успешная сверка '+s.checked+
     (running?'  ·  Начало '+s.started+'  ·  Прошло '+Math.floor(seconds/60)+' мин '+seconds%60+' с':'')+
     '  ·  Следующий проход '+s.upcoming+(!running&&!s.available?'  ·  Ручное обновление недоступно':'');
 }
 async function poll(){
   if(loading||busy)return;
   loading=true;
   try{
     const res=await fetch('/mailing/status.json',{cache:'no-store',signal:AbortSignal.timeout(10000)});
     if(!res.ok)throw Error();
     const next=await res.json();
     if(busy)return;
     const expired=[...f.querySelectorAll('tr[data-until]:not([data-until=""])')].some(r=>+r.dataset.until<=next.now);
     if(status.title==='Статус недоступен'||expired||['version','fresh','enabled','approvals','transfers',...(root.dataset.touch==='1'?['queue']:[])].some(k=>next[k]!==status[k])){
       const page=await fetch(location.href,{cache:'no-store',signal:AbortSignal.timeout(15000)});
       const doc=new DOMParser().parseFromString(await page.text(),'text/html');
       if(!page.ok||!doc.querySelector('#touch'))throw Error();
       if(busy)return;
       if(Boolean(doc.querySelector('#touch #basis'))!==Boolean(basis)){location.reload();return;}
       const keep=new Set(chosen().map(b=>b.value));
       for(const q of ['#totals','tbody'])find(q).replaceWith(doc.querySelector('#touch '+q));
       for(const b of boxes())b.checked=keep.has(b.value);
       filter();
     }
     status=next; updated=Date.now(); render(); select();
   }catch{
     status={...status,title:'Статус недоступен',fresh:false,elapsed:null,available:false};
     for(const cell of f.querySelectorAll('.s2')){cell.textContent='Требуется проверка';cell.nextElementSibling.textContent='Проверить связь';}
     find('#totals div:nth-child(3) b').textContent='—';render();select();
   }finally{loading=false;}
 }
 async function post(url,data){
   busy=true;render();select();f.inert=true;feedback.textContent='Выполняется запрос…';
   try{
     const response=await fetch(url,{method:'POST',body:data,redirect:'manual'});
     if(url==='/mailing/refresh'){
       feedback.textContent=!response.ok?'Не удалось запросить сверку.':(await response.json()).accepted?'':'Обновление уже запрошено или временно недоступно.';
     }else if(url==='/second-touch/draft'&&response.type==='opaqueredirect'){
       feedback.textContent='Черновик подготовлен. Обновите данные для сверки.';
       const done=chosen()[0];done.dataset.token='';done.checked=false;
     }else{
       const doc=new DOMParser().parseFromString(await response.text(),'text/html');
       feedback.replaceChildren(...doc.querySelectorAll('main li,main p[role=alert],main > p:first-child'));
       if(!feedback.textContent)feedback.textContent='Проверьте результат операции в подробностях.';
     }
   }catch{feedback.textContent='Результат неизвестен. Сверьте письмо и запись перед повтором.';}
   finally{f.inert=false;busy=false;select(true);render();poll();}
 }
 refresh.onclick=()=>post('/mailing/refresh',new URLSearchParams({csrf:f.elements.csrf.value}));
 f.onsubmit=e=>{
   e.preventDefault();
   if(!basis||!e.submitter||e.submitter.disabled||busy)return;
   const action=e.submitter.value;
   if(action==='save'&&!confirm('Записать основания для выбранных организаций: '+chosen().length+'?'))return;
   const data=new URLSearchParams(new FormData(f));data.set('action',action);
   if(action==='save'&&data.get('until'))data.set('until',data.get('until')+'+03:00');
   if(action==='check')for(const key of [...data.keys()])if(!['selected','csrf','action'].includes(key))data.delete(key);
   post(f.getAttribute('action'),data);
 };
 if(draft)draft.onclick=()=>{
   const b=chosen()[0];
   if(Number(b.closest('tr').dataset.until)<=status.now+(Date.now()-updated)/1000){poll();return;}
   if(confirm('Подготовить черновик без отправки для '+b.getAttribute('aria-label')+' ('+b.closest('tr').cells[3].textContent+')?'))
     post('/second-touch/draft',new URLSearchParams({csrf:f.elements.csrf.value,email_id:b.value.split(':')[0],preview:b.dataset.token,scope:'crm'}));
 };
 render();select();setInterval(()=>{if(status.elapsed!==null)render();},1000);setInterval(poll,5000);
})();'''
