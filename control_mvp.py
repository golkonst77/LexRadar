"""Four-step Control Center using the existing queue, engines and saved data."""
import argparse
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
from copy import copy, deepcopy
from contextlib import closing
from functools import lru_cache
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from collections import Counter, defaultdict
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from control_center import ControlHandler
from control_catalog import Catalog, domain
from control_jobs import Jobs, TASKS, now as job_time
from control_leads import DEFAULT_PARSER_DIR, analysis_rows, merge_leads
from control_analysis import target, industry_round_robin
from control_pages import esc, link, crm_status, crm_entity_links
from control_enrichment import observation
from control_results import read_file
from control_mailing import Mailing, validate_settings
from control_followup import Followup, ID, call_available, sent_time
from control_industry_reviews import INDUSTRIES, MAX_PDF, STATE_DIR, Reviews, review_due, today


NAV = '''<a href="/">Обзор</a><a href="/collect">Сбор организаций</a>
<a href="/analysis">Проверка сайтов</a><a href="/proposals">Готовые предложения</a>
<a href="/crm">Передача в CRM</a><a href="/mailing">Рассылка</a>
<a href="/followup">Контроль КП</a><a href="/industry-reviews">Отраслевые обзоры</a><a href="/service">Служебное</a>'''


def hold_category(row):
    reason = row['saved']['reason']
    if reason == 'no_confirmed_triggers_1_2_3_5' or reason.startswith('no_confirmed_approved_block_basis:'):
        return 'evidence'
    if reason == 'finding_reliability_requires_review':
        return 'review'
    if reason == 'review_run_mismatch':
        return 'identity'
    if row['saved']['status'] == 'SKIPPED' and reason:
        return 'technical'
    return 'unknown'


def analysis_summary(records, history, completed=()):
    """Read-only partition; the queue remains the authority for submission."""
    counts = Counter()
    hosts = set()
    for record in records:
        for member in record.get('members', [record]):
            counts['collected'] += 1
            try:
                domains = {target(url)[1] for url in member['websites']}
                if len(domains) != 1:
                    raise ValueError()
            except ValueError:
                counts['invalid'] += 1
                continue
            host = next(iter(domains))
            if host in hosts:
                counts['duplicates'] += 1
            hosts.add(host)
    active = {key[1] for key, row in history.items()
              if row['status'] in {'pending', 'queued', 'running'}}
    excluded = set(completed) | {key[1] for key in history}
    counts['unique'] = len(hosts)
    counts['active'] = len(hosts & active)
    counts['checked'] = len((hosts & excluded) - active)
    counts['available'] = len(hosts - excluded)
    available = set()
    seen = set(excluded)
    for record in sorted(records, key=lambda r: (r['name'].casefold(), r['id'])):
        try:
            domains = {target(url)[1] for url in record['websites']}
        except ValueError:
            continue
        if len(domains) == 1 and not domains & seen:
            available.add(record['id'])
            seen.update(domains)
    return counts, available


def analysis_summary_html(counts):
    content = '<article><h2>Почему организаций больше, чем заданий</h2><dl>'
    for key, label in (('collected', 'Собрано строк организаций в выбранном списке'),
                       ('invalid', 'Сайт отсутствует, недопустим или указаны разные домены'),
                       ('duplicates', 'Повторяющиеся домены: лишние строки'),
                       ('unique', 'Уникальных допустимых доменов'),
                       ('active', 'В очереди / работе'),
                       ('checked', 'Уже проверялись ранее или есть сохранённый аудит'),
                       ('available', 'Новых сайтов доступно к запуску')):
        content += '<dt>' + label + '</dt><dd><strong>' + str(counts[key]) + '</strong></dd>'
    content += '</dl><p>' + str(counts['collected']) + ' = ' + str(counts['invalid']) + ' без однозначного сайта + ' + str(counts['duplicates']) + ' повторов + ' + str(counts['unique']) + ' уникальных доменов.</p>'
    content += '<p>' + str(counts['unique']) + ' = ' + str(counts['active']) + ' активных + ' + str(counts['checked']) + ' ранее проверявшихся + ' + str(counts['available']) + ' новых.</p>'
    return content + '<p>Приоритет: сначала недопустимые адреса, затем повторы; для уникального домена — активное задание, затем любая прежняя попытка (включая ошибку или отмену) / аудит, затем новый сайт. Каждая строка и каждый домен учтены один раз. «Проверить все новые» берёт до 200; выбранная часть может быть меньше. Перед подтверждением состав проверяется повторно.</p></article>'


class MVPJobs(Jobs):
    def preview_analysis(self, records, identifiers=None, count=None, completed=(), retry_errors=False):
        if retry_errors:
            return super().preview_analysis(records, identifiers, count=count, completed=completed, retry_errors=True)
        if count is not None and (type(count) is not int or not 1 <= count <= 200):
            raise ValueError('Количество сайтов должно быть от 1 до 200')
        if identifiers is not None and (not identifiers or len(identifiers) > 200
                                       or not set(identifiers) <= {r['id'] for r in records}):
            raise ValueError('Выберите от 1 до 200 организаций из текущего списка')
        if identifiers is not None:
            return super().preview_analysis(records, identifiers, completed=completed)
        with self.lock:
            excluded = set(completed) | {key[1] for key in self.analysis_history()}
            candidates, seen = [], set()
            for record in sorted(records, key=lambda r: (r['name'].casefold(), r['id'])):
                if identifiers is not None and record['id'] not in identifiers:
                    continue
                try:
                    hosts = {target(url)[1] for url in record['websites']}
                except ValueError:
                    continue
                if len(hosts) != 1 or hosts & (excluded | seen):
                    continue
                candidates.append(record)
                seen.update(hosts)
            candidates = list(industry_round_robin(candidates))
            if count is not None:
                candidates = candidates[:count]
            if not candidates:
                raise ValueError('Нет новых сайтов для анализа: сайты уже проверены, находятся в очереди или недоступны. Для ошибок используйте отдельный повтор.')
            token, preview = super().preview_analysis(candidates, completed=completed)
            preview['new_only'] = True
            return token, preview

    def submit_analysis(self, token):
        with self.lock:
            preview = self.previews.get(token, {})
            if preview.get('new_only'):
                done = {key[1] for key in self.analysis_history()}
                if any(site['domain'] in done for site in preview['params']['sites']):
                    raise ValueError('Сайт уже проверен; обновите предпросмотр')
            return super().submit_analysis(token)


class MVPHandler(ControlHandler):
    def index(self):
        data = super().index()
        from control_leads import load_leads
        imported, warnings = load_leads(self.server.state_dir / 'csv-imports')
        if imported or warnings:
            data = {**data, 'leads': merge_leads(data['leads'] + imported),
                    'warnings': data['warnings'] + warnings}
            data['domain_counts'] = Counter(domain(url) for r in data['leads'] for url in r['websites'])
        if urlsplit(self.path).path in {'/analysis', '/analysis/preview'}:
            run = parse_qs(urlsplit(self.path).query).get('run', [''])[0]
            if run:
                members = [m for r in data['leads'] for m in r.get('members', [r])
                           if m.get('run_id') == run]
                data = {**data, 'leads': merge_leads(members)}
        return data

    def analysis_form(self, fields, label='Анализ', identifier=''):
        form = super().analysis_form(fields, label, identifier)
        run = parse_qs(urlsplit(self.path).query).get('run', [''])[0]
        if run:
            form = form.replace('action="/analysis/preview"',
                                'action="/analysis/preview?' + esc(urlencode({'run': run})) + '"')
        if identifier == 'analysis-selection':
            form += ('<form method="post" action="/holds/retry">'
                     '<input type="hidden" name="csrf" value="' + esc(self.server.csrf_token) + '">'
                     '<input type="hidden" name="batch" value="30">'
                     '<button>Повторно проверить HOLD (30)</button></form>')
        return form

    def respond(self, status, body, content_type):
        if content_type.startswith('text/html'):
            page = body.decode('utf-8')
            start = page.find('<nav aria-label="Разделы центра управления">')
            end = page.find('</nav>', start)
            if start >= 0 and end >= 0:
                nav = (link('/second-touch', 'Второе касание')
                       if getattr(self.server, 'local_crm_repeat', False) else NAV)
                page = page[:start] + '<nav aria-label="Разделы центра управления">' + nav + page[end:]
            start = page.find('<footer>')
            end = page.find('</footer>', start)
            if start >= 0 and end >= 0:
                page = page[:start] + '<footer><p>Локальная панель · Статус рассылки — в разделе «Рассылка»</p>' + page[end:]
            if '<nav aria-label="Разделы центра управления">' in page and getattr(self.server, 'jobs', None):
                self.operation_nonce = secrets.token_urlsafe(24)
                before, end, after = page.rpartition('</body>')
                if end:
                    page = before + self.operation_dialog() + end + after
            body = page.encode('utf-8')
        super().respond(status, body, content_type)

    def workflow(self):
        jobs = getattr(self.server, 'jobs', None)
        if jobs:
            with jobs.lock:
                return self._cached_workflow()
        return self._cached_workflow()

    def _cached_workflow(self):
        self.workflow_snapshot = None
        path = urlsplit(getattr(self, 'path', ''))
        fresh = (getattr(self, 'command', '') == 'POST' or path.path in {'/crm/preview'}
                 or path.path.startswith('/proposal-files/'))
        filtered = path.path == '/analysis' and bool(parse_qs(path.query).get('run'))
        lock = getattr(self.server, 'workflow_lock', None)
        if fresh or filtered or lock is None:
            if fresh and getattr(self.server, 'catalog', None):
                self.server.catalog.snapshot(force=True)
            return self._workflow()
        with lock:
            cached = self.server.workflow_cache
            if cached is None:
                self.server.workflow_attempted_at = time.monotonic()
                result = self._workflow()
                self.server.workflow_cache = (time.monotonic(), result,
                                               self.workflow_observations)
                self.server.workflow_refresh_error = None
                cached = self.server.workflow_cache
            elif time.monotonic() - cached[0] >= 5 and not getattr(self.server, 'workflow_refreshing', False):
                self.server.workflow_refreshing = True
                generation = getattr(self.server, 'workflow_generation', 0)
                # The background build must not overwrite observations used by this response.
                threading.Thread(target=copy(self)._refresh_workflow,
                                 args=(generation,), daemon=True).start()
            created, result, observations = deepcopy(cached)
            self.workflow_snapshot = (created, getattr(self.server, 'workflow_attempted_at', created),
                                      getattr(self.server, 'workflow_refresh_error', None) is not None)
        self.workflow_observations = observations
        return result

    def _refresh_workflow(self, generation):
        with self.server.workflow_lock:
            self.server.workflow_attempted_at = time.monotonic()
        try:
            result = self._workflow()
            observations = self.workflow_observations
        except Exception as exc:
            with self.server.workflow_lock:
                if generation == getattr(self.server, 'workflow_generation', 0):
                    self.server.workflow_refresh_error = exc
                self.server.workflow_refreshing = False
            return
        with self.server.workflow_lock:
            if generation == getattr(self.server, 'workflow_generation', 0):
                self.server.workflow_cache = (time.monotonic(), result, observations)
                self.server.workflow_refresh_error = None
            self.server.workflow_refreshing = False

    def invalidate_workflow(self):
        lock = getattr(self.server, 'workflow_lock', None)
        if lock:
            with lock:
                self.server.workflow_generation = getattr(self.server, 'workflow_generation', 0) + 1
                self.server.workflow_cache = None

    def _workflow(self):
        data = self.index()
        jobs = getattr(self.server, 'jobs', None)
        history = jobs.analysis_history() if jobs else {}
        self.workflow_observations = {}
        counts = Counter()
        offers = []
        holds = []
        from control_offers import current_offers, verified
        current = current_offers(jobs) if jobs else {}
        seen = set()
        for lead in data['leads']:
            try:
                _, host = target(next(iter(lead['websites']), ''))
            except ValueError:
                continue
            if host in seen:
                continue
            seen.add(host)
            counts['usable'] += 1
            attempts = analysis_rows(lead, history)
            if attempts:
                counts['checked'] += any(r['status'] in {'succeeded', 'failed', 'cancelled'} for r in attempts)
                counts['active'] += attempts[0]['status'] in {'pending', 'queued', 'running'}
                job = attempts[0]
                host = target(lead['websites'][0])[1]
                saved = observation(jobs.state_dir, job, host,
                                    read_dossier=urlsplit(getattr(self, 'path', '')).path != '/crm/preview')
                self.workflow_observations[(job['id'], host)] = saved
                if job['status'] == 'succeeded':
                    counts[saved['qualification'] or 'HOLD'] += 1
                    if (saved['qualification'] or 'HOLD') == 'HOLD':
                        holds.append(dict(lead=lead, job=job, host=host, saved=saved))
                elif job['status'] in {'failed', 'cancelled'}:
                    counts['ERROR'] += 1
                latest_status = saved['qualification']
                active = current.get(host)
                if not active or not verified(jobs, active):
                    continue
                job = jobs.get(active['job_id'])
                saved = observation(jobs.state_dir, job, host, read_dossier=False)
                self.workflow_observations[(job['id'], host)] = saved
                base = job['id'] + '/analysis/sites/row-000002/'
                try:
                    pdf = read_file(jobs.state_dir, base + 'proposal.pdf', 8_000_000, prefix=5)
                    if not pdf.startswith(b'%PDF-'):
                        continue
                    review = json.loads(read_file(jobs.state_dir, base + 'review.json', 1_000_000))
                except (OSError, ValueError, TypeError):
                    continue
                from src.lexradar.proposal_rules import BLOCKS
                basis = [BLOCKS.get(f['rule_id'], {}).get('title', 'Подтверждённый признак №' + str(f['rule_id']))
                         for f in review.get('findings', [])]
                basis.insert(0, 'Основание КП: коммерческая возможность'
                             if saved['reason'] == 'commercial_opportunity'
                             else 'Основание КП: подтверждённое замечание')
                offers.append(dict(lead=lead, job=job, saved=saved, base=base, basis=basis,
                                   crm_readiness=review.get('control_center', {}).get('crm_readiness'),
                                   hashes=json.loads(active['hashes']), latest_status=latest_status))
        counts['READY'] = len(offers)
        counts['crm_ready'] = sum(bool(o['lead'].get('phone') or o['lead'].get('email')
                                      or o['saved']['contacts']) for o in offers)
        data['holds'] = holds
        data['offers'] = offers
        return data, history, counts

    def organizations(self, path):
        if urlsplit(self.path).path != '/analysis':
            return super().organizations(path)
        data, history, counts = self.workflow()
        params = parse_qs(urlsplit(self.path).query)
        run = params.get('run', [''])[0]
        errors_only = params.get('analysis_errors') == ['yes']
        errors = self.analysis_errors(data['leads'], history)
        completed = {domain(r['target']) for r in data['reports'] if r['kind'] == 'audit'}
        summary, available = analysis_summary(data['leads'], history, completed)
        checked = {r['id'] for r in data['leads'] if analysis_rows(r, history)
                   or any(domain(url) in completed for url in r['websites'])}
        content = '<h1>' + ('Ошибки анализа' if errors_only else '2. Проверить сайты') + '</h1>'
        if run:
            content += '<p>Организации запуска: ' + esc(run) + '</p>'
        content += '<p>Область: ' + ('выбранный запуск сбора; история проверок — по всей базе.' if run else 'вся доступная база и исторический импорт.') + '</p>'
        if data.get('warnings'):
            content += '<p role="status">Часть исходных файлов недоступна. Расчёт относится только к загруженным строкам; это не полный итог сбора.</p>'
        content += analysis_summary_html(summary)
        content += '<p>Строк после объединения по домену: ' + str(len(data['leads'])) + ' · READY: ' + str(counts['READY'])
        content += ' · REJECT: ' + str(counts['REJECT']) + ' · HOLD: ' + str(counts['HOLD']) + '</p>'
        content += '<p>' + link('/analysis', 'Вся база организаций') + ' · ' + link('/analysis?' + urlencode(dict(analysis_errors='yes', **({'run': run} if run else {}))), 'Ошибки анализа (' + str(len(errors)) + ')') + '</p>'
        if getattr(self.server, 'jobs', None):
            fields = ('<input type="hidden" name="run" value="' + esc(run) + '">' if run else '')
            fields += '<fieldset><legend>Повторная обработка по сохранённым досье</legend>'
            for code, label in (('HOLD', 'Требует внимания'), ('REJECT', 'Без предложения'),
                                ('ERROR', 'Ошибка анализа')):
                fields += (f'<label><input type="checkbox" name="category" value="{code}"> '
                           f'{label} ({code})</label> ')
            content += self.form('/analysis/repass', 'Запустить повторную обработку', fields + '</fieldset>')
        if not errors_only and available:
            content += self.analysis_form('<input type="hidden" name="count" value="200">', 'Проверить все новые (до 200 за раз)')
            content += '<details><summary>Проверить часть новых сайтов</summary>' + self.analysis_form('<label>Количество <input type="number" name="count" min="1" max="200" value="10" required></label>', 'Подготовить проверку') + '</details>'
        records = [r for r in data['leads'] if not errors_only or r['id'] in errors]
        if records:
            if errors_only or available or checked:
                content += self.analysis_form('<input type="hidden" name="retry_errors" value="' + ('yes' if errors_only else 'no') + '">', 'Заново собрать и проверить выбранные' if errors_only else 'Проверить выбранные', 'analysis-selection')
            content += '<div class="table-scroll" tabindex="0" role="region" aria-label="Список организаций"><table><thead><tr><th>Выбор</th><th>Организация</th><th>Сайт</th><th>Статус</th></tr></thead><tbody>'
            for record in records[:200]:
                badge, report = self.analysis_status(record, history, compact=True)
                if record['id'] in checked and not analysis_rows(record, history):
                    badge = '<span class="qualification">Уже проверен (сохранённый аудит)</span>'
                content += '<tr><td><input type="checkbox" form="analysis-selection" name="lead" value="' + esc(record['id']) + ('" disabled' if not errors_only and record['id'] not in available | checked else '"') + ' aria-label="Выбрать ' + esc(record['name']) + '"></td><td>' + link('/organizations/' + record['id'], record['name']) + '</td><td>'
                content += '<br>'.join(link(url, urlsplit(url).hostname or url) for url in record['websites'] if url)
                content += '</td><td>' + badge + ' ' + report + '</td></tr>'
            content += '</tbody></table></div><p>Показано ' + str(min(200, len(records))) + ' из ' + str(len(records)) + '. ' + link('/organizations', 'Все организации и фильтры') + '</p>'
        else:
            content += '<p>' + ('Ошибок для повтора нет.' if errors_only else 'Сначала соберите организации.') + '</p>'
        content += '<p><a class="cta" href="/proposals">Посмотреть готовые предложения →</a></p><p>' + link('/collect', '← Собрать организации') + ' · ' + link('/jobs', 'Прогресс заданий') + '</p>'
        if summary['active']:
            self.refresh_seconds = 5
        self.html(content)

    def execution_progress(self, row):
        jobs = self.server.jobs
        active = row['status'] in {'pending', 'queued', 'running'}
        params, result = json.loads(row['params']), json.loads(row['result'])
        if active:
            self.refresh_seconds = 5
        start = datetime.fromisoformat(row['started'] or row['created'])
        end = datetime.fromisoformat(row['ended']) if row['ended'] else datetime.now(timezone.utc)
        seconds = max(0, int((end - start).total_seconds()))
        elapsed = str(seconds // 60) + ' мин ' + str(seconds % 60) + ' с'
        content = '<style>.activity{display:inline-block;width:1em;height:1em;border:3px solid #ddd;border-top-color:#2875b9;border-radius:50%;animation:activity 1s linear infinite;vertical-align:middle}@keyframes activity{to{transform:rotate(360deg)}}@media(prefers-reduced-motion:reduce){.activity{animation:none}}</style>'
        if row['kind'] == 'parser-v3':
            reviewed, usable = result.get('cards_reviewed'), result.get('usable')
            # Read committed decisions only; the parser remains the sole writer.
            sequential = params.get('industry') == '1'
            if sequential or reviewed is None or usable is None:
                database = jobs.state_dir / ('medadvisor-sequential' if sequential else row['id']) / 'parser.sqlite'
                if sequential:
                    reviewed = usable = None
                try:
                    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=0.1)) as db:
                        if sequential:
                            # Parser run IDs are local to SQLite; bind by the job's execution interval.
                            runs = db.execute(
                                'SELECT id FROM runs WHERE julianday(started_at) >= julianday(?) '
                                'AND julianday(started_at) <= julianday(?) LIMIT 2',
                                (row['started'], end.isoformat())).fetchall() if row['started'] else []
                            if len(runs) == 1:
                                reviewed, usable = db.execute(
                                    'SELECT count(*), coalesce(sum(accepted), 0) FROM collection_decisions WHERE run_id=?',
                                    (runs[0][0],)).fetchone()
                        else:
                            reviewed, usable = db.execute('SELECT count(*), coalesce(sum(accepted), 0) FROM collection_decisions').fetchone()
                except sqlite3.Error:
                    pass
            title = 'Собираем организации' if active else 'Собрано ' + str(usable if usable is not None else '—') + ' из ' + str(params['target'])
            content += '<article class="progress-card" aria-live="polite"><h1>' + title + '</h1>'
            if active:
                content += '<p role="status"><span class="activity" aria-hidden="true"></span> Сбор выполняется</p>'
            content += '<p>Прошло: ' + elapsed + '</p>'
            content += '<p>Просмотрено карточек: <strong>' + str(reviewed if reviewed is not None else 'пока нет данных') + '</strong> · Пригодных организаций: <strong>' + str(usable if usable is not None else 'пока нет данных') + '</strong></p>'
            if not active:
                content += '<p>' + {'succeeded': 'Сбор завершён.', 'failed': 'Сбор завершён с ошибкой или цель не подтверждена.', 'cancelled': 'Сбор остановлен.'}.get(row['status'], '') + '</p>'
                if usable is None:
                    content += '<p>Итоговое количество не подтверждено.</p>'
                if row['status'] == 'succeeded':
                    content += '<p><a class="cta" href="/analysis?run=' + esc(row['id']) + '">Перейти к проверке сайтов →</a></p>'
        else:
            children = jobs.analysis_children(row['id']) if row['kind'] == 'analysis-batch' else [row]
            finished = sum(c['status'] not in {'pending', 'queued', 'running'} for c in children)
            totals = Counter()
            for child in children:
                if child['status'] == 'succeeded':
                    saved = observation(jobs.state_dir, child, json.loads(child['params'])['domain'])
                    totals[saved['qualification'] or 'HOLD'] += 1
                elif child['status'] in {'failed', 'cancelled'}:
                    totals['ERROR'] += 1
                elif child['status'] == 'skipped':
                    totals['skipped'] += 1
            content += '<article class="progress-card" aria-live="polite"><h1>Проверено ' + str(finished) + ' из ' + str(len(children)) + '</h1>'
            if params.get('repass') or 'repass_sources' in params:
                content += '<p>Повторная обработка по сохранённым досье. Пропущено: ' + str(totals['skipped']) + '.</p>'
            if active:
                activity = 'Обрабатываем досье' if params.get('repass') else 'Проверяем сайты'
                content += '<p role="status"><span class="activity" aria-hidden="true"></span> ' + activity + '</p>'

            content += '<p>Прошло: ' + elapsed + '</p><p>Готово предложений: ' + str(totals['READY']) + ' · Без предложения: ' + str(totals['REJECT']) + ' · Требует внимания: ' + str(totals['HOLD']) + ' · Ошибок / остановлено: ' + str(totals['ERROR']) + '</p>'
            running = [json.loads(c['params'])['domain'] for c in children if c['status'] == 'running']
            content += '<p>' + ('Сейчас проверяются сайты этого задания: ' if len(running) > 1 else 'Сейчас проверяется сайт этого задания: ') + esc(', '.join(running) or ('нет; ожидаем очередь или завершение' if active else 'нет; задание завершено')) + '</p>'
            content += '<p>READY — готово КП · REJECT — без КП · HOLD — требует внимания · ERROR — ошибка / остановлено. Итоги относятся только к этому заданию.</p>'
            for child in children:
                info = json.loads(child['params'])
                if child['status'] == 'skipped':
                    content += '<p>' + esc(info['name']) + ' (' + esc(info['domain']) + '): ' + esc(child['error']) + '</p>'
                elif child['error']:
                    content += '<p role="status">' + esc(info['domain']) + ': ошибка проверки. Подробности в «Служебном».</p>'
            content += '<p><a class="cta" href="/proposals">Посмотреть готовые предложения →</a></p>'
        if row['error'] and row['status'] == 'succeeded':
            content += '<p role="status">Есть служебные предупреждения. Подробности в «Служебном».</p>'
        elif row['error']:
            content += '<p role="alert">' + ('Не удалось подтвердить результат сбора.' if row['kind'] == 'parser-v3' else 'Задание завершено с ошибкой.') + ' Подробности в «Служебном».</p>'
        if active:
            content += '<p>Экран обновляется автоматически каждые 5 секунд.</p>'
            content += self.form('/jobs/' + row['id'] + '/cancel', 'Остановить', confirm=not row['kind'].startswith('analysis-'))
        return content + '</article>'

    def html(self, content, status=200):
        path = urlsplit(self.path).path
        if getattr(self.server, 'maintenance', False):
            content = ('<p role="alert" style="padding:16px;background:#fff3cd;color:#5c3800;'
                       'border:2px solid #a15c00"><strong>Режим технического обслуживания</strong><br>'
                       'Доступен просмотр сохранённых данных. Изменения и запросы к CRM заблокированы; '
                       'фоновые циклы рассылки и контроля остановлены.</p>') + content
        snapshot = getattr(self, 'workflow_snapshot', None)
        if snapshot is not None:
            created, attempted, refresh_failed = snapshot
            now = time.monotonic()
            age, attempt_age = max(0, int(now - created)), max(0, int(now - attempted))
            if refresh_failed or age > 120:
                content = (f'<p role="alert">Снимок устарел. Последний успех {age} с назад, '
                           f'последняя попытка {attempt_age} с назад.</p>') + content
            else:
                content = f'<p>Снимок обновлён {age} с назад, последняя попытка {attempt_age} с назад.</p>' + content
        if getattr(self, 'csv_import_form', False):
            content += ('<article><h2>Импорт CSV</h2><form method="post" action="/collect/import" enctype="multipart/form-data">'
                '<input type="hidden" name="csrf" value="' + esc(self.server.csrf_token) + '">'
                '<label>CSV UTF-8, до 2 МБ, до 2000 строк <input type="file" name="csv" accept=".csv,text/csv" required></label>'
                '<p>CSV с name, website, email, phone и исходными метаданными. Несколько email и телефонов разделяйте |. Импорт не запускает аудит.</p>'
                '<button type="submit">Импортировать CSV</button></form></article>')
        jobs = getattr(self.server, 'jobs', None)
        if status == 200 and path == '/collect' and jobs:
            latest = next((j for j in jobs.list() if j['kind'] == 'parser-v3'), None)
            if latest:
                start = content.find('<article><h2>Последний сбор</h2>')
                end = content.find('</article>', start)
                if start >= 0 and end >= 0:
                    content = content[:start] + self.execution_progress(jobs.get(latest['id'])) + '<details><summary>Служебное</summary>' + content[start:end + 10] + '</details>' + content[end + 10:]
        elif status == 200 and path == '/crm':
            content = '<p>' + link('/proposals', 'Выбрать READY и открыть предпросмотр передачи →') + '</p>' + content
        elif status == 200 and path == '/analysis/preview':
            data = self.index()
            history = jobs.analysis_history() if jobs else {}
            summary, _ = analysis_summary(data['leads'], history, {domain(r['target']) for r in data['reports'] if r['kind'] == 'audit'})
            run = parse_qs(urlsplit(self.path).query).get('run', [''])[0]
            content = '<p>' + link('/analysis' + ('?' + urlencode({'run': run}) if run else ''), '← Вернуться к выбранному списку сайтов') + '</p>' + analysis_summary_html(summary) + content
        elif status == 200 and path.startswith('/jobs/') and jobs:
            row = jobs.get(path.removeprefix('/jobs/'))
            if row and row['kind'] in {'parser-v3', 'analysis-batch', 'analysis-site'}:
                content = self.execution_progress(row) + '<details><summary>Служебное</summary>' + content + '</details>'
        super().html(content, status)

    def operation_dialog(self):
        return f'<script nonce="{self.operation_nonce}">' + """
(() => {
  const started = 'lexradar.operations.since';
  const dismissed = 'lexradar.operations.dismissed';
  const since = localStorage.getItem(started) ||
    new Date(Math.floor(Date.now() / 1000) * 1000).toISOString();
  localStorage.setItem(started, since);
  const dialog = document.createElement('dialog');
  dialog.setAttribute('aria-labelledby', 'operation-title');
  dialog.style.cssText = 'position:fixed;inset:1rem 1rem auto auto;margin:0;z-index:1000;' +
    'max-width:min(36rem,85vw);max-height:70vh;padding:1.5rem;box-shadow:0 6px 25px #0005';
  dialog.setAttribute('aria-live', 'polite');
  dialog.innerHTML = '<h2 id="operation-title">Завершённые операции</h2><ul></ul>';
  dialog.addEventListener('cancel', event => event.preventDefault());
  document.body.append(dialog);
  const list = dialog.querySelector('ul');
  let visible = '';
  async function poll() {
    try {
      const response = await fetch('/operation-results?since=' + encodeURIComponent(since));
      if (!response.ok) return;
      const seen = new Set(JSON.parse(localStorage.getItem(dismissed) || '[]'));
      const pending = (await response.json()).filter(row => !seen.has(row.id));
      const key = pending.map(row => row.id).join(',');
      if (key === visible) return;
      visible = key;
      list.replaceChildren();
      for (const row of pending) {
        const item = document.createElement('li');
        const title = document.createElement('strong');
        title.textContent = row.title + ' · ' + new Date(row.ended).toLocaleString('ru-RU');
        const metrics = document.createElement('p');
        metrics.textContent = Object.entries(row.metrics).map(([label, total]) => label + ' ' + total).join(' · ');
        const protocol = document.createElement('a');
        protocol.href = row.url;
        protocol.textContent = 'Полный протокол';
        const close = document.createElement('button');
        close.type = 'button';
        close.textContent = 'Закрыть';
        close.style.marginInlineStart = '1rem';
        close.addEventListener('click', () => {
          const saved = new Set(JSON.parse(localStorage.getItem(dismissed) || '[]'));
          saved.add(row.id);
          localStorage.setItem(dismissed, JSON.stringify([...saved]));
          item.remove();
          if (!list.children.length) dialog.close();
        });
        item.append(title, metrics, protocol, ' ', close);
        list.append(item);
      }
      if (pending.length && !dialog.open) dialog.show();
      if (!pending.length && dialog.open) dialog.close();
    } catch {
      // Retry transient request failures.
    } finally {
      setTimeout(poll, 5000);
    }
  }
  poll();
})();
</script>"""

    def operation_results(self):
        since = parse_qs(urlsplit(self.path).query).get('since', [''])[0]
        try:
            cutoff = datetime.fromisoformat(since)
            if cutoff.utcoffset() is None:
                raise ValueError
        except ValueError:
            return self.respond_json(400, {'error': 'invalid_operation_cutoff'})
        jobs = getattr(self.server, 'jobs', None)
        rows = []
        if jobs:
            kinds = ('parser-v3', 'analysis-batch', 'crm-batch', *TASKS)
            placeholders = ','.join('?' for _ in kinds)
            with jobs.lock:
                rows = jobs.db.execute(
                    f'SELECT id,kind,status,ended,result FROM jobs WHERE ended >= ? '
                    f'AND kind IN ({placeholders}) ORDER BY ended, id',
                    (cutoff.astimezone(timezone.utc).isoformat(timespec='seconds'), *kinds)).fetchall()
        results = []
        for row in rows:
            kind, identifier, ended = row['kind'], row['id'], row['ended']
            url = '/jobs/' + identifier
            if kind == 'parser-v3':
                title = 'Сбор организаций'
                result = json.loads(row['result'])
                metrics = {'Обработано': result.get('cards_reviewed', '—'), 'Пригодных': result.get('usable', '—'),
                           'ERROR': int(row['status'] in {'failed', 'cancelled'})}
            elif kind == 'analysis-batch':
                title, metrics = self.analysis_operation_result(jobs, identifier)
            elif kind == 'crm-batch':
                title, url = 'Передача КП в CRM', '/crm/batch/' + identifier
                metrics = self.crm_operation_metrics(json.loads(row['result']))
            else:
                title = TASKS[kind]
                metrics = {'Обработано': 1, 'Успешно': int(row['status'] == 'succeeded'),
                           'ERROR': int(row['status'] in {'failed', 'cancelled'})}
            results.append(dict(id=identifier, title=title, ended=ended, metrics=metrics, url=url))
        self.respond_json(200, results)

    @staticmethod
    @lru_cache(maxsize=64)
    def analysis_operation_result(jobs, identifier):
        params = json.loads(jobs.get(identifier)['params'])
        title = 'Повторная обработка досье' if params.get('repass') else 'Проверка сайтов'
        counts = Counter()
        for child in jobs.analysis_children(identifier):
            status = child['status']
            if status == 'succeeded':
                target_domain = json.loads(child['params'])['domain']
                saved = observation(jobs.state_dir, child, target_domain, read_dossier=False)
                counts[saved['qualification'] or 'HOLD'] += 1
            else:
                counts['Пропущено' if status == 'skipped' else 'ERROR'] += 1
        return title, {'Обработано': sum(counts.values()), **{key: counts[key] for key in
                       ('READY', 'REJECT', 'HOLD', 'ERROR', 'Пропущено')}}

    @staticmethod
    def crm_operation_metrics(job):
        counts = Counter(row[0] for row in job['articles'])
        operations = Counter(operation for _, _, _, operations in job['articles'] for operation in operations)
        return {'Обработано': len(job['articles']), 'Успешно': counts['success'], 'HOLD': counts['hold'],
                'ERROR': counts['error'] + (job['total'] - len(job['articles']) if job['failed'] else 0),
                'Ранее завершено': job['skipped'], 'Организаций': operations['Account'],
                'PDF': operations['pdf'], 'Черновиков': operations['Email']}

    def network_selection(self, data, state=None):
        from src.lexradar.crm_networks import select_networks
        if state is None:
            state = self.crm_history()
        offers = {o['lead']['id']: o for o in data['offers']}
        rows = []
        for lead in data['leads']:
            offer = offers.get(lead['id'])
            rows.append(dict(id='web-account-' + lead['id'], company_name=lead['name'],
                             website=next(iter(lead['websites']), ''), email=lead.get('email') or '',
                             emails=[c['email'] for c in offer['saved']['contacts']] if offer else [],
                             eligible=bool(offer)))
        return select_networks(rows, state)

    @staticmethod
    def read_history_snapshot(path):
        with path.open('rb') as stream:
            stat = os.fstat(stream.fileno())
            raw = stream.read(8_000_001)
            if len(raw) > 8_000_000:
                raise ValueError('History too large')
            state = json.loads(raw.decode('utf-8'))
        if not isinstance(state, dict) or any(not isinstance(v, dict) for v in state.values()):
            raise ValueError('Invalid history')
        return state, stat.st_mtime

    def local_history(self, path, lock_path):
        with lock_path.open('r') as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return self.read_history_snapshot(path)[0]

    def mailing_history(self, directory):
        queue = directory / 'mailing.json'
        archive = directory / 'mailing-archive.json'
        try:
            lock = (directory / 'mailing.lock').open('r')
        except FileNotFoundError:
            if queue.exists() or archive.exists():
                raise
            return {}, None, False
        with lock:
            busy = False
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                busy = True
            # Atomic replacement keeps the opened queue intact while the cycle writes.
            # Read the queue first because cycle removes rows already in the archive.
            try:
                current, saved_at = self.read_history_snapshot(queue)
            except FileNotFoundError:
                if busy:
                    raise
                current, saved_at = {}, None
            try:
                observed, _ = self.read_history_snapshot(archive)
            except FileNotFoundError:
                observed = {}
            observed.update(current)
            return observed, saved_at, busy

    @staticmethod
    def crm_snapshot_status(availability):
        saved_at = availability.get('mailing_saved_at')
        if saved_at is None:
            return ''
        age = max(0, int(time.time() - saved_at))
        message = f'Возраст сохранённого снимка очереди CRM: {age} с.'
        if availability['mailing_busy']:
            message += ' Идёт фоновая сверка или обновление очереди.'
        return '<p role="status">' + message + '</p>'

    def crm_history(self):
        directory = Path.home() / '.local/state/lexradar'
        # Missing primary history is unknown, never an empty CRM.
        state = self.local_history(directory / 'crm-prepare.json', directory / 'crm-prepare.lock')
        path = directory / 'espo-export.json'
        if path.exists():
            state.update({'export:' + k: v for k, v in self.local_history(path, path.with_suffix('.lock')).items()})
        return state

    @staticmethod
    def crm_remaining_ids(offers, networks, prepared):
        from src.lexradar.crm_networks import network_keys
        from src.lexradar import crm_prepare as crm
        prepared = dict(prepared)
        for offer in offers:
            lead = offer['lead']
            source = 'web-account-' + lead['id']
            snapshot = offer.get('crm_readiness') or {}
            entry = prepared.get(source, {})
            result = entry.get('result', {})
            # Only a pre-write identity HOLD with the same verified binding can be reconsidered.
            if (result.get('status') == 'HOLD_IDENTITY' and entry.get('steps') == {}
                    and source + ':draft' not in prepared and snapshot.get('identity')
                    and not any(entry.get(k) or result.get(k) for k in
                                ('account_id', 'document_id', 'email_id', 'draft_error', 'draft_failure'))
                    and not any(m.get('document_id') or m.get('attachment_id')
                                for m in result.get('materials', []))):
                row = dict(website=lead['websites'][0], company_name=lead['name'], letter_text=crm.WEB_LETTER)
                if entry.get('binding') == crm.binding_key(row, snapshot['materials']):
                    del prepared[source]
        used = set()
        for entry in prepared.values():
            for binding in [entry.get('network'), entry.get('binding')] + entry.get('previous_bindings', []):
                if isinstance(binding, dict):
                    used.update(network_keys(binding))
        return [o['lead']['id'] for o in offers
                if networks['web-account-' + o['lead']['id']]['status'] == 'REPRESENTATIVE'
                and 'web-account-' + o['lead']['id'] not in prepared
                and 'web-account-' + o['lead']['id'] + ':draft' not in prepared
                and not network_keys(dict(website=o['lead']['websites'][0], company_name=o['lead']['name'])) & used
                and (networks['web-account-' + o['lead']['id']]['email'] or o['lead'].get('phone'))]

    def crm_availability(self, data):
        prepared = self.crm_history()
        directory = self.server.jobs.state_dir
        observed, mailing_saved_at, mailing_busy = self.mailing_history(directory)
        # Saved queue bindings also prevent a new transfer after journal changes.
        for eid, row in observed.items():
            prepared['mailing:' + eid] = dict(row, binding=dict(
                website=row.get('website', ''), company_name=row.get('name', '')))
            source = row.get('source_id')
            if source:
                prepared.setdefault(source, row)
        networks = self.network_selection(data, prepared)
        remaining = self.crm_remaining_ids(data['offers'], networks, prepared)
        from src.lexradar import crm_prepare as crm
        retry, completed = {}, set()
        transferred, sent, accounts = set(), set(), set()
        by_source = defaultdict(set)
        by_domain = defaultdict(set)
        for key, entry in prepared.items():
            by_source[key.removesuffix(':draft')].add(key)
            if isinstance(source_id := entry.get('source_id'), str):
                by_source[source_id].add(key)
            binding = entry.get('network') or entry.get('binding') or {}
            if isinstance(binding, dict):
                by_domain[domain(binding.get('website', ''))].add(key)
        for offer in data['offers']:
            lead = offer['lead']
            source = 'web-account-' + lead['id']
            host = domain(lead['websites'][0])
            entry = prepared.get(source, {})
            snapshot = offer.get('crm_readiness') or {}
            if entry.get('result', {}).get('status') in {'DRAFT_VERIFIED', 'DOCUMENT_VERIFIED_NO_DRAFT'}:
                completed.add(lead['id'])
            elif entry and snapshot.get('materials') and not snapshot.get('identity_error'):
                row = dict(website=lead['websites'][0], company_name=lead['name'], letter_text=crm.WEB_LETTER)
                draft = prepared.get(source + ':draft', {})
                stage = crm.web_retry_stage(entry, draft)
                network = networks[source]
                bound_email = entry.get('draft_contact', entry.get('network', {}).get('email', ''))
                if (stage and network['status'] == 'REPRESENTATIVE' and network['email'] == bound_email
                        and entry.get('binding') == crm.binding_key(row, snapshot['materials'])):
                    retry[lead['id']] = stage
            for key in by_source.get(source, set()) | by_domain.get(host, set()):
                entry = prepared[key]
                result = entry.get('result', {})
                steps = entry.get('steps', {})
                aid = entry.get('account_id') or result.get('account_id') or steps.get('account', {}).get('id')
                if aid:
                    accounts.add(aid)
                if (aid or result.get('document_id') or result.get('email_id')
                        or entry.get('document_id') or steps.get('document', {}).get('id')
                        or steps.get('email', {}).get('id')):
                    transferred.add(lead['id'])
                if entry.get('status') == 'SENT' and entry.get('checked_at'):
                    sent.add(aid or lead['id'])
        # Older confirmed Sent remain evidence even if the queue no longer contains them.
        path = directory / 'followup.sqlite3'
        if path.exists():
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
                for (raw,) in db.execute('SELECT record FROM snapshot'):
                    row = json.loads(raw)
                    if row.get('account_id') in accounts and row.get('date_sent'):
                        sent.add(row['account_id'])
        holds = Counter()
        recent = 0
        cutoff = datetime.fromtimestamp(time.time() - 15 * 60, timezone.utc).isoformat()
        for source, entry in prepared.items():
            if not source.startswith('web-account-') or source.endswith(':draft'):
                continue
            result = entry.get('result', {})
            if result.get('status', '').startswith('HOLD'):
                kind = result.get('hold_kind', 'blocking')
                holds[kind] += 1
                if result.get('technical_failure_at', '') >= cutoff:
                    recent += 1
        return dict(networks=networks, remaining=remaining, retry=retry, completed=completed,
                    transferred=len(transferred), sent=len(sent), holds=holds, recent_crm_failures=recent,
                    mailing_saved_at=mailing_saved_at, mailing_busy=mailing_busy)

    def holds_page(self):
        data, _, counts = self.workflow()
        params = parse_qs(urlsplit(self.path).query)
        category = params.get('category', [''])[0]
        sort = params.get('sort', [''])[0]
        query = params.get('q', [''])[0].strip().casefold()
        categories = {
            'evidence': ('Нет подтверждённых признаков', 'Проверить сохранённые материалы вручную. Без доказательств не делать юридических выводов и не создавать КП.'),
            'review': ('Надёжность доказательств требует проверки', 'Вручную сверить доказательства и ограничения результата; HOLD не подтверждает нарушение.'),
            'technical': ('Техническая недоступность / ограничения сбора', 'Согласовать повторную проверку; при robots_disallow сначала проверить разрешение на сбор.'),
            'identity': ('Связь результата с организацией', 'Сверить домен и запуск; проверить возможный дубль без удаления данных.'),
            'unknown': ('Причина не определена', 'Проверить сохранённый результат и журнал; не переводить в READY автоматически.'),
        }
        rows = []
        for row in data['holds']:
            rows.append((hold_category(row), row))
        totals = Counter(key for key, _ in rows)
        if params.get('format') == ['stats']:
            self.respond_json(200, dict(
                generated_at=datetime.now(timezone.utc).isoformat(timespec='seconds'),
                scope='latest_audit_hold_per_normalized_domain',
                total=len(rows), categories={key: totals[key] for key in categories},
                index_warnings=data.get('warnings', 0)))
            return
        if sort == 'category':
            order = list(categories)
            rows.sort(key=lambda item: (order.index(item[0]), item[1]['host']))
        content = '<h1>Разобрать HOLD</h1><p>Актуальных HOLD: <strong>' + str(counts['HOLD']) + '</strong>. Один последний анализ на нормализованный домен. Филиалы одного домена объединены; разные домены одной сети могут оставаться отдельно. CRM HOLD и ошибки заданий сюда не входят.</p>'
        content += '<p>Повтор доступен только для технических ограничений и проверки надёжности доказательств. Используется штатный анализ с соблюдением robots.txt; HOLD изменится только по новому результату. Юридический итог движка и коммерческий HOLD различаются; исходный итог доступен в results.csv и review.json.</p>'
        content += '<p>' + link('/holds?format=stats', 'Обезличенная статистика (JSON, вся выборка)') + '</p>'
        if data.get('warnings'):
            content += '<p role="status">Есть ограничения индекса: ' + str(data['warnings']) + '. Полнота базы не гарантирована.</p>'
        content += '<table><thead><tr><th>Категория</th><th>Количество</th><th>Рекомендуемое действие</th></tr></thead><tbody>'
        for key, (title, action) in categories.items():
            content += '<tr><td>' + link('/holds?' + urlencode({'category': key}), title) + '</td><td>' + str(totals[key]) + '</td><td>' + esc(action) + '</td></tr>'
        content += '</tbody></table><form method="get" action="/holds"><label>Категория <select name="category"><option value="">Все</option>'
        for key, (title, _) in categories.items():
            content += '<option value="' + key + '"' + (' selected' if category == key else '') + '>' + esc(title) + '</option>'
        content += '</select></label><label>Порядок <select name="sort"><option value="">По списку организаций</option><option value="category"' + (' selected' if sort == 'category' else '') + '>По категории и домену</option></select></label>'
        content += '<label>Поиск <input name="q" value="' + esc(params.get('q', [''])[0]) + '"></label><button>Показать</button></form>'
        content += '<form method="post" action="/holds/retry"><input type="hidden" name="csrf" value="' + esc(self.server.csrf_token) + '">'
        if category in {'technical', 'review'}:
            content += '<label><input type="checkbox" id="hold-all"> Выбрать все показанные в текущей категории</label>'
        content += '<p role="status" aria-live="polite">Выбрано организаций: <strong id="hold-count">0</strong></p><button>Повторно проверить выбранные</button>'
        content += '<table><thead><tr><th>Выбор</th><th>Организация</th><th>Домен</th><th>Категория и причина</th><th>Сохранённый источник</th></tr></thead><tbody>'
        shown = 0
        for key, row in rows:
            reason = row['saved']['reason'] or 'Причина не определена'
            if category and key != category:
                continue
            if query and query not in (row['lead']['name'] + ' ' + row['host'] + ' ' + reason + ' ' + categories[key][0]).casefold():
                continue
            shown += 1
            base = '/analysis-files/' + row['job']['id'] + '/'
            checkbox = ('<input type="checkbox" name="lead" value="' + esc(row['lead']['id']) + '" aria-label="Выбрать ' + esc(row['lead']['name']) + '">' if key in {'technical', 'review'} else '—')
            content += '<tr><td>' + checkbox + '</td><td>' + esc(row['lead']['name']) + '</td><td>' + esc(row['host']) + '</td><td>' + esc(categories[key][0]) + '<br>' + esc(reason) + '</td><td>' + link('/jobs/' + row['job']['id'], 'Результат задания') + ' · ' + link(base + 'results.csv', 'results.csv') + ' · ' + link(base + 'review.json', 'review.json (если сохранён)') + '</td></tr>'
            if row['saved'].get('warning'):
                content += '<tr><td colspan="5">Ограничение сохранённого источника: ' + esc(row['saved']['warning']) + '</td></tr>'
        self.followup_nonce = secrets.token_urlsafe(24)
        content += '''</tbody></table></form><script nonce="''' + self.followup_nonce + '''">
const boxes = [...document.querySelectorAll('input[name="lead"]')];
const all = document.getElementById('hold-all');
function countHolds() {
  const count = boxes.filter(box => box.checked).length;
  document.getElementById('hold-count').textContent = count;
  if (all) { all.checked = boxes.length > 0 && count === boxes.length; all.indeterminate = count > 0 && count < boxes.length; }
}
boxes.forEach(box => box.addEventListener('change', countHolds));
if (all) all.addEventListener('change', () => { boxes.forEach(box => box.checked = all.checked); countHolds(); });
countHolds();
</script>'''
        try:
            self.html(content + '<p>Показано: ' + str(shown) + '</p>')
        finally:
            self.followup_nonce = None

    def start_repass(self, values):
        categories = set(values.get('category', []))
        runs = values.get('run', [])
        jobs = getattr(self.server, 'jobs', None)
        try:
            if (not jobs or values.get('confirm') != ['yes']
                    or not categories or categories - {'HOLD', 'REJECT', 'ERROR'}
                    or len(runs) > 1 or set(values) - {'csrf', 'confirm', 'category', 'run'}):
                raise ValueError('Выберите категории и подтвердите повторную обработку')
            self.path = '/analysis' + ('?' + urlencode({'run': runs[0]}) if runs else '')
            identifier = jobs.submit_repass(self.index()['leads'], categories)
        except ValueError as exc:
            self.html('<p>' + esc(exc) + '</p><p>' + link('/analysis', 'Вернуться к проверке сайтов') + '</p>', 400)
            return
        self.send_response(303)
        self.send_header('Location', '/jobs/' + identifier)
        self.send_header('Content-Length', '0')
        self.end_headers()

    def retry_holds(self, values):
        back = '<p>' + link('/holds', 'Вернуться к HOLD') + '</p>'
        try:
            if set(values) - {'csrf', 'confirm', 'lead', 'batch'}:
                raise ValueError('Некорректная форма')
            batch = 'batch' in values
            if batch and (values['batch'] != ['30'] or 'lead' in values):
                raise ValueError('Некорректная форма')
            selected = set(values.get('lead', []))
            jobs = self.server.jobs
            with jobs.lock:
                records = [row['lead'] for row in self.workflow()[0]['holds']
                           if batch or hold_category(row) in {'technical', 'review'}]
                if batch:
                    records = records[:30]
                    selected = {r['id'] for r in records}
                if not selected or len(selected) > 200 or not selected <= {r['id'] for r in records}:
                    raise ValueError('Выбор пуст или HOLD уже изменился; обновите список')
                # Explicit repeats use the existing queue; new-only filtering does not apply to HOLD.
                token, preview = Jobs.preview_analysis(jobs, records, identifiers=selected)
                try:
                    if not preview['params']['sites']:
                        raise ValueError('Выбрано: ' + str(len(selected)) + '. Поставлено: 0. ' + '; '.join(preview['params']['skipped']))
                    identifier = jobs.submit_analysis(token)
                finally:
                    jobs.previews.pop(token, None)
            content = '<h1>Повторная проверка поставлена в очередь</h1><p>Выбрано организаций: ' + str(len(selected)) + '. Поставлено: ' + str(len(preview['params']['sites'])) + '. Пропущено: ' + str(len(preview['params']['skipped'])) + '.</p>'
            for reason in preview['params']['skipped']:
                content += '<p>' + esc(reason) + '</p>'
            self.html(content + link('/jobs/' + identifier, 'Прогресс проверки') + back)
        except ValueError as exc:
            self.html('<h1>Повторная проверка не поставлена в очередь</h1><p>' + esc(exc) + '</p>' + back, 400)
        except (OSError, sqlite3.Error):
            self.html('<h1>Не удалось подтвердить постановку в очередь</h1><p>Проверьте журнал заданий перед повтором.</p>' + back, 503)

    def proposals_page(self):
        data, _, counts = self.workflow()
        content = '<h1>Готовые предложения</h1><p>Всего подготовлено КП (актуальные по доменам): <strong>' + str(counts['READY']) + '</strong>'
        content += ' · REJECT — нет предложения: ' + str(counts['REJECT'])
        content += ' · HOLD — требует внимания: ' + str(counts['HOLD'])
        content += ' · ' + link('/analysis?analysis_errors=yes', 'Ошибки анализа: ' + str(counts['ERROR'])) + '</p>'
        content += '<p>' + link('/holds', 'Разобрать HOLD') + '</p>'
        params = parse_qs(urlsplit(getattr(self, 'path', '/proposals')).query)
        historical = params.get('view') == ['history']
        content += '<p>' + link('/proposals', 'Ожидают передачи') + ' · ' + link('/proposals?view=history', 'Все подготовленные КП / история') + '</p>'
        content += '<form method="get" action="/proposals"><button name="select" value="remaining">Выбрать оставшиеся для CRM</button></form>'
        run = '' if params.get('select') == ['remaining'] else params.get('run', [''])[0]
        runs = {m['run_id']: m.get('run_name', m['run_id']) for lead in data['leads']
                for m in lead.get('members', [lead]) if m.get('run_id')}
        content += '<form method="get" action="/proposals">' + ('<input type="hidden" name="view" value="history">' if historical else '') + '<label>Запуск сбора <select name="run"><option value="">Вся база</option>'
        for key, name in sorted(runs.items()):
            content += '<option value="' + esc(key) + '"' + (' selected' if run == key else '') + '>' + esc(name) + '</option>'
        content += '</select></label><button>Показать</button></form>'
        try:
            availability = self.crm_availability(data)
            networks = availability['networks']
            remaining_ids = availability['remaining']
            retry_ids = availability.get('retry', {})
            remaining_count = len(remaining_ids)
            content += self.crm_snapshot_status(availability)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error):
            networks, remaining_ids = {}, []
            retry_ids = {}
            remaining_count = '—'
            content += '<p role="status">История CRM недоступна; выбор заблокирован до сверки.</p>'
        offers = [o for o in data['offers']
                  if (historical or o['lead']['id'] in remaining_ids or o['lead']['id'] in retry_ids)
                  and (not run or any(m.get('run_id') == run for m in o['lead'].get('members', [o['lead']])))]
        new_ids = [o['lead']['id'] for o in offers if o['lead']['id'] in remaining_ids or o['lead']['id'] in retry_ids]
        content += '<p>Ожидают новой передачи по локальной истории: ' + str(remaining_count) + '. Показано КП: ' + str(len(offers)) + '.</p>'
        limit = params.get('select', [''])[0]
        selected = set(new_ids if limit == 'remaining' else new_ids if limit == 'all' else new_ids[:int(limit)] if limit in {'10', '20', '30'} else [])
        content += '<p>Доступно для передачи или безопасного продолжения: ' + str(len(new_ids)) + '. При подтверждении выполняются проверки дублей в CRM.</p>'
        content += '<form method="get" action="/proposals"><input type="hidden" name="run" value="' + esc(run) + '">' + ('<input type="hidden" name="view" value="history">' if historical else '')
        for value, label in [('10', 'Выбрать первые 10'), ('20', 'Выбрать первые 20'), ('30', 'Выбрать первые 30'), ('all', 'Выбрать все доступные')]:
            content += '<button name="select" value="' + value + '"' + ('' if new_ids else ' disabled') + '>' + label + '</button>'
        content += '</form><p role="status">Отмечено быстрым выбором: ' + str(len(selected)) + '. Галочки можно изменить перед передачей.</p>'
        content += '<form method="post" action="/crm/preview" id="crm-selection"><input type="hidden" name="csrf" value="' + esc(self.server.csrf_token) + '"><input type="hidden" name="stage" value="preview"><button>Передать выбранные в CRM →</button></form>'
        excluded = sum(networks.get('web-account-' + o['lead']['id'], {}).get('status') == 'DUPLICATE_NETWORK' for o in offers)
        content += '<p>Исключено филиалов из CRM-выбора в показанных КП: <strong>' + str(excluded) + '</strong>. Аудиты и КП сохранены.</p>'
        content += '<div class="table-scroll" tabindex="0" role="region" aria-label="Список организаций"><table><thead><tr><th>№</th><th>CRM</th><th>Включить в рассылку</th><th>Организация</th><th>Сайт</th><th>Контакт</th><th>Основание КП</th><th>Статус</th><th>Дата КП (UTC)</th><th>КП</th></tr></thead><tbody>'
        for number, offer in enumerate(offers, 1):
            lead = offer['lead']
            network = networks.get('web-account-' + lead['id'], {})
            contact = network.get('email') or lead.get('phone') or ''
            content += '<tr><td>' + str(number) + '</td><td><input form="crm-selection" type="checkbox" name="lead" value="' + esc(lead['id']) + '" aria-label="Выбрать ' + esc(lead['name']) + '"' + (' checked' if lead['id'] in selected else '') + ('' if lead['id'] in remaining_ids or lead['id'] in retry_ids else ' disabled') + '>'
            content += ('<br>Можно продолжить' if lead['id'] in retry_ids else '') + '</td>'
            content += '<td><label><input form="crm-selection" type="checkbox" name="mailing" value="' + esc(lead['id']) + '" checked> Включить в рассылку</label></td>'
            content += '<td>' + link('/organizations/' + lead['id'], lead['name']) + '</td><td>' + link(lead['websites'][0], target(lead['websites'][0])[1]) + '</td><td>' + esc(contact or 'Не указан') + '</td>'
            content += '<td>' + '<br>'.join(esc(b) for b in offer['basis']) + '</td><td><span class="qualification ready">READY</span>' + (('<br>Последний анализ: ' + esc(offer['latest_status'])) if offer['latest_status'] != 'READY' else '') + '</td><td>' + esc(offer['job']['ended'] or offer['job']['created']) + '</td><td><a class="cta" href="/proposal-files/' + offer['job']['id'] + '/pdf">Открыть КП</a>'
            content += '<br>' + esc(network.get('status', 'HOLD')) + ': представитель — ' + esc(network.get('representative_name', 'требуется сверка')) + '; исключено в группе: ' + str(network.get('excluded', 0))
            content += '<br>' + link('/proposal-files/' + offer['job']['id'] + '/html', 'HTML') + '</td></tr>'
        self.html(content + '</tbody></table></div><p>' + link('/analysis', '← Проверка сайтов') + ' · ' + link('/crm', '4. Передать в CRM →') + '</p>')

    def crm_selection_preview(self, params=None):
        if params is None:
            params = parse_qs(urlsplit(self.path).query)
        selected = set(params.get('lead', []))
        mailing = set(params.get('mailing', [])) & selected
        content = '<h1>Передача готовых КП в CRM</h1>'
        content += '<p>Предпросмотр без запросов в CRM. При передаче внутреннее согласование завершено автоматически: Account, PDF и черновик письма готовятся последовательно с техническими проверками.</p>'
        back = '<p>' + link('/proposals', '← Вернуться к выбору готовых предложений') + '</p>'
        if not selected:
            self.html(content + '<p>Ничего не выбрано. Отметьте готовые предложения галочками.</p>' + back)
            return
        data = self.workflow()[0]
        try:
            availability = self.crm_availability(data)
            eligible = set(availability['remaining']) | availability.get('retry', {}).keys()
            completed = selected & availability.get('completed', set())
            content += self.crm_snapshot_status(availability)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error):
            eligible, completed = set(), set()
            content += '<p role="status">История CRM недоступна; выбор заблокирован до сверки.</p>'
        available = selected & eligible
        offers = [o for o in data['offers'] if o['lead']['id'] in available]
        content += '<p>Выбрано организаций: ' + str(len(selected)) + '. Доступно READY с КП: ' + str(len(offers)) + '.</p>'
        if completed:
            content += '<p>Ранее завершено, будет пропущено: ' + str(len(completed)) + '.</p>'
        if len(offers) + len(completed) != len(selected):
            content += '<p>Часть предложений недоступна или требует ручной сверки. Проверьте выбор.</p>'
        for offer in offers:
            lead = offer['lead']
            contacts = list(dict.fromkeys(c for c in [lead.get('email'), lead.get('phone')]
                                         + [c['email'] for c in offer['saved']['contacts']] if c))
            content += '<article><h2>' + esc(lead['name']) + '</h2><p>Сайт: '
            content += link(lead['websites'][0], lead['websites'][0]) + '</p><p>Контакты: '
            content += esc(', '.join(contacts) if contacts else 'Не указаны — требуется проверка') + '</p><p>Автоматическая рассылка: ' + ('включить при подтверждённом основании' if lead['id'] in mailing else 'исключена оператором') + '</p><p>'
            content += link('/proposal-files/' + offer['job']['id'] + '/pdf', 'Открыть КП (PDF)') + ' · '
            content += link('/proposal-files/' + offer['job']['id'] + '/html', 'Открыть КП (HTML)') + '</p></article>'
        if offers and len(offers) + len(completed) == len(selected) and all(
                o['lead'].get('email') or o['lead'].get('phone') or o['saved']['contacts'] for o in offers):
            fields = ''.join('<input type="hidden" name="lead" value="' + esc(lead_id) + '">' for lead_id in sorted(selected))
            fields += ''.join('<input type="hidden" name="mailing" value="' + esc(lead_id) + '">' for lead_id in sorted(mailing))
            content += self.form('/crm/preview', 'Передать КП в CRM', fields, confirm=False)
            self.followup_nonce = secrets.token_urlsafe(24)
            content += '<p id="crm-start" role="status" hidden></p><script nonce="' + self.followup_nonce + '''">
const form = document.querySelector('form[action="/crm/preview"]');
const status = document.getElementById('crm-start');
const button = form.querySelector('button');
window.addEventListener('pageshow', () => {
    button.disabled = false;
    status.hidden = true;
});
form.addEventListener('submit', () => {
    button.disabled = true;
    status.textContent = 'Подготовка к передаче. Обработано 0 из ''' + str(len(offers)) + '''.';
    status.hidden = false;
});
</script>'''
        self.html(content + '<p>Передача не подтверждает согласие получателя на рекламную отправку. Без отдельного подтверждённого основания отправка заблокирована.</p>' + back)

    def do_POST(self):
        if getattr(self.server, 'local_crm_repeat', False):
            self.respond_json(405, {'error': 'crm_repeat_preview_read_only'})
            return
        if getattr(self.server, 'maintenance', False) and urlsplit(self.path).path != '/refresh':
            self.respond_json(503, {'error': 'maintenance_mode'})
            return
        repeat_state = getattr(self.server, 'crm_repeat_state', None)
        path = urlsplit(self.path).path
        if (repeat_state and path.startswith(('/autonomous', '/second-touch'))
                and (repeat_state != self.server.state_dir
                     or path not in {'/second-touch/group', '/second-touch/approve', '/second-touch/prepare', '/second-touch/simulate', '/second-touch/draft'})):
            self.respond_json(405, {'error': 'crm_repeat_preview_read_only'})
            return
        if self.path == '/internal/lexradar/scheduled-repeat':
            return self.scheduled_repeat_post()
        self.invalidate_workflow()
        try:
            return self._do_POST()
        finally:
            self.invalidate_workflow()

    scheduled_repeat_lock = threading.Lock()
    scheduled_repeat_nonces = {}

    def scheduled_repeat_post(self):
        token = os.environ.get('LEXRADAR_SCHEDULED_REPEAT_TOKEN', '')
        if (not self.valid_local_request() or not re.fullmatch(r'[0-9a-f]{64}', token)
                or self.headers.get_all('Origin') or self.headers.get_all('Transfer-Encoding')):
            return self.respond_json(403, {'error': 'forbidden'})
        auth = self.headers.get_all('Authorization', [])
        if len(auth) != 1 or not re.fullmatch(r'LexRadar [0-9a-f]{64}', auth[0]):
            return self.respond_json(403, {'error': 'forbidden'})

        from control_second_touch import (
            DraftAPI, JOURNALS, OPERATOR_EVIDENCE, RepeatPreviewAPI, https_crm_url, scheduled_repeat_decision,
        )

        lengths = self.headers.get_all('Content-Length', [])
        if (len(lengths) != 1 or not re.fullmatch(r'[0-9]{1,3}', lengths[0])
                or not 1 <= int(lengths[0]) <= 512 or self.headers.get_content_type() != 'application/json'):
            return self.respond_json(400, {'error': 'invalid_request'})
        try:
            self.connection.settimeout(5)
            raw = self.rfile.read(int(lengths[0]))
        except OSError:
            return self.respond_json(400, {'error': 'invalid_request'})
        key = bytes.fromhex(token)
        if not hmac.compare_digest(auth[0][9:], hmac.new(key, b'request\n' + raw, hashlib.sha256).hexdigest()):
            return self.respond_json(403, {'error': 'forbidden'})
        try:
            request = json.loads(raw)
            if not isinstance(request, list):
                raise ValueError
            email_id, slot, modified_at, enabled, issued_at, nonce = request
            if (not isinstance(email_id, str) or not ID.fullmatch(email_id)
                    or type(enabled) is not bool
                    or type(issued_at) is not int or abs(int(time.time()) - issued_at) > 30
                    or not isinstance(nonce, str) or not re.fullmatch(r'[0-9a-f]{32}', nonce)
                    or any(not isinstance(value, str) or not re.fullmatch(
                        r'[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}', value)
                        for value in (slot, modified_at))):
                raise ValueError
            sent_time(slot)
            sent_time(modified_at)
        except (ValueError, TypeError):
            return self.respond_json(400, {'error': 'invalid_request'})
        with self.scheduled_repeat_lock:
            now = int(time.time())
            nonces = self.scheduled_repeat_nonces
            for expired in [item for item, until in nonces.items() if until < now]:
                del nonces[expired]
            if nonce in nonces or abs(now - issued_at) > 30:
                return self.respond_json(403, {'error': 'forbidden'})
            nonces[nonce] = issued_at + 30
        try:
            origin = os.environ.get('LEXRADAR_SCHEDULED_REPEAT_CRM_ORIGIN')
            api = RepeatPreviewAPI(https_crm_url(origin) if origin else None)
            state = self.server.state_dir
            coupon_live = enabled and os.environ.get('LEXRADAR_SCHEDULED_COUPON_ENABLED') == '1'
            decision = scheduled_repeat_decision(
                api, state, state / OPERATOR_EVIDENCE, JOURNALS, email_id, slot, modified_at, enabled=enabled,
                coupon_writer=(lambda: DraftAPI(base_url=api.base_url)) if coupon_live else None,
            )
        except Exception as exc:
            self.log_error('Scheduled repeat check failed (%s)', type(exc).__name__)
            return self.respond_json(503, {'decision': 'HOLD'})
        if decision not in {'CLAIM', 'CANCEL'}:
            decision = 'HOLD'
        signature = hmac.new(key, b'response\n' + raw + b'\n' + decision.encode(), hashlib.sha256).hexdigest()
        return self.respond_json(200, {'decision': decision, 'signature': signature})

    def _do_POST(self):
        if urlsplit(self.path).path == '/industry-reviews':
            return self.industry_review_post()
        if urlsplit(self.path).path == '/collect/import':
            return self.import_csv_page()
        if urlsplit(self.path).path not in {'/crm/preview', '/followup/action', '/followup/tasks', '/followup/plan', '/holds/retry', '/mailing', '/mailing/refresh', '/mailing/repeat-control', '/analysis/repass', '/second-touch/group', '/second-touch/approve', '/second-touch/prepare', '/second-touch/simulate', '/second-touch/draft', '/autonomous/recover-inbound', '/autonomous/recheck-inbound'}:
            return super().do_POST()
        if not self.valid_local_request():
            self.reject_post(403, 'local_host_required', 'invalid_host')
            return
        reason = self.origin_rejection()
        if reason:
            self.reject_post(403, 'origin_rejected', reason)
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            crm_form = urlsplit(self.path).path in {'/crm/preview', '/second-touch/group'}
            if (not 0 < length <= (4_000_000 if crm_form else 16384) or self.headers.get('Transfer-Encoding')
                    or len(self.headers.get_all('Content-Length', [])) != 1
                    or self.headers.get('Content-Type', '').split(';')[0] != 'application/x-www-form-urlencoded'):
                raise ValueError('Invalid headers')
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError('Incomplete body')
            values = parse_qs(raw.decode('utf-8'), strict_parsing=True,
                              max_num_fields=40004 if crm_form else 220)
        except (ValueError, UnicodeError):
            self.reject_post(400, 'invalid_form', 'invalid_body_or_headers')
            return
        token = getattr(self.server, 'csrf_token', '')
        if (not token or len(values.get('csrf', [])) != 1
                or not hmac.compare_digest(values['csrf'][0].encode('utf-8'), token.encode('utf-8'))
                or (urlsplit(self.path).path in {'/followup/action', '/followup/tasks'} and values.get('confirm') != ['yes'])):
            self.reject_post(403, 'confirmation_required', 'csrf_or_confirmation_invalid')
            return
        if urlsplit(self.path).path == '/mailing/refresh':
            from control_mailing_view import request_refresh
            return self.respond_json(200, {'accepted': request_refresh(self.server)})
        if urlsplit(self.path).path == '/second-touch/group':
            return self.contact_batch_post(values)
        if urlsplit(self.path).path == '/mailing/repeat-control':
            from control_second_touch import set_repeat_enabled

            action = values.get('enabled')
            if set(values) != {'csrf', 'enabled'} or action not in (['yes'], ['no']):
                return self.html('<h1>Выберите режим повторных касаний</h1>', 400)
            if getattr(self.server, 'crm_repeat_state', None):
                return self.html('<h1>Предпросмотр доступен только для чтения</h1>', 405)
            try:
                set_repeat_enabled(self.server.state_dir, action == ['yes'])
            except OSError:
                return self.html('<h1>Настройка не сохранена</h1><p>Повторите после завершения сверки.</p>', 409)
            return self.redirect_crm_batch('/')
        if urlsplit(self.path).path == '/autonomous/recheck-inbound':
            recheck = getattr(self.server, 'inbound_recheck', None)
            if set(values) != {'csrf'} or recheck is None:
                return self.html('<h1>Почтовая сверка недоступна</h1>', 409)
            recheck.request()
            return self.redirect_crm_batch('/autonomous')
        if urlsplit(self.path).path == '/autonomous/recover-inbound':
            from control_inbound import RECOVERY_FIELDS, RecoveryChanged, confirm_recovery
            from src.lexradar.contact_reservation import Blocked

            operator = values.get('operator', [''])[0].strip()
            if (set(values) != {'csrf', 'version', 'operator', 'confirm'}
                    or any(len(value) != 1 for value in values.values())
                    or values['confirm'] != ['yes'] or not 1 <= len(operator) <= 120):
                return self.html('<h1>Требуется подтверждение владельца</h1>', 400)
            try:
                version = json.loads(values['version'][0])
                if (not isinstance(version, dict) or version.keys() != RECOVERY_FIELDS.keys()
                        or any(not isinstance(value, list) or len(value) != 2
                               or not isinstance(value[0], str) or not re.fullmatch(r'[0-9a-f]{64}', value[0])
                               or not isinstance(value[1], str) or len(value[1]) > 500
                               for value in version.values())):
                    raise ValueError('invalid recovery version')
            except ValueError:
                return self.html('<h1>Откройте актуальную форму восстановления</h1>'
                                 + link('/autonomous', 'Открыть почтовую сверку'), 400)
            try:
                recheck = getattr(self.server, 'inbound_recheck', None)
                if recheck is None or recheck.progress == ('failed', None):
                    raise Blocked('inbound_recovery_snapshot_changed_or_unverified')
                confirm_recovery(self.server.state_dir, version, operator)
            except RecoveryChanged as exc:
                notice = ('<p role="alert">После открытия формы изменились данные сверки. '
                          'Проверьте текущий результат и подтвердите восстановление заново.</p><ul>'
                          + ''.join('<li>' + esc(field) + '</li>' for field in exc.fields) + '</ul>')
                return self.autonomous_page(notice=notice, operator=operator, http_status=409)
            except Blocked as exc:
                message = ('Срок подтверждения истёк. Используйте актуальную форму или запросите свежую сверку.'
                           if str(exc) == 'inbound_recovery_snapshot_expired'
                           else 'Сейчас нет подтверждаемой контрольной точки. Проверьте текущий статус сверки.')
                return self.autonomous_page(notice='<p role="alert">' + esc(message) + '</p>',
                                            operator=operator, http_status=409)
            except (OSError, ValueError, TypeError, KeyError):
                return self.autonomous_page(
                    notice='<p role="alert">Не удалось прочитать или сохранить контрольную точку.</p>',
                    operator=operator, http_status=409)
            if recheck := getattr(self.server, 'inbound_recheck', None):
                recheck.request()
            return self.redirect_crm_batch('/autonomous')
        if urlsplit(self.path).path in {'/second-touch/prepare', '/second-touch/simulate', '/second-touch/draft'}:
            action = urlsplit(self.path).path.rsplit('/', 1)[-1]
            prepare = action == 'prepare'
            eid, preview = (values.get(key, [''])[0] for key in ('email_id', 'preview'))
            scope = values.get('scope', ['local'])[0]
            fields = {'csrf', 'email_id'} | ({'preview'} if not prepare else set())
            if (not fields <= values.keys() <= fields | ({'scope', 'return'} if prepare else {'scope'})
                    or any(len(value) != 1 for value in values.values())
                    or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', eid)
                    or scope not in {'local', 'crm'}
                    or values.get('return', ['technical'])[0] not in {'technical', 'admission'}
                    or not prepare and not re.fullmatch(r'[0-9a-f]{64}', preview)):
                return self.html('<h1>Предпросмотр недоступен</h1>', 400)
            if action == 'draft':
                return self.second_touch_draft_post(eid, preview, scope == 'crm')
            return self.second_touch_technical(eid, crm_only=scope == 'crm',
                                               prepare=prepare, simulate=None if prepare else preview,
                                               admission=values.get('return') == ['admission'])
        if urlsplit(self.path).path == '/second-touch/approve':
            from control_second_touch import approve_from_ui
            from src.lexradar.contact_reservation import Blocked

            eid, version, action = (values.get(key, [''])[0] for key in ('email_id', 'content', 'action'))
            fields = {
                'render': set(),
                'reject': {'operator', 'reason', 'pdf_hash'},
                'contact': {'operator', 'source', 'permission', 'recipient_source', 'confirm', 'stops'},
                'contact_evidence': {'operator', 'source', 'permission', 'recipient_source', 'confirm'},
            }
            if (action not in fields or set(values) != fields[action] | {'csrf', 'email_id', 'content', 'action'}
                    or any(len(value) != 1 for value in values.values())
                    or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', eid)
                    or not re.fullmatch(r'[0-9a-f]{64}', version)
                    or ('pdf_hash' in values and not re.fullmatch(r'[0-9a-f]{64}', values['pdf_hash'][0]))
                    or any(values.get(key, ['yes']) != ['yes'] for key in ('confirm', 'stops'))):
                return self.html('<h1>Проверьте поля подтверждения</h1>', 400)
            inputs = {key: values[key][0].strip() for key in fields[action] - {'confirm', 'stops'}}
            if any(not 1 <= len(value) <= (120 if key == 'operator' else 500)
                   for key, value in inputs.items()):
                return self.html('<h1>Укажите проверяемые основания и имя проверяющего</h1>', 400)
            location = '/second-touch/candidate/' + eid
            try:
                approve_from_ui(self.server.state_dir, eid, version, inputs.pop('operator', ''),
                                inputs.pop('source', ''), action=action, **inputs)
            except (Blocked, OSError, ValueError, TypeError, KeyError) as exc:
                reason = str(exc) if isinstance(exc, Blocked) else 'individual_review_unconfirmed'
                return self.html('<h1>HOLD</h1><p>' + esc(self.second_touch_reason(reason)) + '</p>'
                                 + link(location, 'Вернуться к организации'), 409)
            return self.redirect_crm_batch(location + '?saved=' + action)
        if urlsplit(self.path).path == '/followup/plan':
            from daily_call_plan import DailyPlan, build_plan, espo
            try:
                if (set(values) - {'csrf', 'confirm', 'action', 'day', 'plan_token'}
                        or any(len(v) != 1 for v in values.values())
                        or values.get('action', [''])[0] not in {'generate', 'approve', 'refresh', 'transfer'}):
                    raise ValueError('Некорректное действие плана')
                action = values['action'][0]
                store = DailyPlan(self.server.state_dir)
                store.action(action, values.get('day', [''])[0], values.get('plan_token', [''])[0],
                    build=lambda: build_plan(espo.API(), self.server.parser_dir, self.server.state_dir,
                                            self.server.followup.journals),
                    api=espo.API() if action == 'transfer' else None)
            except (espo.Hold, OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError) as exc:
                message = str(exc) if isinstance(exc, ValueError) else 'Чтение CRM или хранилища не подтверждено; данные сохранены, повтор PUT автоматически не выполняется.'
                self.html('<h1>План не изменён или требует сверки</h1><p>' + esc(message) + '</p>'
                          + link('/followup', 'Вернуться в Контроль КП'), 400)
                return
            self.send_response(303)
            self.send_header('Location', '/followup#daily-call-plan')
            self.write_response(b'', 'text/plain')
            return
        if urlsplit(self.path).path == '/followup/tasks':
            try:
                eids = values.get('email_id', [])
                if (set(values) - {'csrf', 'confirm', 'email_id'} or not 1 <= len(eids) <= 10
                        or len(set(eids)) != len(eids) or any(not ID.fullmatch(eid) for eid in eids)):
                    raise ValueError('Выберите от 1 до 10 организаций в разделе «Контроль КП».')
                rows, warnings = self.server.followup.queue()
                available = {r['email_id'] for r in rows if call_available(r)}
                if not set(eids) <= available:
                    raise ValueError('Выбор устарел или срок контроля не наступил; обновите список.')
                from followup_tasks import run
                results = run(self.server.state_dir, self.server.mailing.legacy, eids, apply=True)
                content = '<h1>Результат создания задач CRM</h1><ul>'
                names = {r['email_id']: r['name'] for r in rows}
                for result in results:
                    content += '<li>' + esc(names.get(result['email_id'], result['email_id'])) + ': ' + esc(result['status'])
                    if result.get('error'):
                        content += ' · ' + esc(result['error'])
                    content += '</li>'
                self.html(content + '</ul><p>' + link('/followup', 'Вернуться в Контроль КП') + '</p>')
            except (OSError, ValueError, KeyError, sqlite3.Error):
                self.html('<h1>Задачи не подтверждены</h1><p>Проверьте выбор (1–10 организаций), доступность журнала и блокировок. При сохранённом намерении POST повтор запрещён.</p>' + link('/followup', 'Вернуться в Контроль КП'), 400)
            return
        if urlsplit(self.path).path == '/mailing':
            try:
                if (set(values) - {'csrf', 'interval_minutes', 'weekdays', 'start_time', 'end_time', 'timezone'}
                        or any(len(values.get(k, [])) != 1 for k in
                               ('interval_minutes', 'start_time', 'end_time', 'timezone'))):
                    raise ValueError('Некорректная форма расписания.')
                settings = validate_settings(dict(
                    interval_minutes=int(values['interval_minutes'][0]),
                    weekdays=[int(day) for day in values.get('weekdays', [])],
                    start_time=values['start_time'][0], end_time=values['end_time'][0],
                    timezone=values['timezone'][0]))
                self.server.mailing.save_settings(settings)
            except ValueError:
                self.mailing_page('Укажите целый интервал 5–120 минут, хотя бы один день и время HH:MM: начало раньше окончания. Часовой пояс — Europe/Moscow.', 400)
                return
            except OSError:
                self.mailing_page('Не удалось сохранить расписание: локальное хранилище недоступно.', 503)
                return
            self.mailing_page('Расписание сохранено. Оно применяется только к будущим назначениям.')
            return
        if urlsplit(self.path).path == '/analysis/repass':
            return self.start_repass(values)
        if urlsplit(self.path).path == '/holds/retry':
            self.retry_holds(values)
            return
        if urlsplit(self.path).path == '/followup/action':
            eid = values.get('email_id', [''])[0]
            followup_back = ('/followup?' + urlencode({'email': eid}) + '#followup-detail'
                             if ID.fullmatch(eid) else '/followup')
            try:
                allowed = {'csrf', 'confirm', 'email_id', 'status', 'due', 'comment', 'revision'}
                if set(values) - allowed or any(len(v) != 1 for v in values.values()):
                    raise ValueError('Некорректная форма.')
                self.server.followup.update(*(values.get(k, [''])[0] for k in
                    ('email_id', 'status', 'due', 'comment', 'revision')))
            except ValueError as exc:
                self.html('<h1>Результат не сохранён</h1><p>' + esc(exc) + '</p><p>'
                          + link(followup_back, 'Вернуться к выбранной записи') + '</p>', 400)
                return
            except (OSError, sqlite3.Error, TypeError, KeyError):
                self.html('<h1>Результат не сохранён</h1><p>Локальное хранилище недоступно. '
                          'Прежние данные не сброшены; обновите очередь перед повтором.</p><p>'
                          + link(followup_back, 'Вернуться к выбранной записи') + '</p>', 503)
                return
            self.send_response(303)
            self.send_header('Location', '/followup?' + urlencode({
                'email': values['email_id'][0], 'saved': int(values['revision'][0]) + 1}) + '#followup-detail')
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        if values.get('stage') == ['preview']:
            if set(values) - {'csrf', 'stage', 'lead', 'mailing'}:
                self.reject_post(400, 'invalid_form', 'invalid_preview_fields')
                return
            self.crm_selection_preview(values)
            return
        if values.get('stage', ['account']) not in (['account'], ['draft'], ['draft_batch']):
            self.reject_post(400, 'invalid_form', 'invalid_stage')
            return
        selected = set(values.get('lead', []))
        with self.crm_batch_lock:
            return self.start_crm_batch(values, selected)

    crm_batch_lock = threading.Lock()

    def start_crm_batch(self, values, selected):
        jobs = getattr(self.server, 'crm_batches', {})
        for job_id, job in jobs.items():
            if not job['finished']:
                url = '/crm/batch/' + job_id
                if selected != job['selected']:
                    return self.html('<h1>Передача уже идёт</h1><p>' + link(url, 'Открыть прогресс') + '</p>', 409)
                return self.redirect_crm_batch(url)

        data = self.workflow()[0]
        try:
            availability = self.crm_availability(data)
            if availability.get('mailing_busy'):
                return self.html('<h1>Очередь CRM обновляется</h1><p>Дождитесь завершения сверки и повторите подтверждение.</p>'
                                 + link('/proposals', 'Вернуться к готовым предложениям'), 409)
            networks = availability['networks']
            retry = availability.get('retry', {})
            eligible = set(availability['remaining']) | retry.keys()
            completed = selected & availability.get('completed', set())
        except (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error):
            networks, retry, eligible, completed = {}, {}, set(), set()
        pending = selected - completed
        available = pending & eligible
        offers = [o for o in data['offers'] if o['lead']['id'] in available]
        back = '<p>' + link('/proposals', '← Вернуться к выбору готовых предложений') + '</p>'
        if not selected or len(offers) != len(pending) or any(
                not (o['lead'].get('email') or o['lead'].get('phone') or o['saved']['contacts']) for o in offers):
            return self.html('<h1>Подтверждение отклонено</h1><p>Проверьте выбор. Для части КП может требоваться ручная сверка.</p>' + back, 400)
        mailing = set(values.get('mailing', [])) & pending
        job_id = secrets.token_hex(16)
        job = dict(id=job_id, started=job_time(), selected=selected, total=len(offers), skipped=len(completed), articles=[],
                   current='', finished=False, failed=False)
        self.server.crm_batches = {**dict(list(jobs.items())[-9:]), job_id: job}
        drafts = values.get('stage') in (['draft_batch'], ['draft'])
        threading.Thread(target=self.run_crm_batch, args=(job, offers, networks, retry, mailing, drafts),
                         daemon=True).start()
        return self.redirect_crm_batch('/crm/batch/' + job_id)

    def redirect_crm_batch(self, url):
        self.send_response(303)
        self.send_header('Location', url)
        self.write_response(b'', 'text/plain')

    @staticmethod
    def crm_batch_reason(error):
        http_error = re.match(r'CRM HTTP (\d{3}):', error)
        if http_error:
            return f'CRM вернула ошибку HTTP {http_error[1]}. Сверьте операцию в полном протоколе.'
        reasons = (
            (('CRM connection failed', 'CRM invalid JSON', 'API redirect refused'),
             'Не удалось получить корректный ответ от CRM. Сверьте результат операции перед повтором.'),
            (('ESPO_API_KEY',), 'Отсутствует ключ доступа к CRM.'),
            (('CRM readiness', 'Invalid saved CRM readiness', 'Saved identity evidence', 'Saved page',
              'Saved document', 'Dossier', 'Reviewed document', 'Invalid saved'),
             'Проверьте сохранённые материалы и данные организации.'),
            (('Ambiguous Account', 'Account identity conflict', 'Account binding', 'Saved Account',
              'Draft Account binding', 'Network representative', 'DUPLICATE_NETWORK'),
             'Требуется сверить организацию или представителя сети с карточками в CRM.'),
            (('Existing Account Email', 'Existing human-readable Email', 'Legacy draft attempt',
              'Previous draft failure', 'Uncertain', 'Ambiguous recovery'),
             'Проверьте, какие записи и вложения уже есть в CRM, перед повторной передачей.'),
            (('Existing documents', 'Incomplete Account documents'), 'Сверьте существующие документы организации в CRM.'),
            (('PDF', 'Invalid PDF', 'Document', 'Uploaded PDF', 'Email PDF', 'Saved Email Attachment',
              'Email attachment'), 'Проверьте PDF, его связь с организацией и вложение черновика.'),
            (('Missing ', 'Invalid website', 'Invalid single email', 'Confirmed email changed'),
             'Проверьте обязательные данные организации, сайт и адрес получателя.'),
            (('Manifest changed', 'Stable ID', 'Clinic display name changed'),
             'Данные КП отличаются от сохранённой передачи. Требуется сверка журнала.'),
            (('Personalized subject', 'Approved subject'), 'Тема письма превышает допустимую длину.'),
            (('Template', 'Fill template', 'Resume saved presentation'), 'Проверьте шаблон письма и состояние сохранённого обновления.'),
            (('Email Draft', 'Email scheduled', 'CRM verification', 'Saved CRM record', 'Account contact'),
             'Данные в CRM не прошли проверку. Сверьте сохранённые записи.'),
            (('Local/API failure',), 'Ошибка чтения данных или запроса к CRM. Сверьте журнал перед повтором.'),
        )
        return next((reason for prefixes, reason in reasons if error.startswith(prefixes)),
                    'Подготовка остановлена. Техническая причина указана в полном протоколе.')

    def crm_batch_page(self, job_id):
        job = getattr(self.server, 'crm_batches', {}).get(job_id)
        if job is None and (jobs := getattr(self.server, 'jobs', None)):
            saved = jobs.get(job_id)
            if saved and saved['kind'] == 'crm-batch':
                job = json.loads(saved['result'])
        if job is None:
            return self.html('<h1>Экран партии недоступен</h1><p>'
                             + link('/proposals', 'Открыть журнал готовых КП') + '</p>', 404)
        finished = job['finished']
        articles = list(job['articles'])
        counts = Counter(status for status, _, _, _ in articles)
        total = job['total']
        percent = len(articles) * 100 // total if total else 100
        label = 'Прервано' if job['failed'] else 'Завершено' if finished else 'Подготовка'
        if not finished:
            self.refresh_seconds = 2
        content = (f'<h1>{"Итоги передачи КП в CRM" if finished else "Подготовка CRM"}</h1>'
                   f'<p role="status">{label}. Всего обработано {len(articles)} из {total}. '
                   f'Успешно: {counts["success"]} · HOLD: {counts["hold"]} · ERROR: {counts["error"]}. '
                   f'Ранее завершено: {job["skipped"]}.</p>')
        if not finished:
            content += (f'<progress aria-label="Выполнение подготовки CRM" max="100" value="{percent}"></progress>'
                        '<p>' + ('Сейчас: ' + esc(job['current']) if job['current'] else 'Подготовка к передаче…') + '</p>')
        if job['failed']:
            content += '<p>Завершённые операции сохранены в журнале. Доступные для продолжения КП показаны в списке.</p>'
        if finished:
            operations = Counter(operation for _, _, _, operations in articles for operation in operations)
            content += (f'<p>Создано организаций: {operations["Account"]} · Передано PDF: {operations["pdf"]} · '
                        f'Создано черновиков писем: {operations["Email"]} · Без черновика: {operations["no_draft"]}.</p>')
            problems = ''.join(detail for status, _, detail, _ in articles if status != 'success')
            if problems:
                content += '<h2>Требуют внимания</h2><ul>' + problems + '</ul>'
            content += '<details open><summary>Полный протокол передачи</summary>'
            content += ''.join(article for _, article, _, _ in articles) + '</details>'
        content += '<div class="grid"><form action="/proposals"><button>Вернуться к готовым предложениям</button></form>'
        if finished:
            content += '<form action="/mailing"><button>Перейти к рассылке</button></form>'
        self.html(content + '</div>')

    def run_crm_batch(self, job, offers, networks, retry, mailing, drafts):
        try:
            if offers:
                self.server.mailing.select({o['lead']['id'] for o in offers}, mailing)
                self.prepare_crm_offers(job, offers, networks, retry, mailing, drafts)
        except Exception as exc:
            job['failed'] = True
            self.log_error('CRM batch interrupted: %s', type(exc).__name__)
        finally:
            self.invalidate_workflow()
            try:
                jobs = self.server.jobs
                summary = {key: job[key] for key in ('articles', 'failed', 'total', 'skipped')}
                summary['finished'] = True
                with jobs.lock, jobs.db:
                    jobs.db.execute(
                        'INSERT INTO jobs(id,kind,status,created,started,ended,result) VALUES(?,?,?,?,?,?,?)',
                        (job['id'], 'crm-batch', 'failed' if job['failed'] else 'succeeded',
                         job['started'], job['started'], job_time(), json.dumps(summary, ensure_ascii=False)))
            except (AttributeError, sqlite3.Error):
                self.log_error('CRM batch protocol could not be saved')
            finally:
                job['finished'] = True

    @staticmethod
    def crm_offer_row(offer, email):
        from src.lexradar.crm_prepare import WEB_LETTER
        lead = offer['lead']
        return dict(id='web-account-' + lead['id'], company_name=lead['name'],
                    website=lead['websites'][0], pdf_path=offer['base'] + 'proposal.pdf',
                    pdf_sha256=offer['hashes']['pdf'], crm_readiness=offer.get('crm_readiness'),
                    letter_text=WEB_LETTER, email=email, recipient_verified=bool(email),
                    retry_contact_verified=any(contact.get('email', '').casefold() == email.casefold()
                                               and contact.get('sources')
                                               for contact in offer['saved']['contacts']))

    def verify_current_crm_offer(self, offer, row):
        from control_offers import current_offer, verified
        active = current_offer(self.server.jobs, target(row['website'])[1])
        if (not active or active['job_id'] != offer['job']['id']
                or json.loads(active['hashes']) != offer['hashes']
                or not verified(self.server.jobs, active)):
            raise ValueError('КП изменилось после выбора')

    def resume_crm_transfers(self):
        from src.lexradar import crm_prepare as crm
        with self.crm_batch_lock:
            if any(not job['finished'] for job in getattr(self.server, 'crm_batches', {}).values()):
                return
            state = self.crm_history()
            now = time.time()
            due = {key: retry for key, entry in state.items() if key.startswith('web-account-')
                   and not key.endswith(':draft') and (retry := entry.get('transfer_retry'))
                   and retry['at'] <= now}
            if not due:
                return
            with self.server.jobs.lock:
                data = self._workflow()[0]
            networks = self.network_selection(data, state)
            root = self.server.jobs.state_dir.resolve()
            journal = Path.home() / '.local/state/lexradar/crm-prepare.json'
            offers = {'web-account-' + offer['lead']['id']: offer for offer in data['offers']}
            for source, retry in due.items():
                row = {'id': source}
                if offer := offers.get(source):
                    network = networks[source]
                    email = network['email'] if network['status'] == 'REPRESENTATIVE' else ''
                    candidate = self.crm_offer_row(offer, email)
                    try:
                        self.verify_current_crm_offer(offer, candidate)
                    except ValueError:
                        pass
                    else:
                        row = candidate
                draft = retry['stage'] == 'draft'
                crm.run([row], root, journal, confirm=True, accounts_only=not draft,
                        prepare_drafts=draft, retry=retry)
                break

    def prepare_crm_offers(self, job, offers, networks, retry, mailing, drafts):
        from src.lexradar import crm_prepare
        from src.lexradar import espo_export as espo
        root = self.server.jobs.state_dir.resolve()
        journal = Path.home() / '.local/state/lexradar/crm-prepare.json'
        for offer in offers:
            lead = offer['lead']
            job['current'] = lead['name']
            operations = set()
            reason = ''
            try:
                row = self.crm_offer_row(offer, networks['web-account-' + lead['id']]['email'])
                for prepare_draft in ((True,) if drafts or retry.get(lead['id']) == 'draft' else (False, True)):
                    self.verify_current_crm_offer(offer, row)
                    result = crm_prepare.run([row], root, journal, confirm=True,
                                             accounts_only=not prepare_draft, prepare_drafts=prepare_draft,
                                             auto_continue=True)[0]
                    operations.update(result.get('created', ()))
                    if result.get('pdf_verified'):
                        operations.add('pdf')
                    if result['status'] == 'DOCUMENT_VERIFIED_NO_DRAFT':
                        operations.add('no_draft')
                    if result['status'] != 'ACCOUNT_VERIFIED':
                        break
                if result.get('status') == 'DRAFT_VERIFIED' and result.get('email_id'):
                    try:
                        self.server.mailing.enqueue(result, row)
                    except (OSError, ValueError, TypeError, KeyError):
                        result.setdefault('warnings', []).append('Очередь будет восстановлена из CRM-журнала; требуется сверка.')
                message = ('Account проверен: ' + result['account_id']
                           if result['status'] == 'ACCOUNT_VERIFIED' else
                           result['status'] + ': ' + '; '.join(e['error'] for e in result['errors']))
                if drafts:
                    message = result['status'] + ': ' + '; '.join(e['error'] for e in result['errors'])
                from control_jobs import log_text
                label = ('Временный HOLD CRM' if result.get('hold_kind') == 'temporary'
                         else crm_status(result['status']))
                message = label + '. ' + log_text(message.encode())
                details = ''.join('<p>' + label + ': ' + esc(result.get(key, '—')) + '</p>'
                                  for label, key in [('Account', 'account_id'), ('Document', 'document_id'), ('Email', 'email_id')])
                details += '<p>' + crm_entity_links(result) + '</p>'
                if result.get('status') == 'DRAFT_VERIFIED':
                    if lead['id'] not in mailing:
                        details += '<p>Исключено из автоматической рассылки. Account, PDF и Email Draft сохранены.</p>'
                    elif 'Очередь будет восстановлена из CRM-журнала; требуется сверка.' in result.get('warnings', []):
                        details += '<p role="status">Постановка сейчас не подтверждена; требуется сверка очереди. CRM-экспорт сохранён.</p>'
                    else:
                        details += '<p>Письмо передано в накопительную очередь; без отдельного разрешения — ожидает разрешения. Статус смотрите в блоке «Рассылка LexRadar» на главной.</p>'
                if result.get('reason'):
                    details += '<p>' + esc(log_text(result['reason'].encode())) + '</p>'
                if result.get('email_id'):
                    label = 'Открыть проверенный черновик' if result['status'] == 'DRAFT_VERIFIED' else 'Открыть Email для сверки (не подтверждён)'
                    details += link('http://192.168.233.105/#Email/view/' + result['email_id'], label)
                errors = [e['error'] for e in result['errors']]
                reason = ' '.join(self.crm_batch_reason(error) for error in errors)
                if errors == ['Local/API failure; inspect journal before retry']:
                    result['status'] = 'ERROR'
            except (espo.Hold, OSError, ValueError, KeyError, TypeError) as exc:
                result = {'status': 'ERROR'}
                details = ''
                message = 'Ошибка подготовки CRM; требуется сверка журнала перед повтором.'
                reason = ('КП изменилось после выбора. Выберите его заново.'
                          if str(exc) == 'КП изменилось после выбора' else message)
            status = result['status']
            outcome = ('success' if status in {'DRAFT_VERIFIED', 'DOCUMENT_VERIFIED_NO_DRAFT'}
                       else 'hold' if status.startswith('HOLD') or status == 'DUPLICATE_NETWORK' else 'error')
            article = '<article><h2>' + esc(lead['name']) + '</h2><p>' + esc(message) + '</p>' + details + '</article>'
            problem = (f'<li><strong>{esc(lead["name"])}</strong> · {outcome.upper()} · '
                       f'{esc(reason or crm_status(status))}</li>')
            job['articles'].append((outcome, article, problem, sorted(operations)))

    def proposal_file(self, path):
        parts = path.split('/')
        offer = next((o for o in self.workflow()[0]['offers'] if len(parts) == 4
                      and o['job']['id'] == parts[2] and parts[3] in {'pdf', 'html'}), None)
        try:
            if offer is None:
                raise ValueError('Unavailable proposal')
            raw = read_file(self.server.jobs.state_dir, offer['base'] + 'proposal.' + parts[3], 8_000_000)
            if parts[3] == 'pdf' and not raw.startswith(b'%PDF-'):
                raise ValueError('Invalid PDF')
        except (OSError, ValueError):
            self.respond_json(404, {'error': 'proposal_unavailable'})
            return
        # Serve saved HTML with the existing CSP; scripts and external resources stay blocked.
        self.respond(200, raw, 'application/pdf' if parts[3] == 'pdf' else 'text/html; charset=utf-8')

    def industry_reviews(self, *, home=False):
        store = Reviews(getattr(self.server, 'state_dir', STATE_DIR))
        heading = link('/industry-reviews', 'Отраслевые обзоры') if home else 'Отраслевые обзоры'
        tag = 'h2' if home else 'h1'
        content = f'<{tag}>{heading}</{tag}>'
        try:
            rows = store.list(archived=not home)
        except (OSError, sqlite3.Error):
            return content + '<p role="alert">Хранилище отраслевых обзоров недоступно.</p>'
        active = {row['industry']: row for row in rows if row['active']}
        day = today()
        for industry in INDUSTRIES:
            row = active.get(industry)
            deadline = review_due(date.fromisoformat(row['checked_on'])) if row else None
            left = (deadline - day).days if deadline else None
            if left is not None and left <= 7:
                color = '#fee2e2' if left < 0 else '#fef3c7'
                warning = 'Проверка просрочена' if left < 0 else 'Приближается срок проверки'
                content += (f'<p role="status" style="background:{color};color:#111;padding:.5rem">'
                            f'{industry} · {warning} · {deadline:%d.%m.%Y}</p>')
            if home:
                continue
            content += f'<article><h2>{industry}</h2>'
            if row:
                approved = date.fromisoformat(row['approved_on'])
                content += (f'<p>Версия {esc(row["version"])} · Утверждена {approved:%d.%m.%Y} · '
                            f'Следующая проверка {deadline:%d.%m.%Y} · APPROVED</p>'
                            f'<p>{self.industry_pdf_link(row)} · SHA-256 <code>{esc(row["sha256"])}</code></p>')
            else:
                status = 'Версия 1.0 · HOLD. ' if industry == 'MED' else ''
                content += f'<p>{status}Утверждённого PDF нет.</p>'
            if not getattr(self.server, 'maintenance', False):
                form = ('<form method="post" action="/industry-reviews" enctype="multipart/form-data">'
                        f'<input type="hidden" name="csrf" value="{esc(self.server.csrf_token)}">'
                        f'<input type="hidden" name="industry" value="{industry}">'
                        f'<input type="hidden" name="expected" value="{row["id"] if row else 0}">')
                if row:
                    content += form + '<button name="action" value="check">Подтвердить актуальность</button></form>'
                content += (form + '<label>Версия <input name="version" maxlength="40" required></label> '
                            '<label>Новая редакция <input type="file" name="pdf" accept="application/pdf,.pdf" required></label> '
                            '<label><input type="checkbox" name="confirm" value="yes" required> '
                            'Подтверждаю утверждение и публикацию PDF для третьего касания</label> '
                            '<button name="action" value="publish">Опубликовать редакцию</button></form>')
            archived = [item for item in rows if item['industry'] == industry and not item['active']]
            if archived:
                content += '<details><summary>Архив версий</summary><ul>'
                for item in archived:
                    content += (f'<li>{esc(item["version"])} · {esc(item["approved_on"])} · '
                                f'{self.industry_pdf_link(item)} · <code>{esc(item["sha256"])}</code></li>')
                content += '</ul></details>'
            content += '</article>'
        return content

    @staticmethod
    def industry_pdf_link(row):
        return link(f'/industry-reviews/{row["industry"]}/{row["id"]}.pdf', 'Открыть PDF')

    def industry_review_post(self):
        from email.parser import BytesParser
        from email.policy import default

        if not self.valid_local_request() or self.origin_rejection():
            return self.reject_post(403, 'local_host_required', 'invalid_origin_or_host')
        try:
            length = int(self.headers.get('Content-Length', '0'))
            kind = self.headers.get('Content-Type', '')
            if (not 0 < length <= MAX_PDF + 16384 or self.headers.get('Transfer-Encoding')
                    or len(self.headers.get_all('Content-Length', [])) != 1
                    or not kind.startswith('multipart/form-data;') or '\r' in kind or '\n' in kind):
                raise ValueError('Недопустимый формат или размер загрузки.')
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError('Загрузка не завершена.')
            message = BytesParser(policy=default).parsebytes(
                b'Content-Type: ' + kind.encode('ascii') + b'\r\nMIME-Version: 1.0\r\n\r\n' + raw)
            parts = list(message.iter_parts())
            fields = {p.get_param('name', header='content-disposition'): p.get_payload(decode=True) for p in parts}
            if (message.defects or len(fields) != len(parts)
                    or any(p.defects or p.is_multipart() or p['Content-Transfer-Encoding'] for p in parts)
                    or any(value is None for value in fields.values())):
                raise ValueError('Некорректная форма загрузки.')
            if not hmac.compare_digest(fields.get('csrf') or b'', self.server.csrf_token.encode()):
                return self.reject_post(403, 'csrf_invalid', 'industry_review_csrf_invalid')
            base = {'csrf', 'industry', 'expected', 'action'}
            action = fields.get('action')
            if action == b'publish' and fields.keys() == base | {'version', 'pdf', 'confirm'} and fields['confirm'] == b'yes':
                version, pdf = fields['version'].decode().strip(), fields['pdf']
            elif action == b'check' and fields.keys() == base:
                version, pdf = None, None
            else:
                raise ValueError('Для публикации требуется явное подтверждение.')
            if not re.fullmatch(rb'[0-9]{1,18}', fields['expected']):
                raise ValueError('Некорректный номер редакции.')
            Reviews(self.server.state_dir).update(fields['industry'].decode(),
                                                  int(fields['expected']), version=version, pdf=pdf)
        except (ValueError, OSError, sqlite3.Error) as exc:
            reason = str(exc) if type(exc) is ValueError else 'Не удалось сохранить отраслевой обзор.'
            return self.html('<h1>Обзор не сохранён</h1><p role="alert">' + esc(reason)
                             + '</p>' + link('/industry-reviews', 'К отраслевым обзорам'), 400)
        self.send_response(303)
        self.send_header('Location', '/industry-reviews')
        self.write_response(b'', 'text/plain')

    def home(self):
        self.refresh_seconds = None
        data, history, counts = self.workflow()
        summary, _ = analysis_summary(data['leads'], history, {domain(r['target']) for r in data.get('reports', []) if r['kind'] == 'audit'})
        crm_remaining = transferred = sent = temporary = blocking = '—'
        recent_crm_failures = 0
        crm_description = 'История CRM недоступна; показатели требуют сверки.'
        try:
            availability = self.crm_availability(data)
            crm_remaining = len(availability['remaining'])
            transferred, sent = availability['transferred'], availability['sent']
            holds = availability.get('holds', {})
            temporary, blocking = holds.get('temporary', 0), holds.get('blocking', 0)
            recent_crm_failures = availability.get('recent_crm_failures', 0)
            crm_description = ('По локальным журналам и последним сохранённым наблюдениям CRM. '
                               'Передано — зафиксирован Account, Document или Email; это не обязательно завершённый Draft. '
                               'Отправлено — сохранённый Sent, не подтверждение доставки. '
                               'Отсутствие локальной записи не доказывает отсутствие организации в CRM; '
                               'внешняя история может быть неполной. Перед записью действуют штатные проверки CRM.')
        except (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error):
            pass
        content = '<h1>От организаций к готовым предложениям</h1><p class="lead">Пройдите четыре шага. После CRM-экспорта письма попадают в очередь; отправка требует отдельного разрешения.</p><p>Показатели по всей доступной базе, включая исторический импорт; организации объединены по домену. Это не итоги последнего запуска.</p>'
        mailing = getattr(self.server, 'mailing', None)
        if mailing:
            content += '<div id="mail-health">' + mailing.health_html() + '</div>'
        content += '<div class="grid">'
        for label, description, url, enabled in (
            ('1. Собрать организации', 'Организаций в базе', '/collect', True),
            ('2. Проверить сайты', 'Ожидают проверки', '/analysis', counts['usable'] > 0),
            ('3. Готовые предложения', 'Ожидают передачи в CRM', '/proposals', isinstance(crm_remaining, int) and crm_remaining > 0),
            ('4. Передать в CRM', 'Готовы к передаче', '/crm', isinstance(crm_remaining, int) and crm_remaining > 0),
        ):
            number = {
                '/collect': summary['unique'],
                '/analysis': summary['available'],
                '/proposals': crm_remaining,
                '/crm': crm_remaining,
            }[url]
            content += (
                '<article><h2>' + label + '</h2>'
                '<strong class="metric">' + str(number) + '</strong>'
                '<p>' + description + '</p>'
            )
            content += (
                '<a class="cta" href="' + ('/proposals?select=remaining' if url == '/crm' else url) + '">' + label + '</a>'
                if enabled else
                '<button disabled>' + label + '</button>'
            )
            content += '</article>'
        content += '</div><div class="grid">'
        for label, value in (('Всего подготовлено КП', counts['READY']),
                             ('Передано в CRM', transferred), ('Отправлено клиентам', sent),
                             ('CRM · Временные HOLD', temporary), ('CRM · Блокирующие HOLD', blocking)):
            content += '<article><h2>' + label + '</h2><strong class="metric">' + str(value) + '</strong></article>'
        content += '</div><p>Всего подготовлено — актуальные сохранённые КП по доменам. ' + link('/proposals?view=history', 'Все подготовленные КП / история') + '</p><p>' + crm_description + '</p>'
        if recent_crm_failures >= 3:
            content += (f'<p role="alert">Возможен массовый технический сбой CRM. '
                        f'За последние 15 минут приостановлено передач КП: {recent_crm_failures}.</p>')
        content += self.industry_reviews(home=True)
        followup = getattr(self.server, 'followup', None)
        if followup and not getattr(self.server, 'maintenance', False):
            content += followup.summary_html()
        if mailing:
            content += self.touch_summary()
            content += mailing.summary_html()
            self.home_nonce = secrets.token_urlsafe(24)
            content += '''<script nonce="''' + self.home_nonce + '''">
(() => {
  const card = document.getElementById('mailing-summary');
  async function refresh() {
    try {
      const response = await fetch('/mailing/summary.json', {cache: 'no-store', signal: AbortSignal.timeout(10000)});
      if (!response.ok) throw new Error('summary unavailable');
      const data = await response.json();
      document.getElementById('mail-health').innerHTML = data.mail_health;
      card.querySelectorAll('[data-mailing]').forEach(node => {
        node.textContent = data[node.dataset.mailing];
        if (node.dataset.mailing === 'reserve') node.style.color = data.reserve_color;
      });
    } catch (_) {
      card.querySelector('[data-mailing="freshness"]').textContent = 'Данные устарели: обновление недоступно. Показаны прежние значения.';
    } finally {
      setTimeout(refresh, 30000);
    }
  }
  setTimeout(refresh, 30000);
})();
</script>'''
        jobs = getattr(self.server, 'jobs', None)
        if jobs:
            for row in jobs.list():
                if row['kind'] in {'parser-v3', 'analysis-batch'} and row['status'] in {'queued', 'running'}:
                    content += '<p role="status">Выполняется: ' + link('/jobs/' + row['id'], 'Сбор организаций' if row['kind'] == 'parser-v3' else 'Прогресс проверки сайтов') + '</p>'
        if data.get('warnings'):
            content += '<p role="status">Часть файлов не загружена; показатели неполные. Подробности в служебном разделе.</p>'
        try:
            self.html(content + '<p><a href="/service">Служебное</a></p>')
        finally:
            self.home_nonce = None

    def touch_summary(self):
        from control_mail_health import read, timestamp
        from control_sales_dry_run import MAX_AGE
        from control_second_touch import CRM_REPORT, SCHEDULE_REPORT, repeat_enabled

        state = self.server.state_dir
        report = read(state / CRM_REPORT)
        schedule = read(state / SCHEDULE_REPORT)
        checked = timestamp(report.get('checked_at'))
        now = datetime.now(timezone.utc)
        fresh = (checked is not None and timedelta(0) <= now - checked <= MAX_AGE
                 and not report.get('refresh_failed'))
        if schedule.get('checked_at') != report.get('checked_at'):
            schedule = {}
        plans = schedule.get('assignments', {})
        preparing = {item['email_id'] for item in schedule.get('actions', [])
                     if item['action'] == 'prepare_materials'}
        first = read(state / 'mailing.json')
        counts = [Counter(), Counter(), Counter()]
        for item in first.values():
            status = item.get('status')
            if status == 'QUEUED':
                status = 'WAIT'
            counts[0][status if status in {'READY', 'SCHEDULED', 'SENT', 'WAIT'} else 'HOLD'] += 1
        if fresh:
            from control_mailing_view import current_basis, OPERATOR_APPROVALS
            packages = {p['email_id']: p for p in report.get('technical_admission', [])}
            approvals = read(state / OPERATOR_APPROVALS)
            for row in report.get('rows', []):
                last = row['last_sent']
                if last >= 2:
                    counts[1]['SENT'] += 1
                if last == 3:
                    counts[2]['SENT'] += 1
                if last not in (1, 2):
                    continue
                eid = row['email_id']
                stage = 'legal_red_team' if last == 1 else 'final_offer'
                plan = plans.get(f'{eid}:{stage}', {})
                if row['business_state'] == 'STOP' or row.get('schedule_blocker'):
                    status = 'HOLD'
                elif row.get('crm_send_at'):
                    status = 'SCHEDULED'
                elif eid in preparing or row['status'] == 'WAIT' or row['reason'] == 'before_five_calendar_days':
                    status = 'WAIT'
                elif row['status'] == 'READY' and (not report.get('primary_scope_verified')
                                                   or not self.repeat_preview_current(row, now)
                                                   or not current_basis(row, packages.get(eid), approvals, now)):
                    status = 'HOLD'
                else:
                    status = row['status']
                counts[last][status if status in {'WAIT', 'READY', 'SCHEDULED'} else 'HOLD'] += 1
                if status == 'READY' and plan.get('status') == 'PLAN' and plan.get('execution') == 'SIMULATED':
                    slot = timestamp(plan.get('slot'))
                    if slot and slot > now:
                        counts[last]['SIMULATED'] += 1

        enabled = repeat_enabled(state)
        status = 'Разрешены оператором' if enabled else 'Выключены оператором'
        content = f'<section><h2>Касания</h2><p>Автоматические повторные касания · {status}</p>'
        content += '<p>Фоновый планировщик работает в симуляции. Для выпуска нужен настроенный AUTO-SENDER-03.</p>'
        if not getattr(self.server, 'maintenance', False) and not getattr(self.server, 'crm_repeat_state', None):
            value, label = ('no', 'Выключить повторы') if enabled else ('yes', 'Разрешить повторы')
            content += ('<form method="post" action="/mailing/repeat-control">'
                        f'<input type="hidden" name="csrf" value="{esc(self.server.csrf_token)}">'
                        f'<button name="enabled" value="{value}">{label}</button></form>')
        content += ('<p>Первое касание по локальной очереди. Повторные касания учитываются после отправки предыдущего.</p>'
                    '<table><thead><tr><th>Касание</th><th>Ожидают подготовки</th><th>Готовы</th>'
                    '<th>Запланированы в CRM</th><th>Отправлены</th><th>Заблокированы</th>'
                    '<th>Слоты в симуляции</th></tr></thead><tbody>')
        for index, label in enumerate(('Первое', 'Второе', 'Третье')):
            content += f'<tr><th scope="row">{label}</th>'
            for status in ('WAIT', 'READY', 'SCHEDULED', 'SENT', 'HOLD', 'SIMULATED'):
                available = (bool(first) and status != 'SIMULATED') if index == 0 else fresh
                value = counts[index][status] if available else '—'
                content += f'<td>{value}</td>'
            content += '</tr>'
        content += '</tbody></table>'
        if not fresh:
            content += '<p>Нет свежей сверки повторных касаний.</p>'
        return content + '<p>' + link('/mailing?touch=2', 'Организации и материалы') + '</p></section>'

    @staticmethod
    def repeat_preview_current(row, now):
        from control_mail_health import timestamp

        until = timestamp(row.get('evidence_valid_until'))
        return until is not None and now <= until

    def contact_batch_post(self, values):
        from control_second_touch import Blocked, Hold, selected_contacts

        fields = {'operator', 'source', 'permission', 'recipient_source', 'until'}
        if (set(values) - fields - {'csrf', 'selected', 'confirm', 'stops', 'action'}
                or any(len(v) != 1 for k, v in values.items() if k != 'selected')
                or values.get('action') not in (['save'], ['check'], ['review'])):
            return self.html('<p>Неверная форма</p>', 400)
        try:
            result = selected_contacts(
                self.server.state_dir, values.get('selected', []), check=values['action'] == ['check'],
                review=values['action'] == ['review'], confirmed=values.get('confirm') == ['yes'],
                stops=values.get('stops') == ['yes'],
                **{k: values.get(k, [''])[0].strip() for k in fields})
        except BlockingIOError:
            return self.html('<p>Идёт сверка. Повторите после завершения.</p>', 409)
        except (Blocked, Hold, ValueError, OSError, TypeError, KeyError, sqlite3.Error):
            return self.html('<p>Проверьте выбор, все поля, срок с часовым поясом и доступность CRM.</p>', 400)
        from control_mail_health import read
        from control_second_touch import CRM_REPORT

        labels = {row['email_id']: row.get('organization') or (row.get('recipient') or '').partition('@')[2] or 'Карточка'
                  for row in read(self.server.state_dir / CRM_REPORT).get('rows', ())}
        rows = ''
        for eid, status in result.items():
            parts = status.split(' · ')
            title = {'READY': 'Готово', 'STOP': 'Остановлено', 'HOLD': 'Требуется проверка'}.get(parts[0], parts[0])
            details = [self.second_touch_reason(part) if re.search('[a-zA-Z_]', part) else part
                       for part in parts[1:]]
            rows += ('<li>' + link('/mailing/repeats/candidate/' + eid, labels.get(eid, 'Карточка'))
                     + ' · ' + esc(' · '.join([title, *details])) + '</li>')
        selection = ''.join(f'<input type="hidden" name="selected" value="{esc(item)}">'
                            for item in values['selected'])
        check = ('<form method="post" action="/second-touch/group">'
                 + f'<input type="hidden" name="csrf" value="{esc(self.server.csrf_token)}">'
                 + selection + '<button name="action" value="check">Проверить допуск этой группы</button></form>')
        return self.html(f'<h1>Второе касание · {len(result)}</h1>{check}<ul>{rows}</ul>'
                         + link('/mailing/repeats#contacts', 'К выбору организаций'))

    @staticmethod
    def basis_fields(*, moscow=False):
        expiry = ('Действует до (необязательно, МСК) <input name="until" type="datetime-local">' if moscow else
                  'Действует до (необязательно, ISO 8601 с зоной) <input name="until" placeholder="2027-01-01T00:00:00+03:00">')
        return f'''<label>Оператор <input required name="operator" maxlength="120"></label>
                <label>Основание <input required name="permission" maxlength="500"></label>
                <label>Источник <input required name="source" maxlength="500"></label>
                <label>Источник актуальности адресов <input required name="recipient_source" maxlength="500"></label>
                <label>{expiry}</label>
                <label><input type="checkbox" required name="stops" value="yes">Проверил отсутствие переговоров,
                договора, отзыва, запрета, паузы, нового адреса и дублей организации, сети и получателя у каждого.</label>
                <button name="action" value="review" formnovalidate>Обновить только проверку стоп-факторов</button>
                <label><input type="checkbox" required name="confirm" value="yes">Подтверждаю список и применимость
                основания и источников к каждой выбранной организации только для второго касания.</label>
                <button name="action" value="save">Записать основания</button>'''

    def contact_batch_form(self, report, now):
        from control_mail_health import timestamp
        from control_sales_dry_run import MAX_AGE
        from src.lexradar.contact_admission import MOSCOW
        from control_second_touch import (Blocked, OPERATOR_APPROVALS, contact_binding, contact_candidates,
                                          load_reconciliation_bundle, second_touch_contact_evidence)

        state = self.server.state_dir
        saved = load_reconciliation_bundle(state / OPERATOR_APPROVALS, optional=True)
        items = []
        missing = 0
        for eid, row, package in contact_candidates(report):
            try:
                second_touch_contact_evidence(package, saved.get(eid, {}), now)
                basis = 'Есть'
                record = saved.get(eid, {}).get('contact_evidence', {})
                if record.get('binding'):
                    reviewed = timestamp(record.get('stop_review', record).get('checked_at'))
                    if not reviewed or not now - MAX_AGE < reviewed <= now:
                        basis += ' · обновить стоп-факторы'
            except Blocked:
                missing += 1
                basis = 'Проверить запись' if saved.get(eid) else 'Нет записи'
            name = row.get('organization') or package['materials'].get('variables', {}).get('organization_name') or row['recipient']
            site = row.get('website') or package['materials'].get('variables', {}).get('site_url') or '—'
            sent = timestamp(row.get('original_sent_at'))
            ready = 'Готов' if row.get('technical_ready') else self.second_touch_reason(row.get('technical_reason'))
            status = row.get('schedule_blocker') or row['reason']
            if row.get('status') == 'READY' and not row.get('schedule_blocker'):
                status = 'crm_repeat_package_ready' if self.repeat_preview_current(row, now) else 'crm_preview_stale'
            columns = (name, site, row['recipient'], sent.astimezone(MOSCOW).strftime('%d.%m.%Y') if sent else '—',
                       ready, basis, self.second_touch_reason(status))
            cells = ''.join('<td style="overflow-wrap:anywhere">' + esc(v) + '</td>' for v in columns)
            items.append(f'<tr><td><input type="checkbox" name="selected" aria-label="{esc(name)}" '
                         f'value="{esc(eid)}:{contact_binding(package)}"></td>{cells}</tr>')
        if not items:
            return ''
        return (f'<details id="contacts"><summary>Второе касание · {len(items)} комплектов · без действующей записи {missing}</summary>'
                '<form method="post" action="/second-touch/group" id="contact-group">'
                f'<input type="hidden" name="csrf" value="{esc(self.server.csrf_token)}">'
                '<label>Фильтр <input type="search" id="contact-filter"></label>'
                '<label><input type="checkbox" id="contact-all"> Выбрать все видимые</label>'
                '<output aria-live="polite"></output><div style="overflow:auto;max-height:48vh">'
                '<table><thead><tr><th></th><th>Организация</th><th>Сайт</th><th>Адрес</th>'
                '<th>Дата КП</th><th>Комплект</th>'
                '<th>Основание</th><th>Статус и причина</th></tr></thead><tbody>'
                + ''.join(items) + '''</tbody></table></div>
                <button name="action" value="check" formnovalidate>Проверить допуск выбранных</button>
                <p>Действующее основание повторно вводить не нужно. Проверка не меняет запись и не отправляет письма.</p>
                ''' + self.basis_fields() + '''</form>
                <script>(() => {
                  const f=document.getElementById('contact-group'), all=f.querySelector('#contact-all'),
                        search=f.querySelector('#contact-filter'), boxes=[...f.querySelectorAll('[name=selected]')];
                  function update() {
                    const visible=boxes.filter(b=>!b.closest('tr').hidden), n=visible.filter(b=>b.checked).length;
                    f.querySelector('output').textContent=' Выбрано '+n+' из '+visible.length;
                    all.checked=n>0 && n===visible.length;
                    all.indeterminate=n>0 && n<visible.length;
                    f.elements.confirm.checked=f.elements.stops.checked=false;
                  }
                  search.oninput=()=>{ for(const b of boxes) {
                    const r=b.closest('tr');
                    r.hidden=!r.textContent.toLowerCase().includes(search.value.trim().toLowerCase());
                    if(r.hidden) b.checked=false;
                  } update(); };
                  all.onchange=()=>{for(const b of boxes) b.checked=all.checked&&!b.closest('tr').hidden;update();};
                  boxes.forEach(b=>b.onchange=update);
                  f.onsubmit=e=>{if(!boxes.some(b=>b.checked) || (e.submitter.value==='save' &&
                    !window.confirm('Записать основания для выбранных организаций: '+boxes.filter(b=>b.checked).length+'?'))) e.preventDefault();};
                  update();
                })()</script></details>''')

    def crm_repeat_page(self):
        from control_mail_health import read, timestamp
        from control_sales_dry_run import MAX_AGE
        from control_second_touch import CRM_REPORT, DOSSIER_REPORT, SCHEDULE_REPORT
        from src.lexradar.contact_admission import MOSCOW

        state_dir = getattr(self.server, 'crm_repeat_state', None) or self.server.state_dir
        report = read(state_dir / CRM_REPORT)
        schedule = read(state_dir / SCHEDULE_REPORT)
        if schedule.get('checked_at') != report.get('checked_at'):
            schedule = {}
        local_preview = getattr(self.server, 'local_crm_repeat', False)
        checked = report.get('checked_at')
        observed = timestamp(checked)
        if not observed:
            return self.html('<h1>Повторные касания</h1><p>Симуляция · HOLD · Сверка EspoCRM недоступна.</p>')
        now = datetime.now(timezone.utc)
        stale = bool(report.get('refresh_failed')) or not timedelta(0) <= now - observed <= MAX_AGE

        groups = {'Ожидают срока': {}, 'Ожидают материалы': {}, 'Готовы ко второму': {}, 'Готовы к третьему': {},
                  'STOP': {}, 'HOLD': {}, 'Третье касание отправлено': {}}
        clients = {}
        rows = report.get('rows', [])
        diagnostics = read(state_dir / DOSSIER_REPORT).get('rows', {})
        packages = {item['email_id']: item for item in report.get('technical_admission', [])}
        material_wait = {row['email_id'] for row in schedule.get('actions', [])
                         if row['action'] == 'prepare_materials'}
        for row in rows:
            state = row['business_state']
            reason = row['reason']
            if state == 'HOLD' and not stale and row['email_id'] in material_wait:
                group = 'Ожидают материалы'
            elif state in {'STOP', 'HOLD'}:
                group = state
            elif row['status'] == 'COMPLETED':
                group = 'Третье касание отправлено'
            elif stale:
                group, reason = 'HOLD', 'crm_preview_stale'
            elif row.get('schedule_blocker'):
                group, reason = 'HOLD', row['schedule_blocker']
            elif row['status'] == 'READY':
                if self.repeat_preview_current(row, now):
                    group = 'Готовы ко второму' if row['stage'] == 'legal_red_team' else 'Готовы к третьему'
                    reason = 'crm_repeat_package_ready'
                else:
                    group, reason = 'HOLD', 'crm_preview_stale'
            else:
                group = 'Ожидают срока'
            groups[group].setdefault(reason, []).append(row)
            clients.setdefault(group, set()).add(row['account_id'])

        total = len({row['account_id'] for row in rows})
        content = f'<h1>Повторные касания</h1><p><strong>Всего клиентов {total}</strong> · '
        content += ' · '.join(f'{label} {len(clients.get(label, ()))}'
                              for label in groups if label != 'Третье касание отправлено') + '</p>'
        counts = ' · '.join(f'{stage} касание Sent {sum(row["last_sent"] >= touch for row in rows)}'
                            for touch, stage in enumerate(('Первое', 'Второе', 'Третье'), 1))
        assigned = sum(bool(row.get('crm_send_at')) for row in rows)
        from control_second_touch import repeat_enabled

        first = read(state_dir / 'mailing.json')
        scheduled = sum(item.get('status') == 'SCHEDULED' for item in first.values())
        admitted = sum(row['status'] == 'READY' and not row.get('schedule_blocker')
                       and self.repeat_preview_current(row, now) for row in rows
                       if not stale and report.get('primary_scope_verified'))
        pause = 'разрешены оператором' if repeat_enabled(state_dir) else 'выключены оператором'
        content += (f'<p>{counts} · Назначено первых по журналу {scheduled} · Назначено повторов в CRM {assigned}</p>'
                    f'<p>Повторы {pause} · Допущено {admitted} · Без допуска {len(rows) - admitted}</p>')
        technical_ready = sum(row.get('technical_ready') is True for row in rows)
        if technical_ready:
            content += f'<p>Комплекты технически готовы · {technical_ready}</p>'
        if not local_preview and not getattr(self.server, 'maintenance', False) and state_dir == self.server.state_dir:
            try:
                content += self.contact_batch_form(report, now)
            except (OSError, ValueError, TypeError, KeyError):
                content += '<p>HOLD · Не удалось прочитать основания или комплекты.</p>'
        mode = 'Симуляция' if schedule or local_preview else 'Только сверка'
        content += f'<p>{mode} · Последняя успешная сверка EspoCRM ' + esc(checked) + '</p>'
        if schedule and not stale:
            next_check = timestamp(schedule.get('next_check_at'))
            if next_check and next_check > datetime.now(timezone.utc):
                content += '<p>Следующий проход ' + esc(next_check.astimezone(MOSCOW).strftime('%d.%m %H:%M МСК')) + '</p>'
            elif local_preview:
                content += '<p>Разовый проход</p>'
            for stage, label in (('legal_red_team', 'Второе касание'), ('final_offer', 'Третье касание')):
                future = [slot for value in schedule.get('slots', {}).get(stage, [])
                          if (slot := timestamp(value)) and slot > datetime.now(timezone.utc)]
                nearest = future[0].astimezone(MOSCOW).strftime('%d.%m %H:%M МСК') if future else 'нет'
                planned = sum(row['status'] == 'PLAN' and row['stage'] == stage
                              for row in schedule['assignments'].values())
                content += f'<p>{label} · Ближайший свободный слот {nearest} · Резерв {len(future)} · Симуляция {planned}</p>'
        if held := report.get('primary_scope_issues', {}).get('historical_email_local_hold'):
            content += f'<p>Старых писем на сверке {held}. Приостановлены связанные организации и адреса.</p>'
        if not report['primary_scope_verified']:
            content += '<p>Часть исходных писем или привязок не подтверждена.</p>'
        inbound = report.get('inbound_reconciliation', {})
        content += '<p>' + esc(self.inbound_result(inbound)) + '</p>'
        health = inbound.get('mail_health', {})
        if health:
            from control_mail_health import status_html

            content += '<p>Mail Health · ' + ' · '.join(
                status_html(protocol, health.get(protocol, {}).get('status')) for protocol in ('imap', 'smtp')
            ) + '</p>'
        imported = inbound.get('latest_imported_at')
        if imported:
            content += '<p>Последнее входящее в CRM ' + esc(imported) + ' UTC</p>'
        if stale:
            content += '<p>HOLD · Снимок устарел. Обновите предпросмотр EspoCRM.</p>'
        for group, reasons in groups.items():
            if not reasons:
                continue
            content += f'<h2>{group} · {len(clients[group])}</h2>'
            for reason, entries in reasons.items():
                content += (f'<details><summary>{esc(self.second_touch_reason(reason))} · {len(entries)}'
                            '</summary><ul>')
                for row in entries:
                    label = row.get('organization') or row.get('recipient') or 'Организация не указана'
                    content += f"<li>{esc(label)} · {esc(row.get('website') or '—')} · {esc(row.get('recipient') or '—')}"
                    if sent := timestamp(row.get('original_sent_at')):
                        content += ' · КП ' + sent.astimezone(MOSCOW).strftime('%d.%m.%Y')
                    if row.get('last_sent'):
                        content += f" · Отправлено касаний {esc(row['last_sent'])}"
                    if row.get('crm_send_at'):
                        content += ' · Слот ' + esc(row['crm_send_at']) + ' UTC'
                    if row.get('last_sent') == 1 and row.get('crm_status') == 'Draft':
                        content += ' · ' + link('/mailing/repeats/candidate/' + row['email_id'], 'Проверить передачу в EspoCRM')
                    if row.get('last_sent') == 1 and row.get('crm_status') == 'Sent' and row.get('age_days', 0) >= 5:
                        eid = row['email_id']
                        original = packages.get(eid, {}).get('materials', {}).get('sent_proposal')
                        diagnostic = diagnostics.get(eid, {})
                        ready_pdf = (original and diagnostic.get('original') == original
                                     and diagnostic.get('bundle', {}).get('pdf'))
                        content += ' · ' + link('/mailing/repeats/candidate/' + eid,
                                                 'PDF готов' if ready_pdf else 'Подготовка второго касания')
                    if row.get('last_sent') == 2 and not stale:
                        package = packages.get(row['email_id'], {})
                        if package.get('stage') == 'final_offer' and package.get('missing_attachments'):
                            names = {'industry_review_pdf': 'отраслевой обзор', 'checklist_pdf': 'чек-лист'}
                            missing = ', '.join(names.get(role, role) for role in package['missing_attachments'])
                            content += ' · Третье касание. Требуются материалы: ' + esc(missing)
                    if group in {'Готовы ко второму', 'Готовы к третьему'}:
                        files = ', '.join(link(f"/mailing/repeats/{row['token']}/{index}.pdf", item['filename'])
                                          for index, item in enumerate(row['attachments']))
                        content += (f"<details><summary>Посмотреть письмо и вложения</summary>"
                                    f"<p>{esc(row['recipient'])}</p>"
                                    f"<p>{esc(row['subject'])}</p><pre>{esc(row['body'])}</pre>"
                                    f"<p>{files}</p>")
                        if row.get('stage') == 'final_offer' and row.get('coupon'):
                            content += ('<p>Именной купон v1.2 формируется при подготовке черновика. '
                                        'Срок действия — семь календарных дней после отправки по МСК.</p>')
                        content += '</details>'
                    content += '</li>'
                content += '</ul></details>'
        unmatched = inbound.get('unmatched', [])
        if unmatched:
            content += f'<details><summary>Несопоставленные входящие · {len(unmatched)}</summary><ul>'
            for item in unmatched:
                accounts = len(item['account_ids'])
                scope = f'Затронуто организаций {accounts}' if accounts else 'Связанные клиенты не найдены'
                reason = self.second_touch_reason(item['reason'])
                content += f"<li>{esc(reason)} · {scope}</li>"
            content += '</ul></details>'
        self.html(content)

    def crm_repeat_pdf(self, token, index):
        from control_mail_health import read, timestamp
        from control_sales_dry_run import MAX_AGE
        from control_second_touch import CRM_REPORT, Blocked
        from src.lexradar.contact_materials import artifact

        state = getattr(self.server, 'crm_repeat_state', None) or self.server.state_dir
        report = read(state / CRM_REPORT)
        checked = timestamp(report.get('checked_at'))
        now = datetime.now(timezone.utc)
        if (checked and timedelta(0) <= now - checked <= MAX_AGE and not report.get('refresh_failed')
                and report.get('root') == str(state)):
            matches = [row for row in report.get('rows', []) if row['status'] == 'READY' and row['token'] == token
                       and self.repeat_preview_current(row, now)]
            if len(matches) == 1 and int(index) < len(matches[0]['attachments']):
                try:
                    data = artifact(state, matches[0]['attachments'][int(index)], 'pdf')
                except (Blocked, OSError, ValueError):
                    pass
                else:
                    return self.respond(200, data, 'application/pdf')
        self.respond_json(404, {'error': 'repeat_attachment_unavailable'})

    def second_touch_page(self, token=None, pdf_index=None):
        from control_mail_health import read, timestamp
        from control_inbound import SNAPSHOT
        from control_second_touch import ADMISSION_REPORT, DOSSIER_REPORT, PILOTS, REPORT
        from src.lexradar.contact_materials import artifact
        from src.lexradar.contact_reservation import Blocked

        report = read(self.server.state_dir / REPORT)
        inbound = read(self.server.state_dir / SNAPSHOT)
        live_current = (not report.get('refresh_failed') and inbound.get('status') == 'OK'
                        and inbound.get('last_success') == report.get('inbound_reconciliation', {}).get('last_success'))
        rows = report.get('rows', [])
        now = datetime.now(timezone.utc)
        ready = [row for row in rows if row.get('status') == 'READY']
        current = [row for row in ready
                   if (until := timestamp(row.get('evidence_valid_until'))) and now <= until
                   and (not report.get('live_inbound') or live_current)]
        if token:
            row = next((row for row in ready if row.get('token') == token), None)
            if row and pdf_index is not None:
                try:
                    raw = artifact(Path(report['root']), row['attachments'][int(pdf_index)], 'pdf')
                except (Blocked, KeyError, IndexError, TypeError):
                    self.respond_json(404, {'error': 'second_touch_pdf_unavailable'})
                else:
                    self.respond(200, raw, 'application/pdf')
                return
            if row:
                back = '<p>' + link('/second-touch', 'Вернуться к комплектам') + '</p>'
                content = back + '<h1>' + esc(row['subject']) + '</h1>'
                content += '<p>Кому · ' + esc(row['recipient']) + '</p>' + row['body']
                content += '<ul>'
                for index, item in enumerate(row['attachments']):
                    url = f'/second-touch/{token}/{index}.pdf'
                    content += '<li>' + link(url, 'Открыть PDF · ' + item['filename']) + '</li>'
                content += '</ul>'
                if row in current and not report.get('live_inbound'):
                    content += '<p>Токен для передачи черновика</p><p><code>' + esc(token) + '</code></p>'
                elif row not in current:
                    content += '<p role="status">Сверка устарела. Для передачи обновите предпросмотр.</p>'
                self.html(content)
                return
            self.html('<h1>Комплект недоступен</h1>' + link('/second-touch', 'Вернуться к комплектам'), 404)
            return
        reasons = Counter(row['reason'] for row in rows if row.get('status') in {'HOLD', 'EXCLUDED'})
        content = '<h1>Второе касание</h1><p>' + link('/mailing/repeats', 'Сверка EspoCRM и передача черновиков') + '</p>'
        if report.get('refresh_failed'):
            content += '<p role="status">HOLD · последняя попытка сверки CRM и INBOX завершилась ошибкой.</p>'
        if inbound:
            initial = inbound.get('initial')
            if initial:
                content += '<p>Начальная контрольная точка подтверждена · ' + esc(initial['confirmed_at']) + '</p>'
            counts = inbound.get('counts', {})
            content += '<h2>Входящие</h2><p>' + ' · '.join(
                f'{label} {esc(counts.get(key, 0))}' for key, label in (
                    ('processed', 'Обработано'), ('human_reply', 'Ответы'), ('refusal', 'Отказы'),
                    ('temporary', 'Временные недоставки'), ('permanent', 'Постоянные недоставки'),
                    ('historical', 'Исторические'), ('service', 'Служебные'),
                    ('auto_reply', 'Автоответы'), ('unrelated', 'Посторонние'), ('unknown', 'На сверке'),
                )) + '</p>'
            content += '<p>Последняя успешная сверка INBOX с CRM · ' + esc(inbound.get('last_success') or '—') + '</p>'
            if inbound.get('status') == 'HOLD':
                content += '<p role="status">Допуск приостановлен · ' + esc(self.inbound_result(inbound)) + '</p>'
                if inbound.get('reason') in {'inbound_history_discontinuity', 'inbound_recovery_pending_recheck'}:
                    content += '<p>' + link('/autonomous', 'Открыть почтовую контрольную точку') + '</p>'
                if inbound.get('reason') == 'inbound_crm_email_coverage_mismatch':
                    gaps = inbound.get('import_coverage', {})
                    content += '<p>' + ' · '.join(
                        f'{label} {esc(gaps[key])}' for key, label in (
                            ('archived_without_inbox_match', 'В архиве CRM без пары в INBOX'),
                            ('inbox_matches_outside_archive', 'Совпадения вне архива CRM'),
                            ('classified_without_verified_import', 'Классифицировано без подтверждённого импорта'),
                        ) if gaps.get(key)
                    ) + '</p>'
            items = inbound.get('operator_items', [])
            if items:
                content += '<details><summary>Входящие на сверке</summary><ul>'
                content += ''.join(
                    f"<li>UID {esc(item['uid'])} · Email {esc(item['email_id'] or '—')} · "
                    f"{esc(item.get('message_date') or '—')} · {esc(item.get('type') or '—')} · "
                    f"{esc(item.get('detail') or item.get('reason') or '—')} · "
                    f"затронуто организаций: {esc(item.get('affected_accounts', 0))}</li>"
                    for item in items) + '</ul></details>'
        if not report:
            self.html(content + '<p>Запустите операторскую GET-сверку для просмотра кандидатов.</p>')
            return
        content += f'<p>Кандидаты · {len(rows)} · готовые комплекты · {len(ready)} · актуальный допуск · {len(current)} · HOLD · {sum(reasons.values())}</p>'
        content += '<p>Последняя сверка · ' + esc(report.get('checked_at', '—')) + '</p>'
        if progress := report.get('progress'):
            content += '<p>Подготовка клиентов {}/{} · запросов CRM {} · {} с</p>'.format(
                *(esc(progress.get(key, '—')) for key in ('processed', 'total', 'crm_requests', 'elapsed_seconds')))
        if reasons:
            content += '<ul>' + ''.join(f'<li>{esc(reason)} · {count}</li>'
                                        for reason, count in reasons.most_common()) + '</ul>'
        if ready:
            content += '<ul>'
            for row in ready:
                label = row['organization'] + ' · ' + row['recipient'] + f" · {row['age_days']} дн."
                content += '<li>' + link('/second-touch/' + row['token'], label)
                content += (' · HOLD · сверка устарела' if row not in current else
                            ' · GO · допустимый срок, проверены входящие, исходное КП, материалы и вложения') + '</li>'
            content += '</ul>'
        held = [row for row in rows if row.get('status') in {'HOLD', 'EXCLUDED'}]
        if held:
            admission = read(self.server.state_dir / ADMISSION_REPORT)
            diagnostics = read(self.server.state_dir / DOSSIER_REPORT).get('rows', {})
            packages = {p['email_id']: p for p in admission.get('rows', [])}
            pilots = [row for row in held if diagnostics.get(row['email_id'], {}).get('domain') in PILOTS]
            if pilots:
                content += '<h2>Пилотные комплекты</h2><ul>' + ''.join(
                    '<li>' + link('/second-touch/candidate/' + row['email_id'],
                                  diagnostics[row['email_id']]['domain']) + '</li>' for row in pilots
                ) + '</ul>'
            groups = {}
            for row in held:
                eid = row['email_id']
                package = packages.get(eid, {})
                saved = diagnostics.get(eid, {})
                site = package.get('materials', {}).get('variables', {}).get('site_url', '')
                label = saved.get('domain') or site or row.get('organization') or eid
                reason = row['reason']
                item = '<li>' + link('/second-touch/candidate/' + eid, label)
                item += f" · Второе касание · {row['age_days']} дн."
                if saved.get('bundle'):
                    item += ' · внутренний комплект'
                groups.setdefault(reason, []).append(item + '</li>')
            for reason, entries in groups.items():
                content += (f'<details><summary>{esc(self.second_touch_reason(reason))} · {len(entries)}</summary><ul>'
                            + ''.join(entries) + '</ul></details>')
        self.html(content)

    @staticmethod
    def second_touch_reason(reason):
        return {
            'original_sent_proposal_unverified': 'Нужна сверка исходного КП и его вложения',
            'historical_email_local_hold': 'Нужно сверить прежнюю отправку этой организации или получателю',
            'inbound_risk_scope_unconfirmed': 'Не удалось определить клиента по входящему письму',
            'ready': 'Проверка пройдена',
            'invalid_snapshot': 'Сверка не содержит полного набора проверенных данных',
            'recipient_binding_unconfirmed': 'Привязка адреса к получателю не подтверждена',
            'review_binding_unconfirmed': 'Сохранённая операторская сверка не совпадает с текущими данными',
            'unknown_recipient_email_state': 'Актуальный адрес получателя неизвестен',
            'duplicate_organization': 'Есть другая запись этой организации',
            'duplicate_network': 'Есть совпадение с другой организацией сети',
            'duplicate_recipient': 'Получатель уже присутствует в очереди',
            'review_snapshot_invalid': 'Данные операторской сверки неполны или устарели',
            'crm_or_material_details_unverified': 'Не подтверждены реквизиты CRM или комплекта',
            'queue_paused': 'Повторные касания приостановлены глобальной настройкой',
            'recipient_review_unconfirmed': 'Оператор ещё не подтвердил актуальность получателя',
            'contact_review_blocked': 'Для подтверждения контакта нужны основания, актуальный адресат и свежая сверка',
            'individual_review_unconfirmed': 'Подтверждение не удалось сохранить. Обновите карточку и проверьте данные.',
            'current_individual_preview_required': 'Нужна свежая успешная сверка CRM и входящих',
            'individual_package_changed': 'Версия комплекта изменилась. Откройте актуальную карточку.',
            'individual_package_missing_or_incomplete': 'Комплект организации отсутствует или ещё не собран полностью',
            'saved_admission_snapshot_mismatch': 'Сохранённые результаты сверки относятся к разным снимкам',
            'saved_second_touch_identity_unconfirmed': 'Связь комплекта с организацией или получателем не подтверждена',
            'internal_sources_changed': 'Исходные файлы или контрольные суммы комплекта изменились',
            'client_pdf_not_rendered': 'Клиентский PDF ещё не сформирован',
            'render_binding_unconfirmed': 'PDF не совпадает с проверенной версией документа',
            'chromium_render_unavailable': 'Chromium не смог сформировать документ',
            'approval_missing_stress_test_pdf': 'PDF виртуальной жалобы ещё не подготовлен',
            'approval_invalid_stress_test_pdf': 'Юридическое утверждение текущей версии PDF просрочено или недействительно',
            'approval_missing_legal_registry': 'Текущая версия реестра юридических источников не утверждена',
            'approval_invalid_legal_registry': 'Утверждение реестра юридических источников просрочено или недействительно',
            'approval_missing_legal_red_team_html': 'Версия шаблона стресс-теста не утверждена',
            'approval_missing_legal_red_team_letter': 'Версия сопроводительного письма не утверждена',
            'approval_invalid_legal_red_team_html': 'Утверждение шаблона стресс-теста просрочено или недействительно',
            'approval_invalid_legal_red_team_letter': 'Утверждение сопроводительного письма просрочено или недействительно',
            'material_approval_unconfirmed': 'Укажите проверяющего и действующий срок утверждения с часовым поясом',
            'review_dossier_evidence_unconfirmed': 'Юридический вывод не совпадает с доказательствами, датой или субъектом',
            'review_episode_missing_in_dossier': 'Утверждаемый эпизод отсутствует в исходном досье',
            'review_requirement_unconfirmed': 'Применимость требования к эпизоду не подтверждена',
            'review_source_unconfirmed': 'Источник нормы или КоАП не подтверждён на дату эпизода',
            'operator_stop_facts_stale': 'Подтверждение оператором актуальных стоп-факторов истекло',
            'hold': 'Для организации действует индивидуальная блокировка',
            'prohibited': 'Для организации действует запрет на контакт',
            'consent_withdrawn': 'Получатель отозвал согласие',
            'new_address_requires_separate_verification': 'Новый адрес требует отдельной проверки',
            'negotiating': 'С организацией уже идут переговоры',
            'contracted': 'С организацией заключён договор',
            'duplicate': 'Касание уже зарегистрировано',
            'conflicting_batch_identity': 'Найдены совпадающие организации или получатели',
            'legacy_followup_active': 'По исходному КП уже открыто сопровождение',
            'review_missing_or_stale': 'Нет актуальной операторской сверки по организации',
            'missing_or_changed_pdf': 'PDF отсутствует или изменился после проверки',
            'previous_send_unconfirmed': 'Фактическая отправка исходного КП не подтверждена',
            'original_sent_proposal_unavailable': 'Не подтверждены реквизиты или вложение исходного КП',
            'saved_dossier_missing': 'В сохранённой сверке досье не было привязано',
            'proposal_dossier_binding_missing': 'Не подтверждена связь с исходным письмом и КП',
            'proposal_dossier_files_missing': 'Файлы исходного КП или досье отсутствуют',
            'proposal_dossier_identity_conflict': 'Домен или адресат расходится с журналом экспорта',
            'proposal_dossier_evidence_conflict': 'Противоречивые данные о происхождении КП',
            'proposal_dossier_integrity_unverified': 'Целостность досье не подтверждена',
            'stress_test_not_generated': 'PDF виртуальной жалобы ещё не подготовлен',
            'original_proposal_findings_unavailable': 'В исходном КП не удалось подтвердить недостатки по результатам первого аудита',
            'no_supported_audit_episodes': 'В досье нет эпизодов, подтверждённых для сценария',
            'stress_test_render_failed': 'Chromium не сформировал PDF',
            'html_pdf_render_failed': 'Chromium не сформировал PDF',
            'stress_test_pdf_unavailable': 'PDF ещё не сформирован',
            'stress_test_internal_review_pending': 'Требуется сформировать PDF по исходному КП',
            'pdf_version_rejected': 'Оператор отклонил эту версию PDF',
            'contact_eligibility_unverified': 'Коммерческий допуск для этого документа не подтверждён',
            'rag_failed': 'Юридическая проверка RAG не пройдена',
            'second_touch_attachments_outdated': 'Состав вложений требует актуальной сверки',
            'operator_contact_evidence_stale': 'Истёк срок подтверждения контакта оператором',
            'individual_stage_review_unconfirmed': 'Нужна индивидуальная проверка комплекта',
            'human_reply': 'Клиент ответил',
            'refusal': 'Клиент отказался от контакта',
            'unscoped_crm_inbound': 'В CRM есть входящее письмо с неустановленной областью риска',
            'inbound_history_discontinuity': 'Требуется подтверждение новой почтовой точки',
            'inbound_crm_email_coverage_mismatch': 'Импорт входящих в EspoCRM не подтверждён',
            'inbound_mail_health_unavailable': 'Mail Health не подтверждает доступность почты',
            'inbound_coverage_stale_or_unconfirmed': 'Нужна свежая проверка почты',
            'inbound_classification_unconfirmed': 'Нужно сверить связь входящего письма с клиентом',
            'inbound_no_client_match': 'Нет связи с известным клиентом или исходящим письмом',
            'inbound_original_not_confirmed': 'Не подтверждено исходящее письмо',
            'inbound_message_kind_unconfirmed': 'Не определён тип входящего письма',
            'inbound_binding_conflict': 'Адресат или привязка к клиенту не подтверждены',
            'inbound_dsn_details_unconfirmed': 'Не подтверждены реквизиты уведомления о недоставке',
            'crm_repeat_package_ready': 'Комплект технически готов, контакт подтверждён',
            'third_coupon_send_date_unconfirmed': 'Нельзя подтвердить срок купона от фактической отправки',
            'crm_preview_stale': 'Снимок EspoCRM устарел',
            'imap_not_fresh_ok': 'Mail Health не подтверждает доступность входящей почты',
            'smtp_not_fresh_ok': 'Mail Health не подтверждает доступность исходящей почты',
            'duplicate_recipient_history': 'На этот адрес уже есть другое письмо в CRM',
            'before_five_calendar_days': 'Пять календарных дней ещё не прошли',
            'repeat_email_exists': 'В CRM уже есть письмо для этого касания',
            'repeat_transfer_history_unconfirmed': 'Связь повторного письма с исходным КП не подтверждена',
            'lawful_contact_unconfirmed': 'Основание для контакта не подтверждено',
            'stage_permission_unconfirmed': 'Основание для этого касания не подтверждено',
            'checklist_version_unapproved': 'Для третьего касания нужен проверенный чек-лист v1.0',
            'legal_review_or_render_hold': 'Нет юридического допуска для PDF сценария',
            'pdf_version_rejected': 'Эта версия PDF отклонена юристом',
            'client_pdf_not_rendered': 'Проверенный клиентский PDF ещё не подготовлен',
            'current_individual_preview_required': 'Для коммерческого допуска требуется свежая сверка',
            'selected_package_not_previewed': 'Организация отсутствует в сохранённой сверке EspoCRM',
            'selected_package_changed_or_held': 'Комплект или допуск изменился. Откройте свежий предпросмотр.',
            'saved_transfer_package_changed': 'Сохранённая попытка относится к другому комплекту или подключению. Нужна ручная сверка.',
            'previous_draft_intent_requires_manual_reconciliation': 'Предыдущая попытка требует ручной сверки письма в EspoCRM.',
            'repeat_transfer_history_invalid': 'Журнал передачи не читается. Нужна ручная сверка.',
            'repeat_draft_state_changed': 'Сохранённое письмо изменилось в EspoCRM. Нужна ручная сверка.',
            'second_touch_attachments_outdated': 'Комплект вложений устарел. Обновите сверку и проверьте PDF.',
            'existing_subject_requires_reconciliation': 'В EspoCRM найдено письмо с такой темой. Нужна ручная сверка.',
            'crm_attachments_unconfirmed': 'EspoCRM не подтвердила состав или содержимое вложений.',
            'crm_unscheduled_draft_unconfirmed': 'EspoCRM не подтвердила статус Draft с пустым sendAt.',
            'third_sent': 'Отправка подтверждена в CRM',
            'unknown_stop_facts': 'Не подтверждены сведения о действующем запрете или работе с клиентом',
            'mail_health_stale_during_reconciliation': 'Проверка Mail Health устарела во время сверки',
            'primary_scope_unverified': 'Есть исходные письма с неподтверждённой привязкой к КП',
            'account_opt_out': 'Для организации в CRM отключены письма',
            'account_opt_out_or_invalid_address': 'В CRM указан отказ или недействительный адрес',
            'invalid_address': 'Адрес получателя недействителен',
            'review_email_history_changed': 'В CRM есть письмо без подтверждённой связи с этим КП',
            'dsn_permanent': 'Постоянная недоставка',
            'dsn_temporary': 'Временная недоставка',
            'call_interested': 'Клиент заинтересован, работу ведёт оператор',
            'local_action_requires_review': 'Нужно сверить действие оператора',
        }.get(reason, 'Требуется проверка')

    def second_touch_draft_post(self, email_id, token, crm_only):
        from control_second_touch import Blocked, Hold, create_second_draft

        back = ('/mailing/repeats/candidate/' + email_id if crm_only
                else '/second-touch/candidate/' + email_id + '/technical')
        if not getattr(self.server, 'second_touch_draft_confirmed', False):
            return self.html('<p>Передача в EspoCRM заблокирована до стендовой приёмки.</p>'
                             + link(back, 'Вернуться к комплекту'), 409)
        try:
            create_second_draft(self.server.state_dir, email_id, token)
        except Blocked as exc:
            detail = self.second_touch_reason(str(exc))
        except BlockingIOError:
            detail = 'Идёт сверка или передача. Откройте карточку повторно.'
        except Hold as exc:
            detail = self.crm_batch_reason(str(exc))
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
            detail = 'Не удалось прочитать или сохранить данные сверки и журнал передачи.'
        else:
            return self.redirect_crm_batch(back)
        return self.html('<h1>Передача в EspoCRM приостановлена</h1><p role="alert">' + esc(detail)
                         + '</p>' + link(back, 'Вернуться к комплекту'), 409)

    def second_touch_draft_controls(self, state, email_id, scope, writable):
        from control_mail_health import timestamp
        from control_second_touch import (Blocked, draft_target, second_draft_status, verified_draft_id)

        reason = None
        stale = False
        try:
            report, row, _, entry = second_draft_status(state, email_id)
            origin = draft_target()
            if identifier := verified_draft_id(entry, origin):
                url = origin.removesuffix('/api/v1/') + '/#Email/view/' + identifier
                return '<p role="status">Передача подтверждена · ' + link(url, 'Открыть письмо в EspoCRM') + '</p>'
            if 'email' in entry.get('steps', {}):
                reason = 'previous_draft_intent_requires_manual_reconciliation'
            elif not report.get('primary_scope_verified'):
                reason = 'primary_scope_unverified'
            elif row['status'] != 'READY' or row.get('stage') != 'legal_red_team':
                reason = row['reason']
            elif row.get('schedule_blocker'):
                reason = row['schedule_blocker']
            elif not (expiry := timestamp(row.get('evidence_valid_until'))) or expiry <= datetime.now(timezone.utc):
                stale = True
        except Blocked as exc:
            reason = str(exc)
        except (OSError, ValueError, TypeError, KeyError):
            reason = 'repeat_transfer_history_invalid'
        if reason or not writable or not getattr(self.server, 'second_touch_draft_confirmed', False):
            detail = (self.second_touch_reason(reason) if reason else 'Доступен только просмотр.' if not writable
                      else 'Требуется подтверждение стендовой приёмки.')
            return ('<p role="status">Передача в EspoCRM заблокирована · ' + esc(detail) + '</p>'
                    '<button disabled>Создать черновик в EspoCRM</button>')
        action = 'Повторить сверку и при допуске создать черновик в EspoCRM' if stale else 'Создать черновик в EspoCRM'
        files = 'Снимок устарел. Перед передачей обязательна новая сверка.' if stale else ', '.join(
            link(f"/mailing/repeats/{row['token']}/{index}.pdf", item['filename'])
            for index, item in enumerate(row['attachments']))
        return ('<details><summary>Выбранное письмо</summary>'
                + '<p>' + esc(row['recipient']) + ' · ' + esc(row['subject']) + '</p>' + row['body']
                + '<p>' + files + '</p></details>'
                + '<form method="post" action="/second-touch/draft">'
                + f'<input type="hidden" name="csrf" value="{esc(self.server.csrf_token)}">'
                + f'<input type="hidden" name="email_id" value="{esc(email_id)}">'
                + f'<input type="hidden" name="scope" value="{scope}">'
                + f'<input type="hidden" name="preview" value="{esc(row["token"])}">'
                + f'<button>{action}</button></form>')

    def second_touch_technical(self, email_id, file=None, *, simulate=None, prepare=False, crm_only=False, admission=False):
        from control_mail_health import read
        from control_second_touch import (DOSSIER_REPORT, artifact, prepare_second_touch, saved_admission,
                                          simulate_technical_transfer, technical_preview)
        from src.lexradar.collector.network import CollectionError
        from src.lexradar.contact_reservation import Blocked
        from src.lexradar.espo_export import Hold

        scope = 'crm' if crm_only else 'local'
        repeat_state = getattr(self.server, 'crm_repeat_state', None)
        state = (repeat_state or self.server.state_dir) if crm_only else self.server.state_dir
        writable = (state == self.server.state_dir and not getattr(self.server, 'maintenance', False)
                    and not getattr(self.server, 'local_crm_repeat', False))
        base = ('/mailing/repeats/candidate/' if crm_only else '/second-touch/candidate/') + email_id
        technical = base if crm_only else base + '/technical'
        back = '<p>' + link('/mailing/repeats' if crm_only else base, 'Вернуться к комплектам') + '</p>'
        if (prepare or simulate is not None) and not writable:
            return self.html(back + '<p>Доступен только просмотр.</p>', 405)
        content = back + '<h1>Техническая подготовка второго касания</h1>'
        if not file:
            content += self.second_touch_draft_controls(state, email_id, scope, writable)
        count = None
        try:
            preview, admission = saved_admission(state, crm_only=crm_only)
            rows = [row for row in preview['rows'] if row['email_id'] == email_id]
            packages = [item for item in admission['rows'] if item['email_id'] == email_id]
            if len(rows) != 1 or len(packages) != 1:
                raise Blocked('individual_package_missing_or_incomplete')
            row, saved = rows[0], packages[0]
            variables = saved.get('materials', {}).get('variables', {})
            content += '<p>' + esc(variables.get('organization_name') or email_id) + ' · ' + esc(row.get('recipient') or '—') + '</p>'
            content += ('<p>Допуск по последней сверке CRM · ' + esc(row['status']) + ' · '
                        + esc(self.second_touch_reason(row['reason'])) + '</p>')
            fields = (
                f'<input type="hidden" name="csrf" value="{esc(getattr(self.server, "csrf_token", ""))}">'
                f'<input type="hidden" name="email_id" value="{esc(email_id)}">'
                f'<input type="hidden" name="scope" value="{scope}">')
            can_prepare = (writable and saved.get('stage') == 'legal_red_team'
                           and saved.get('dossier_status') == 'matched' and row.get('age_days', 0) >= 5
                           and (not crm_only or row.get('last_sent') == 1 and row.get('crm_status') == 'Sent'))
            if can_prepare:
                content += ('<form method="post" action="/second-touch/prepare">' + fields
                            + '<button>Подготовить PDF</button></form>')
            if prepare:
                if not can_prepare:
                    raise Blocked('individual_package_missing_or_incomplete')
                prepare_second_touch(state, email_id, crm_only=crm_only)
                return self.redirect_crm_batch('/second-touch/candidate/' + email_id if admission else technical)
            diagnostic = read(state / DOSSIER_REPORT).get('rows', {}).get(email_id, {})
            if diagnostic.get('original') == saved.get('materials', {}).get('sent_proposal'):
                reasons = diagnostic.get('bundle', {}).get('blockers', [])
                if diagnostic.get('generation_error'):
                    reasons = [*reasons, diagnostic['generation_error']]
                if reasons:
                    content += '<ul>' + ''.join('<li>' + esc(self.second_touch_reason(reason)) + '</li>'
                                                 for reason in reasons) + '</ul>'
            package = technical_preview(state, email_id, crm_only=crm_only)
            if file:
                record = {'original.pdf': package['original'], 'stress-test.pdf': package['attachments'][0],
                          'internal.html': package['html']}[file]
                if file.endswith('.pdf'):
                    return self.respond(200, artifact(state, record, 'pdf'), 'application/pdf')
                raw = read_file(state, record['path'], 8_000_000)
                from control_second_touch import digest
                if digest(raw) != record['sha256']:
                    raise Blocked('internal_sources_changed')
                return self.respond(200, raw, 'text/html; charset=utf-8')
            if simulate is not None:
                if not hmac.compare_digest(simulate, package['token']):
                    raise Blocked('technical_preview_changed')
                count = simulate_technical_transfer(state, package)
        except (Blocked, CollectionError, Hold, OSError, ValueError, TypeError, KeyError) as exc:
            if file:
                return self.respond_json(404, {'error': 'individual_material_unavailable'})
            detail = str(exc) if isinstance(exc, Blocked) else type(exc).__name__
            message = 'Симуляция приостановлена' if simulate is not None else 'PDF комплекта недоступен'
            return self.html(content + '<p>' + message + ' · '
                             + esc(self.second_touch_reason(detail)) + '</p>', 409 if prepare or simulate else 200)
        content += '<p>PDF виртуальной жалобы сформирован по исходному КП.</p>'
        content += '<ul>'
        for filename, title in (('original.pdf', 'Исходное КП'), ('stress-test.pdf', 'PDF стресс-теста'),
                                ('internal.html', 'HTML стресс-теста')):
            content += '<li>' + link(technical + '/' + filename, title) + '</li>'
        content += '</ul><p>Вложения · ' + esc(', '.join(item['filename'] for item in package['attachments'])) + '</p>'
        content += '<h2>' + esc(package['subject']) + '</h2>' + package['body']
        if count is not None:
            content += f'<p role="status">Симуляция CRM пройдена. Локальный Draft без слота, проверено вложений · {count}.</p>'
        if writable:
            content += (
                '<form method="post" action="/second-touch/simulate">'
                + fields +
                f'<input type="hidden" name="preview" value="{esc(package["token"])}">'
                '<button>Симулировать передачу в CRM</button></form>')
        return self.html(content)

    def second_touch_admission(self):
        from control_mail_health import timestamp
        from control_sales_dry_run import MAX_AGE
        from control_second_touch import repeat_enabled, ui_admission_snapshot
        from src.lexradar.contact_reservation import Blocked

        state = getattr(self.server, 'crm_repeat_state', None) or self.server.state_dir
        content = ('<h1>Второе касание</h1>'
                   '<p>Контракт черновика EspoCRM принят · Draft без времени отправки · '
                   '<code>6b1bed15c0526abf6</code></p>')
        if not repeat_enabled(state):
            content += '<p>Повторные касания приостановлены глобальной настройкой.</p>'
        try:
            report, _, checked, crm_only = ui_admission_snapshot(state)
        except Blocked:
            return self.html(content + '<p>HOLD · Сохранённая сверка недоступна.</p>')
        content += self.second_touch_snapshot_times(state, report, crm_only)
        now = datetime.now(timezone.utc)
        fresh = checked and now - MAX_AGE <= checked <= now and not report.get('refresh_failed')
        if not fresh:
            content += '<p>HOLD · Снимок EspoCRM устарел.</p>'
        groups = {}
        for row in report.get('rows', []):
            if crm_only and row.get('last_sent') != 1:
                continue
            reason = row.get('reason') or 'invalid_snapshot'
            if row.get('status') == 'READY':
                expiry = timestamp(row.get('evidence_valid_until'))
                reason = 'crm_repeat_package_ready' if fresh and expiry and now <= expiry else 'crm_preview_stale'
            groups.setdefault((row.get('technical_ready'), reason), []).append(row)
        for (technical_ready, reason), rows in groups.items():
            technical = {True: 'Комплект технически готов · ',
                         False: 'Техническая проверка не пройдена · '}.get(technical_ready, '')
            content += f'<details><summary>{technical}{esc(self.second_touch_reason(reason))} · {len(rows)}</summary><ul>'
            for row in rows:
                label = row.get('organization') or row.get('recipient') or row['email_id']
                content += '<li>' + link('/second-touch/candidate/' + row['email_id'], label)
                content += ' · ' + esc(row.get('recipient') or 'Получатель не подтверждён') + '</li>'
            content += '</ul></details>'
        self.html(content)

    @staticmethod
    def second_touch_snapshot_times(state, report, crm_only):
        from control_mail_health import read
        from control_second_touch import CRM_REPORT, REPORT

        crm = report if crm_only else read(state / CRM_REPORT)
        autonomous = read(state / REPORT) if crm_only else report
        return (
            '<p>Сверка EspoCRM для повторных касаний · ' + esc(crm.get('checked_at') or '—') + '<br>'
            'Автономная сверка CRM и INBOX · ' + esc(autonomous.get('checked_at') or '—') + '<br>'
            'Источник для этой страницы · ' + ('сверка повторных касаний' if crm_only else 'автономная сверка')
            + '</p>')

    def second_touch_candidate(self, email_id, file=None):
        from control_mail_health import read, timestamp
        from control_sales_dry_run import MAX_AGE
        from control_second_touch import (OPERATOR_APPROVALS, OPERATOR_EVIDENCE, artifact, material_approvals,
                                          automatic_second_touch, contact_binding, repeat_enabled,
                                          second_touch_contact_evidence, ui_admission_package,
                                          ui_contact_review, ui_pdf_candidate)
        from src.lexradar.contact_admission import Queue, individual_review
        from src.lexradar.contact_materials import INHERITED_COMPLAINT_VERSION, inherited_complaint_html
        from src.lexradar.contact_reservation import Blocked

        state = getattr(self.server, 'crm_repeat_state', None) or self.server.state_dir
        errors = (Blocked, OSError, ValueError, TypeError, KeyError)
        try:
            report, row, package, crm_only = ui_admission_package(state, email_id)
        except errors:
            return self.html('<h1>Карточка недоступна</h1>' + link('/second-touch', 'К списку организаций'), 404)
        base = '/second-touch/candidate/' + email_id
        now = datetime.now(timezone.utc)
        checked = timestamp(report.get('checked_at'))
        fresh = checked and now - MAX_AGE <= checked <= now and not report.get('refresh_failed')
        writable = (state == self.server.state_dir and not getattr(self.server, 'maintenance', False)
                    and not getattr(self.server, 'local_crm_repeat', False))
        materials = package.get('materials', {})
        variables = materials.get('variables', {})
        content = '<p>' + link('/second-touch', 'К списку организаций') + '</p>'
        content += '<h1>' + esc(variables.get('organization_name') or row.get('organization') or 'Организация') + '</h1>'
        content += '<p>' + esc(variables.get('site_url') or '—') + ' · ' + esc(row.get('recipient') or '—') + '</p>'
        content += self.second_touch_snapshot_times(state, report, crm_only)
        if not writable:
            content += '<p>Режим просмотра. Запись решений доступна в рабочем Control Center.</p>'
        saved = parse_qs(urlsplit(self.path).query).get('saved', [''])[0]
        messages = {
            'render': 'PDF подготовлен. Новая версия появится после очередной сверки.',
            'reject': 'Отклонение клиентского PDF записано.',
            'contact': 'Основание и актуальность адресата записаны. Допуск пересчитается при очередной сверке.',
            'contact_evidence': 'Подтверждения контакта записаны. Коммерческий допуск ожидает проверки.',
        }
        if saved in messages:
            content += '<p role="status">' + messages[saved] + '</p>'
        reasons = []
        if row.get('status') != 'READY':
            reasons.append(row.get('reason'))
        if row.get('technical_reason'):
            reasons.append(row['technical_reason'])
        expiry = timestamp(row.get('evidence_valid_until'))
        if not fresh or (row.get('status') == 'READY' and (not expiry or now > expiry)):
            reasons.append('crm_preview_stale')
        if not repeat_enabled(state):
            reasons.append('queue_paused')
        if not report.get('primary_scope_verified'):
            reasons.append('primary_scope_unverified')
        inbound = report.get('inbound_reconciliation', {})
        inbound_at = timestamp(inbound.get('last_success'))
        if inbound.get('status') != 'OK' or not inbound_at or not now - MAX_AGE <= inbound_at <= now:
            reasons.append(inbound.get('reason') or 'inbound_coverage_stale_or_unconfirmed')
        if row.get('schedule_blocker'):
            reasons.append(row['schedule_blocker'])

        original = materials.get('sent_proposal')
        pdf, legal_html, approved, decision = None, None, False, {}
        inherited = materials.get('complaint_basis') == INHERITED_COMPLAINT_VERSION
        if inherited:
            try:
                legal_html = inherited_complaint_html(state, materials).encode()
                record = materials.get('stress_test_pdf')
                if record:
                    approvals = material_approvals(read(state / OPERATOR_EVIDENCE), state)
                    pdf, decision = ui_pdf_candidate(state, package, approvals, now)
                    approved = not decision.get('rejection_reason')
            except errors as exc:
                reasons.append(str(exc) if isinstance(exc, Blocked) else 'render_binding_unconfirmed')
        elif row.get('age_days', 0) >= 5:
            reasons.append('individual_package_missing_or_incomplete')

        if file:
            try:
                raw = {'legal.html': legal_html, 'client.pdf': pdf}.get(file)
                if file == 'original.pdf' and original:
                    raw = artifact(state, original, 'pdf')
            except errors:
                raw = None
            if raw:
                return self.respond(200, raw, 'application/pdf' if file.endswith('.pdf') else 'text/html; charset=utf-8')
            return self.html('<h1>Материал недоступен</h1>', 404)

        content += '<h2>Виртуальная жалоба по исходному КП</h2>'
        if original:
            content += '<p>' + link(base + '/original.pdf', 'Открыть исходное КП') + '</p>'
        if legal_html:
            content += '<p>' + link(base + '/legal.html', 'Открыть жалобу') + '</p>'
        if pdf:
            content += '<p>' + link(base + '/client.pdf', 'Открыть PDF') + '</p>'
            if approved and row.get('technical_ready'):
                content += '<p>Комплект технически готов.</p>'
            if decision.get('rejection_reason'):
                content += '<p>Причина отклонения · ' + esc(decision['rejection_reason']) + '</p>'
        else:
            content += '<p>PDF ещё не готов.</p>'

        reviews = read(state / OPERATOR_APPROVALS).get(email_id, {})
        individual = reviews.get('legal_red_team', {})
        expires = timestamp(individual.get('valid_until'))
        reviewed_at = timestamp(individual.get('checked_at'))
        confirmed = (package and reviewed_at and expires and now - MAX_AGE <= reviewed_at <= now <= expires
                     and individual_review(individual, Queue.LEGAL_RED_TEAM, row['account_id'], email_id,
                                           row['recipient'], package.get('content_sha256'))
                     and individual.get('permission_evidence') and individual.get('recipient_evidence'))
        can_review = (writable and inherited and package.get('content_sha256') and package.get('dossier_status') == 'matched'
                      and row.get('age_days', 0) >= 5)
        if can_review:
            def approval_form(version):
                return ('<form method="post" action="/second-touch/approve">'
                        f'<input type="hidden" name="csrf" value="{esc(self.server.csrf_token)}">'
                        f'<input type="hidden" name="email_id" value="{esc(email_id)}">'
                        f'<input type="hidden" name="content" value="{esc(version)}">')

            form = approval_form(package["content_sha256"])
            operator = '<label>Имя проверяющего <input name="operator" required maxlength="120"></label>'
            if legal_html and not pdf:
                content += form + '<button name="action" value="render">Подготовить PDF</button></form>'
            if pdf and approved:
                content += (form + operator +
                            f'<input type="hidden" name="pdf_hash" value="{esc(record["sha256"])}">'
                            '<label>Причина отклонения <input name="reason" required maxlength="500"></label>'
                            '<button name="action" value="reject">Отклонить PDF</button></form>')
        content += '<h2>Коммерческий контакт</h2>'
        pending = reviews.get('contact_evidence', {})
        if crm_only and inherited and package:
            try:
                _, _, expires = second_touch_contact_evidence(package, reviews, now)
            except Blocked as exc:
                reasons.append(str(exc))
                confirmed = False
            else:
                confirmed = True
        if confirmed and (crm_only or approved):
            if pending.get('binding'):
                content += '<p>Основание записано · срок ' + esc(pending.get('valid_until') or 'не указан') + '.</p>'
            else:
                content += '<p>Основание и актуальность получателя подтверждены до ' + esc(expires.isoformat()) + '.</p>'
        elif package and pending.get('content_sha256') == package.get('content_sha256'):
            content += '<p>Подтверждения сохранены · ' + esc(pending['checked_at']) + '. Допуск ожидает проверки.</p>'
        else:
            content += '<p>Основание контакта и актуальность получателя ожидают подтверждения.</p>'
        if can_review and crm_only and confirmed and pending.get('binding'):
            content += ('<form method="post" action="/second-touch/group">'
                        f'<input type="hidden" name="csrf" value="{esc(self.server.csrf_token)}">'
                        f'<input type="hidden" name="selected" value="{esc(email_id)}:{contact_binding(package)}">'
                        + operator + '<label><input type="checkbox" name="stops" value="yes" required>'
                        'Проверены переговоры, договор, отзыв, запрет, пауза, смена адреса и дубли</label>'
                        '<button name="action" value="review">Обновить только проверку стоп-факторов</button></form>')
        elif can_review:
            if crm_only and automatic_second_touch(package):
                form = approval_form(contact_binding(package))
            contact_values = pending if (pending.get('account_id') == row['account_id']
                                         and pending.get('recipient') == row['recipient']) else {}
            contact_ready = crm_only
            if not crm_only:
                try:
                    ui_contact_review(state, report, row, crm_only, now)
                except Blocked as exc:
                    reasons.append(str(exc))
                else:
                    contact_ready = fresh and approved
            content += (form + '<label>Имя проверяющего <input name="operator" required maxlength="120" '
                            f'value="{esc(contact_values.get("operator", ""))}"></label>'
                            '<label>Законное основание для второго коммерческого контакта и ссылка на подтверждение '
                            '<input name="permission" required maxlength="500" '
                            f'value="{esc(contact_values.get("permission_evidence", ""))}"></label>'
                            '<label>Источник и дата проверки актуальности указанного адреса '
                            '<input name="recipient_source" required maxlength="500" '
                            f'value="{esc(contact_values.get("recipient_evidence", ""))}"></label>'
                            + ('<label>Источник подтверждений оператора ' if crm_only
                               else '<label>Ссылка на индивидуальную проверку комплекта ')
                            + '<input name="source" required maxlength="500" '
                            f'value="{esc(contact_values.get("evidence_source", ""))}"></label>'
                            '<label><input type="checkbox" name="confirm" value="yes" required> '
                            'Основание охватывает указанного получателя и это касание. Актуальность адреса подтверждена.'
                            + ('' if crm_only or not contact_ready
                               else ' Получатель, содержание, исходное КП и вложения сверены.')
                            + ('</label><label><input type="checkbox" name="stops" value="yes" required> '
                               'Проверены переговоры, договор, отзыв, запрет, HOLD, смена адреса и дубли</label>'
                               '<button name="action" value="contact">Подтвердить коммерческий контакт</button>'
                               if contact_ready else '</label><button name="action" value="contact_evidence">'
                               'Сохранить подтверждения контакта</button>') + '</form>')
        if reasons := list(dict.fromkeys(filter(None, reasons))):
            content += '<h2>Причины HOLD</h2><ul>' + ''.join(
                '<li>' + esc(self.second_touch_reason(reason)) + '</li>' for reason in reasons) + '</ul>'
        self.html(content)

    @staticmethod
    def inbound_result(inbound):
        reason = inbound.get('reason')
        if inbound.get('status') == 'OK':
            return ('Требуется действие · часть писем нужно сопоставить с клиентами.'
                    if reason == 'inbound_candidate_holds' else 'Почта проверена.')
        failure = inbound.get('failure') or {}
        detail = failure.get('reason')
        stage = failure.get('stage')
        if detail in {
            'watermark_status_not_ok', 'watermark_timestamp_outside_window',
            'watermark_mailbox_mismatch', 'watermark_inventory_mismatch',
            'invalid_watermark_or_review',
        } or (detail or '').startswith('watermark_missing_field '):
            return {
                'watermark_status_not_ok': 'EspoCRM не подтвердила состояние INBOX водяным знаком.',
                'watermark_timestamp_outside_window': 'Время водяного знака EspoCRM вышло за окно сверки.',
                'watermark_mailbox_mismatch': 'Водяной знак EspoCRM получен для другого ящика или папки.',
                'watermark_inventory_mismatch': 'Список UID в EspoCRM расходится с фактическим INBOX.',
            }.get(detail, 'Водяной знак EspoCRM неполон или имеет неверный формат.')
        if stage in {'Inbound Watermark API', 'CRM Email'}:
            source = 'водяной знак INBOX' if stage == 'Inbound Watermark API' else 'список писем'
            return f'Не удалось получить {source} из EspoCRM ({detail}).'
        if stage in {'DNS', 'TCP', 'TLS', 'IMAP AUTH', 'IMAP greeting and capabilities',
                     'EXAMINE INBOX', 'IMAP fetch and parse', 'EXAMINE INBOX recheck'}:
            problem = {
                'DNS': 'Не удалось определить адрес IMAP-сервера.',
                'TCP': 'Не удалось подключиться к IMAP-серверу.',
                'TLS': 'Не удалось установить защищённое соединение с IMAP.',
                'IMAP AUTH': 'Не удалось войти в почтовый ящик по IMAP.',
            }
            return problem.get(stage, 'Не удалось полностью прочитать INBOX по IMAP.')
        return {
            'inbound_history_discontinuity': 'Требуется действие · подтвердите новую контрольную точку.',
            'inbound_recovery_pending_recheck': 'Требуется действие · завершите сверку после подтверждения.',
            'inbound_history_attestation_required': 'Требуется действие · настройте начальную контрольную точку.',
            'inbound_risk_scope_unconfirmed': 'Требуется действие · уточните, к кому относятся спорные письма.',
            'inbound_crm_email_coverage_mismatch': 'Обнаружена ошибка · проверьте импорт входящих в EspoCRM.',
            'inbound_mail_health_unavailable': 'Обнаружена ошибка · Mail Health не подтверждает доступность почты.',
            'inbound_configuration_missing': 'Требуется действие · настройте сверку почтового ящика.',
            'crm_api_key_missing': 'Для сверки отсутствует ключ API EspoCRM.',
            'inbound_reconciliation_busy': 'Другой процесс уже сверяет почту.',
            'inbound_coverage_stale_or_unconfirmed': 'Совпадение водяного знака EspoCRM с INBOX не подтверждено.',
        }.get(reason, 'Обнаружена ошибка · сверка почты недоступна.' if reason
              else 'Требуется действие · запустите почтовую сверку.')

    def autonomous_page(self, *, notice='', operator='', http_status=200):
        import control_autonomous as autonomous
        import control_mail_health as health

        report = health.read(self.server.state_dir / autonomous.REPORT)
        mail = health.read(self.server.state_dir / 'mail-health.json')
        from control_inbound import SNAPSHOT, recovery_version
        from src.lexradar.contact_inbound import FRESH

        recheck = getattr(self.server, 'inbound_recheck', None)
        progress = recheck.progress if recheck else None
        self.refresh_seconds = None
        recovery_form = False
        inbound = health.read(self.server.state_dir / SNAPSHOT)
        now = datetime.now(timezone.utc)

        def observed(value):
            when = health.timestamp(value)
            if not when or when > now:
                return 'нет данных'
            age = int((now - when).total_seconds())
            local = when.astimezone(ZoneInfo('Europe/Moscow'))
            return f'{local:%d.%m %H:%M} МСК · {age} с назад'

        mode = report.get('mode', 'read-only')
        content = '<h1>Автономный цикл</h1><p>Режим ' + esc(mode) + ' · запись в CRM заблокирована.</p>'
        content += '<p>Последняя попытка: ' + observed(report.get('attempted_at')) + '</p>'
        content += notice
        phase = progress[0] if progress else None
        if recheck or inbound:
            content += '<h2>Почтовая сверка</h2>'
            content += '<p>' + ' · '.join(
                health.status_html(protocol, health.status(mail, protocol, now))
                for protocol in ('smtp', 'imap')
            ) + '</p>'
            if phase == 'running':
                content += '<p role="status">Идёт сверка INBOX и импорта в EspoCRM.</p>'
                self.refresh_seconds = 2
            elif phase == 'failed':
                content += '<p role="alert">Обнаружена ошибка · запустите сверку повторно.</p>'
            else:
                checked = health.timestamp(inbound.get('last_success'))
                current = inbound
                if phase == 'done' and 'last_success' not in progress[1]:
                    current = progress[1]
                message = self.inbound_result(current)
                if current.get('status') == 'OK' and (not checked or not checked <= now <= checked + FRESH):
                    message = 'Требуется действие · обновите почтовую сверку.'
                content += '<p role="status">' + esc(message) + '</p>'
                if ((inbound.get('checkpoint') or {}).get('broken_history')
                        and inbound.get('reason') != 'inbound_history_discontinuity'):
                    content += '<p>В контрольной точке зафиксирован разрыв истории INBOX.</p>'
            if recheck and not self.refresh_seconds and not getattr(self.server, 'maintenance', False):
                content += self.form('/autonomous/recheck-inbound', 'Проверить почту', confirm=False)
            proposal = inbound.get('recovery_preview')
            if inbound.get('reason') == 'inbound_crm_email_coverage_mismatch':
                gaps = inbound.get('import_coverage', {})
                content += '<p>Расхождения импорта · ' + esc(' · '.join(
                    f'{key} {value}' for key, value in gaps.items() if value)) + '</p>'
            if proposal and phase not in {'running', 'failed'}:
                checked = proposal['checked_at']
                content += '<p>Сверка · ' + observed(checked) + '</p><ul>'
                baseline = proposal['baseline']
                content += f'<li>UIDVALIDITY {esc(baseline["uidvalidity"])} · UIDNEXT {esc(baseline["uidnext"])}</li>'
                for title, key in (('INBOX', 'counts'), ('Архив CRM', 'archive_counts'),
                                   ('Покрытие импорта', 'import_coverage')):
                    metrics = ' · '.join(f'{key} {value}' for key, value in proposal[key].items())
                    content += '<li>' + esc(title + ' · ' + metrics) + '</li>'
                content += f'<li>Адресов с постоянной недоставкой · {esc(proposal["permanent_stop_addresses"])}</li></ul>'
                if proposal['unscoped_hold']:
                    content += '<p>Есть неоднозначные сообщения без привязки к организации. Общий HOLD сохранится.</p>'
                checked_at = health.timestamp(checked)
                if (checked_at and checked_at <= now <= checked_at + FRESH
                        and not getattr(self.server, 'maintenance', False)):
                    recovery_form = True
                    content += (
                        '<form method="post" action="/autonomous/recover-inbound">'
                        f'<input type="hidden" name="csrf" value="{esc(self.server.csrf_token)}">'
                        f'<input type="hidden" name="version" value="{esc(json.dumps(recovery_version(inbound)))}">'
                        f'<label>Оператор <input name="operator" value="{esc(operator)}" required maxlength="120"></label>'
                        '<label><input type="checkbox" name="confirm" value="yes" required> '
                        'Я проверил доступные свидетельства и принимаю риск утраченных сообщений, '
                        'включая возможные ответы, отказы и недоставки.</label>'
                        '<button>Подтвердить новую контрольную точку</button></form>')
                else:
                    content += '<p>Подтверждение доступно в обычном режиме после свежей сверки.</p>'
        if history := inbound.get('recovery_history'):
            content += '<details><summary>История восстановлений</summary><ul>'
            for entry in reversed(history):
                baseline = entry['baseline']
                content += '<li>' + esc(
                    f"{entry['operator']} · {observed(entry['accepted_at'])} · "
                    f"UIDVALIDITY {baseline['uidvalidity']} · UIDNEXT {baseline['uidnext']}") + '</li>'
            content += '</ul></details>'

        checked = health.timestamp(report.get('crm_checked_at'))
        crm_age = observed(report.get('crm_checked_at'))
        if checked and (now - checked > autonomous.INTERVAL
                        or 'counts' not in report):
            crm_age += ' · данные устарели'
        content += '<p>Последняя успешная сверка CRM: ' + crm_age + '</p>'
        content += '<p>Последняя попытка проверки почты: ' + observed(mail.get('attempted_at')) + '</p>'
        next_check = health.timestamp(report.get('next_check_at'))
        if next_check and getattr(self.server, 'autonomous_enabled', False):
            content += f"<p>Следующая сверка около {next_check.astimezone(ZoneInfo('Europe/Moscow')):%d.%m %H:%M} МСК</p>"
        mail_ok = True
        for protocol in ('smtp', 'imap'):
            status = health.status(mail, protocol, now)
            mail_ok &= status == 'OK'
            when = observed(mail.get(protocol, {}).get('checked_at'))
            last_ok = observed(mail.get(protocol, {}).get('last_ok'))
            content += f'<p>{protocol.upper()} · {esc(status)} · проверка {when} · последний успех {last_ok}</p>'
        counts = report.get('counts', {})
        actions = report.get('actions', [])
        current_actions = [action for action in actions if mail_ok and
                           (until := health.timestamp(action.get('evidence_valid_until'))) and now <= until]
        if len(current_actions) != len(actions):
            content += '<p role="status">Предпросмотр устарел. Требуется новая сверка входящих, допуска и почты.</p>'
        ready = {stage: sum(action['stage'] == stage for action in current_actions)
                 for stage in report.get('ready', {})}
        if mode == 'read-only':
            counts = {key: counts[key] for key in ('primary_sent',) if key in counts}
        for label, value in (('Подтверждённые первые Sent', counts.get('primary_sent')),
                             ('Подтверждённые вторые Sent', counts.get('second_sent')),
                             ('Подтверждённые третьи Sent', counts.get('third_sent')),
                             ('Готово в предпросмотре · вторые', ready.get('legal_red_team')),
                             ('Готово в предпросмотре · третьи', ready.get('final_offer')),
                             ('Сверенные комплекты материалов', report.get('materials_ready'))):
            content += f'<p>{label} · {esc(value if value is not None else "—")}</p>'
        content += '<p>Sent подтверждает отправку по данным CRM. Доставка проверяется отдельно.</p>'
        holds = report.get('holds', {})
        if holds:
            content += '<details><summary>HOLD · ' + str(sum(holds.values())) + '</summary><ul>'
            content += ''.join(f'<li>{esc(reason)} · {count}</li>' for reason, count in holds.items())
            content += '</ul></details>'
        if current_actions:
            content += '<details><summary>Предпросмотр действий и версии материалов</summary><ul>'
            for action in current_actions:
                materials = ', '.join(f"{item['role']} {item['version']}" +
                                      (' (проверка просрочена)' if item.get('review_overdue') else '')
                                      for item in action['attachments'])
                slot = health.timestamp(action['slot_utc']).astimezone(ZoneInfo('Europe/Moscow'))
                content += f"<li>{esc(action['stage'])} · {slot:%d.%m %H:%M} МСК · {esc(materials)}</li>"
            content += '</ul></details>'
        content += ('<p>Для включения записи требуются подтверждённая блокировка отправителя, '
                    'сверка входящих и приёмка черновиков и вложений в тестовом EspoCRM.</p>')
        if (self.command == 'GET' and getattr(self.server, 'autonomous_enabled', False)
                and not recovery_form and self.refresh_seconds is None):
            self.refresh_seconds = int(autonomous.INTERVAL.total_seconds())
        self.html(content, http_status)

    def service(self):
        content = '<h1>Служебное</h1><p class="lead">Задания, диагностика и сохранённые технические материалы.</p>'
        for url, title in (('/second-touch', 'Второе касание'), ('/autonomous', 'Автономный цикл'), ('/jobs', 'Журнал заданий и прогресс'), ('/settings', 'Настройки и диагностика'),
                           ('/reports', 'Все технические отчёты и PDF'), ('/organizations', 'Организации и контакты'),
                           ('/mentions', 'Упоминания в аудитах'), ('/analysis?analysis_errors=yes', 'Ошибки анализа')):
            if getattr(self.server, 'crm_repeat_state', None):
                if url == '/autonomous':
                    continue
                if url == '/second-touch':
                    title = 'Повторные касания'
            content += '<p>' + link(url, title) + '</p>'
        self.html(content)

    def followup_page(self):
        self.followup_nonce = secrets.token_urlsafe(24)
        try:
            from daily_call_plan import plan_html
            content = plan_html(self, self.server.state_dir) + self.server.followup.html(self)
            content = content.replace('</caption><thead>', '</caption><colgroup>'
                                      + '<col>' * 8 + '</colgroup><thead>', 1)
            content = re.sub(r'<td>(Высокий|Средний|Низкий)<br>([^<]*)</td>',
                             r'<td><span>\1</span><div class="fu-reason">\2</div></td>', content)
            self.html(content + '''<style>
#followup .table-scroll { width:100%; max-width:100%; overflow-x:auto; }
#followup table.fu-table { table-layout:fixed; width:1560px; min-width:1560px; }
#followup table.fu-table th, #followup table.fu-table td {
    box-sizing:border-box; height:60px; padding:8px 12px; font-size:14px; line-height:20px;
    vertical-align:middle; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;
    overflow-wrap:normal; word-break:normal;
}
#followup table.fu-table th:nth-child(n) { width:auto; }
#followup table.fu-table col:nth-child(1) { width:260px; }
#followup table.fu-table col:nth-child(2) { width:150px; }
#followup table.fu-table col:nth-child(3), #followup table.fu-table col:nth-child(4) { width:145px; }
#followup table.fu-table col:nth-child(5) { width:190px; }
#followup table.fu-table col:nth-child(6) { width:110px; }
#followup table.fu-table col:nth-child(7) { width:300px; }
#followup table.fu-table col:nth-child(8) { width:260px; }
#followup .fu-reason {
    display:-webkit-box; -webkit-box-orient:vertical; -webkit-line-clamp:2;
    max-height:36px; overflow:hidden; white-space:normal; overflow-wrap:anywhere;
    font-size:13px; line-height:18px;
}
#followup .fu-links, #followup .fu-status {
    overflow:hidden; text-overflow:ellipsis; white-space:nowrap;
}
#followup .fu-table .fu-open { font-size:14px; line-height:20px; white-space:nowrap; padding:6px 10px; }
</style>''')
        finally:
            self.followup_nonce = None

    def collect_page(self):
        self.csv_import_form = True
        try:
            return super().collect_page()
        finally:
            self.csv_import_form = False

    def import_csv_page(self):
        from email.parser import BytesParser
        from email.policy import default
        from control_csv_import import MAX_BYTES, import_csv
        import csv
        if not self.valid_local_request() or self.origin_rejection():
            self.reject_post(403, 'local_host_required', 'invalid_origin_or_host')
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            kind = self.headers.get('Content-Type', '')
            if (not 0 < length <= MAX_BYTES + 16384 or self.headers.get('Transfer-Encoding')
                    or len(self.headers.get_all('Content-Length', [])) != 1
                    or not kind.startswith('multipart/form-data;') or '\r' in kind or '\n' in kind):
                raise ValueError('Недопустимый размер или формат загрузки')
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError('Загрузка не завершена')
            message = BytesParser(policy=default).parsebytes(
                b'Content-Type: ' + kind.encode('ascii') + b'\r\nMIME-Version: 1.0\r\n\r\n' + raw)
            parts = list(message.iter_parts())
            if message.defects or len(parts) != 2 or any(p.defects or p.is_multipart() for p in parts):
                raise ValueError('Некорректная форма загрузки')
            fields = {p.get_param('name', header='content-disposition'): p for p in parts}
            if set(fields) != {'csrf', 'csv'}:
                raise ValueError('Некорректные поля формы')
            token = fields['csrf'].get_payload(decode=True)
            if not token or not hmac.compare_digest(token, self.server.csrf_token.encode()):
                self.reject_post(403, 'csrf_invalid', 'csv_csrf_invalid')
                return
            def snapshot():
                data = self.index()
                jobs = getattr(self.server, 'jobs', None)
                known = set(data.get('existing_domains', ()))
                if jobs:
                    known.update(key[1] for key in jobs.analysis_history())
                from control_csv_import import complete_domains
                roots = [(self.server.results_dir, True), (self.server.parser_dir, False),
                         (self.server.state_dir / 'csv-imports', False)]
                if jobs:
                    roots.extend((jobs.state_dir / job['id'], False) for job in jobs.list()
                                 if job['kind'] == 'parser-v3' and job['status'] == 'succeeded')
                known.update(complete_domains(roots))
                return {**data, 'existing_domains': known, 'domain_index_complete': True}
            added, skipped, errors = import_csv(fields['csv'].get_payload(decode=True),
                self.server.state_dir / 'csv-imports', snapshot)
            self.html('<h1>Импорт CSV</h1><p>Обработано: ' + str(added + skipped + len(errors))
                + ' · Добавлено: ' + str(added) + ' · Дубликаты: '
                + str(skipped) + ' · Ошибки: ' + str(len(errors)) + '</p>'
                + ('<p>Ошибки в строках: ' + ', '.join(map(str, errors[:30])) + '</p>' if errors else '')
                + link('/organizations', 'Открыть организации') + ' · ' + link('/analysis', 'Перейти к анализу'))
        except (ValueError, UnicodeError, OSError, csv.Error) as exc:
            self.log_error('CSV import failed: %s: %r', type(exc).__name__, str(exc))
            safe_reasons = {
                'Недопустимый размер или формат загрузки', 'Загрузка не завершена',
                'Некорректная форма загрузки', 'Некорректные поля формы',
                'CSV должен быть непустым и не больше 2 МБ',
                'Некорректные или повторяющиеся заголовки CSV',
                'Неполный набор столбцов универсального CSV',
                'Нужны столбцы «Организация»/«Название» и «Официальный сайт»/«Сайт»',
                'Допускается не больше 2000 строк',
                'Индекс организаций неполон; импорт остановлен для защиты от дублей',
                'Достигнут предел существующего CSV-индекса',
            } | {'Неоднозначный столбец: ' + column for column in
                 ('Организация', 'Официальный сайт', 'Email', 'Телефон', 'Отрасль', 'Исходная карточка')}
            if isinstance(exc, UnicodeError):
                reason = 'Не удалось прочитать загрузку в кодировке UTF-8 или заголовок формы в ASCII.'
            elif isinstance(exc, PermissionError):
                reason = 'Недостаточно прав для доступа к локальному CSV-индексу.'
            elif isinstance(exc, OSError):
                reason = 'Ошибка доступа или записи локального CSV-индекса. Обратитесь к администратору.'
            elif isinstance(exc, csv.Error):
                reason = 'Не удалось разобрать CSV: проверьте разделители, кавычки и длину полей.'
            else:
                reason = str(exc) if str(exc) in safe_reasons else 'Недопустимые данные импорта. Подробности в серверном журнале.'
            self.html('<h1>Импорт не выполнен</h1><p role="alert">' + esc(reason)
                + '</p><p>Проверьте CSV UTF-8, размер до 2 МБ, '
                'не более 2000 строк и полноту локального индекса. Для универсального CSV нужны столбцы '
                'id,name,website,email,phone,city,industry,source_url,http_status,site_status,final_url,checked_at.</p>'
                + link('/collect', 'Вернуться к сбору'), 400)

    def mailing_schedule_dialog(self):
        settings = self.server.mailing.load_settings()
        content = '<button type="button" id="mailing-schedule-open">График рассылки</button>'
        content += '<dialog id="mailing-schedule" aria-labelledby="mailing-schedule-title" style="max-width:640px;width:calc(100% - 48px);max-height:85vh;overflow:auto;border:0;border-radius:12px;padding:24px">'
        content += '<h2 id="mailing-schedule-title">График новых КП</h2><form method="post" action="/mailing">'
        content += '<input type="hidden" name="csrf" value="' + esc(self.server.csrf_token) + '">'
        content += '<label>Интервал, минут <input type="number" name="interval_minutes" min="5" max="120" required value="' + str(settings['interval_minutes']) + '"></label>'
        content += '<fieldset><legend>Дни отправки</legend>'
        for day, label in enumerate(('Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс'), 1):
            content += '<label><input type="checkbox" name="weekdays" value="' + str(day) + '"' + (' checked' if day in settings['weekdays'] else '') + '> ' + label + '</label> '
        content += '</fieldset>'
        for key, label in (('start_time', 'Начало'), ('end_time', 'Окончание (не включается)')):
            content += '<label>' + label + ' <input type="time" name="' + key + '" required value="' + esc(settings[key]) + '"></label> '
        content += '<input type="hidden" name="timezone" value="Europe/Moscow"><span>Время московское</span>'
        content += '<button>Сохранить расписание</button> <button type="button" id="mailing-schedule-close">Закрыть без сохранения</button></form><p>Только будущие назначения. Уже назначенные и отправленные письма сохраняют свой график.</p></dialog>'
        return content

    def mailing_page(self, message='', status=200):
        from control_mailing_view import panel
        query = parse_qs(urlsplit(self.path).query)
        touch = {'2': 2, '3': 3}.get(query.get('touch', [''])[0], 1)
        content = '<h1>Рассылка</h1>'
        if message:
            content += '<p role="status">' + esc(message) + '</p>'
        if touch == 1:
            try:
                content += self.mailing_schedule_dialog()
            except ValueError as exc:
                content += '<p role="alert">' + esc(exc) + '</p>'
                status = 400
        self.followup_nonce = secrets.token_urlsafe(24)
        content += panel(self, touch)
        if touch == 1 and 'status' in query:
            content += '<details open><summary>Подробности очереди</summary>' + self.server.mailing.html(
                details=True, status=query['status'][0]) + '</details>'
        content += '''<script nonce="''' + self.followup_nonce + '''">
(() => {
  const dialog = document.getElementById('mailing-schedule');
  if (!dialog) return;
  document.getElementById('mailing-schedule-open').addEventListener('click', () => dialog.showModal());
  document.getElementById('mailing-schedule-close').addEventListener('click', () => dialog.close());
  dialog.addEventListener('close', () => dialog.querySelector('form').reset());
})();
</script>'''
        try:
            self.html(content, status)
        finally:
            self.followup_nonce = None

    def do_GET(self):
        if not self.valid_local_request():
            self.respond_json(403, {'error': 'local_host_required'})
            return
        path = urlsplit(self.path).path
        if attachment := re.fullmatch(r'/mailing/repeats/([0-9a-f]{64})/([0-2])\.pdf', path):
            return self.crm_repeat_pdf(*attachment.groups())
        if path == '/mailing/repeats':
            return self.crm_repeat_page()
        if match := re.fullmatch(r'/mailing/repeats/candidate/([A-Za-z0-9_-]{1,64})(?:/(original\.pdf|stress-test\.pdf|internal\.html))?', path):
            return self.second_touch_technical(*match.groups(), crm_only=True)
        if getattr(self.server, 'crm_repeat_state', None) and (
            attachment := re.fullmatch(r'/second-touch/([0-9a-f]{64})/([0-2])\.pdf', path)
        ):
            return self.crm_repeat_pdf(*attachment.groups())
        if path == '/second-touch':
            return self.second_touch_admission()
        if match := re.fullmatch(r'/second-touch/candidate/([A-Za-z0-9_-]{1,64})(?:/(original\.pdf|internal\.pdf|internal\.html|checklist\.html|client\.pdf|legal\.html))?', path):
            return self.second_touch_candidate(*match.groups())
        if getattr(self.server, 'local_crm_repeat', False):
            if path == '/':
                self.crm_repeat_page()
            else:
                self.respond_json(404, {'error': 'not_found'})
            return
        if getattr(self.server, 'maintenance', False):
            if path == '/followup':
                self.html('<h1>Контроль КП</h1><p>Раздел требует обращения к CRM.</p>', 503)
                return
            if path == '/api/status':
                self.respond_json(200, {'service': 'LexRadar Control Center', 'status': 'ok',
                                        'mode': 'maintenance', 'analysis_enabled': False,
                                        'mailing_enabled': False})
                return
        if path == '/operation-results':
            self.operation_results()
        elif re.fullmatch(r'/jobs/[0-9a-f]{32}', path) and (jobs := getattr(self.server, 'jobs', None)) and (
                row := jobs.get(path.rsplit('/', 1)[-1])) and row['kind'] == 'crm-batch':
            self.crm_batch_page(row['id'])
        elif getattr(self.server, 'crm_repeat_state', None) and path.startswith('/autonomous'):
            self.html('<h1>Страница недоступна</h1>', 404)
        elif match := re.fullmatch(r'/second-touch/candidate/([A-Za-z0-9_-]{1,64})/technical(?:/(original\.pdf|stress-test\.pdf|internal\.html))?', path):
            self.second_touch_technical(*match.groups())
        elif match := re.fullmatch(r'/second-touch/([0-9a-f]{64})(?:/([01])\.pdf)?', path):
            self.second_touch_page(*match.groups())
        elif path == '/autonomous':
            self.autonomous_page()
        elif path == '/industry-reviews':
            self.html(self.industry_reviews())
        elif match := re.fullmatch(r'/industry-reviews/([A-Z]+)/([0-9]{1,18})\.pdf', path):
            try:
                raw = Reviews(self.server.state_dir).get(match[1], int(match[2]))
            except (OSError, ValueError, sqlite3.Error):
                self.respond_json(404, {'error': 'industry_review_pdf_unavailable'})
            else:
                self.respond(200, raw, 'application/pdf')
        elif path == '/followup':
            self.followup_page()
        elif path == '/mailing/status.json':
            from control_mailing_view import snapshot_status
            self.respond_json(200, snapshot_status(self.server))
        elif path == '/mailing/summary.json':
            mailing = self.server.mailing
            self.respond_json(200, dict(mailing.summary(), mail_health=mailing.health_html()))
        elif path == '/mailing':
            self.mailing_page()
        elif path == '/service':
            self.service()
        elif path == '/holds':
            self.holds_page()
        elif path == '/crm':
            self.path = '/proposals?select=remaining'
            self.proposals_page()
        elif path == '/proposals':
            self.proposals_page()
        elif path == '/crm/preview':
            self.crm_selection_preview()
        elif path.startswith('/crm/batch/'):
            self.crm_batch_page(path.removeprefix('/crm/batch/'))
        elif path.startswith('/proposal-files/'):
            self.proposal_file(path)
        else:
            super().do_GET()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--results-dir', type=Path, default=Path.cwd())
    parser.add_argument('--parser-dir', type=Path, default=DEFAULT_PARSER_DIR)
    parser.add_argument('--port', type=int, default=8080)
    parser.add_argument('--maintenance', action='store_true',
                        help='disable operational writes and CRM workers unless read-only preview is enabled')
    parser.add_argument('--autonomous-preview', action='store_true',
                        help='periodic read-only CRM reconciliation')
    parser.add_argument('--autonomous-evidence', type=Path,
                        help='reviewed P0.7 bundle for periodic dry-run')
    parser.add_argument('--crm-repeat-preview', type=Path, metavar='STATE_DIR',
                        help='show the isolated CRM repeat-touch snapshot in maintenance mode')
    parser.add_argument('--crm-repeat-simulation', action='store_true',
                        help='run the GET-only repeat scheduler every five minutes')
    parser.add_argument('--confirm-second-touch-draft-contract', action='store_true',
                        help='enable manual Draft creation after accepting the staging contract')
    parser.add_argument('--test-crm-repeat', action='store_true',
                        help='prepare a read-only repeat-touch preview from the working CRM on port 8081')
    args = parser.parse_args()
    if args.crm_repeat_simulation and (args.autonomous_preview or args.crm_repeat_preview or args.test_crm_repeat):
        parser.error('--crm-repeat-simulation requires its own preview mode')
    if args.test_crm_repeat:
        if args.autonomous_preview or args.autonomous_evidence or args.crm_repeat_preview:
            parser.error('--test-crm-repeat uses its own isolated snapshot')
        from tempfile import TemporaryDirectory

        from control_second_touch import Blocked, Hold, prepare_local_crm_preview

        with ThreadingHTTPServer(('127.0.0.1', 8081), MVPHandler) as server, \
                TemporaryDirectory(prefix='lexradar-crm-repeat-') as directory:
            server.local_crm_repeat = True
            server.crm_repeat_state = Path(directory)
            try:
                prepare_local_crm_preview(server.crm_repeat_state)
            except (Blocked, Hold, OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
                detail = str(exc) if isinstance(exc, (Blocked, Hold)) else type(exc).__name__
                print('HOLD · ' + detail, flush=True)
            print('Приёмка повторных касаний: http://127.0.0.1:8081/second-touch', flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
        return
    if args.crm_repeat_preview and (not args.maintenance or args.autonomous_preview):
        parser.error('--crm-repeat-preview requires --maintenance without --autonomous-preview')
    if args.autonomous_evidence and not args.autonomous_preview:
        parser.error('--autonomous-evidence requires --autonomous-preview')
    if not 1 <= args.port <= 65535:
        parser.error('port must be between 1 and 65535')
    with ThreadingHTTPServer(('127.0.0.1', args.port), MVPHandler) as server:
        server.results_dir = args.results_dir.absolute()
        server.parser_dir = args.parser_dir.absolute()
        server.state_dir = (args.crm_repeat_preview or Path(__file__).resolve().parent / '.control-center-state').resolve()
        server.csrf_token = secrets.token_urlsafe(32)
        server.catalog = Catalog(server.results_dir, server.parser_dir)
        server.workflow_lock = threading.Lock()
        server.workflow_cache = None
        server.workflow_generation = 0
        server.workflow_refreshing = False
        server.workflow_refresh_error = None
        server.maintenance = args.maintenance
        server.second_touch_draft_confirmed = args.confirm_second_touch_draft_contract
        server.crm_repeat_state = server.state_dir if args.crm_repeat_simulation else args.crm_repeat_preview
        from control_inbound import CONFIG, SNAPSHOT
        from control_mail_health import read as read_snapshot

        server.autonomous_enabled = not args.crm_repeat_simulation and not args.maintenance and (
            args.autonomous_preview or (server.state_dir / CONFIG).is_file()
            or bool(read_snapshot(server.state_dir / SNAPSHOT).get("initial")))
        if not args.maintenance or (server.state_dir / 'jobs.sqlite3').exists():
            server.jobs = MVPJobs(server.state_dir, server.parser_dir, server.results_dir,
                                  read_only=args.maintenance)
        server.followup = Followup(server.state_dir)
        server.mailing = Mailing(server.state_dir)
        # Prime the read-only snapshot before accepting requests.
        warmer = MVPHandler.__new__(MVPHandler)
        warmer.server = server
        warmer.path = '/'
        warmer.command = 'GET'
        warmer.workflow()
        if not args.maintenance:
            def refresh_snapshot():
                while not server.followup.stop.wait(60):
                    with server.workflow_lock:
                        if server.workflow_refreshing:
                            continue
                        server.workflow_refreshing = True
                        generation = getattr(server, 'workflow_generation', 0)
                    warmer._refresh_workflow(generation)

            threading.Thread(target=refresh_snapshot, name='workflow-snapshot', daemon=True).start()
            server.mailing.start(resume_transfers=warmer.resume_crm_transfers)
            server.followup.start()
        else:
            print('Режим технического обслуживания', flush=True)
        if not args.maintenance and (server.autonomous_enabled or (server.state_dir / CONFIG).is_file()
                                     or (server.state_dir / SNAPSHOT).is_file()):
            from control_autonomous import InboundRecheck, start
            server.inbound_recheck = InboundRecheck(server.state_dir)
            if server.autonomous_enabled:
                start(server.state_dir, args.autonomous_evidence, server.followup.stop,
                      recheck=server.inbound_recheck, preview=args.autonomous_preview)
        if not args.maintenance or args.crm_repeat_simulation:
            from control_second_touch import (
                Blocked, Hold, JOURNALS, OPERATOR_EVIDENCE, RepeatPreviewAPI, SCHEDULE_INTERVAL,
                https_crm_url, schedule_cycle,
            )

            from control_mailing_view import Refresh
            server.repeat_refresh = Refresh()

            def refresh_repeats():
                refresh = server.repeat_refresh
                while not server.followup.stop.is_set():
                    refresh.begin(SCHEDULE_INTERVAL)
                    failed = False
                    try:
                        origin = os.environ.get('LEXRADAR_SCHEDULED_REPEAT_CRM_ORIGIN')
                        schedule_cycle(RepeatPreviewAPI(https_crm_url(origin) if origin else None),
                                       server.state_dir, server.state_dir / OPERATOR_EVIDENCE, JOURNALS,
                                       periodic=True, execute_simulation=True)
                    except (Blocked, Hold, OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
                        failed = True
                        print('Сверка повторов недоступна · ' + type(exc).__name__, file=sys.stderr, flush=True)
                    finally:
                        refresh.finish(failed, SCHEDULE_INTERVAL)
                    while not server.followup.stop.is_set() and refresh.waiting():
                        pass

            threading.Thread(target=refresh_repeats, name='crm-repeat-simulation', daemon=True).start()
        print(f'LexRadar Control Center: http://127.0.0.1:{args.port}', flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.followup.stop.set()
            server.mailing.close()
            if hasattr(server, 'jobs'):
                server.jobs.close()


if __name__ == '__main__':
    main()
