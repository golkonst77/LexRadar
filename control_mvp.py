"""Four-step Control Center using the existing queue, engines and saved data."""
import argparse
import fcntl
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from copy import copy, deepcopy
from contextlib import closing
from datetime import date, datetime, timezone
from collections import Counter
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from control_center import ControlHandler
from control_catalog import Catalog, domain
from control_jobs import Jobs
from control_leads import DEFAULT_PARSER_DIR, analysis_rows, merge_leads
from control_analysis import target, industry_round_robin
from control_pages import esc, link, crm_status, crm_entity_links
from control_enrichment import observation
from control_results import read_file
from control_mailing import Mailing, validate_settings
from control_followup import Followup, ID, call_available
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
                nav = NAV
                page = page[:start] + '<nav aria-label="Разделы центра управления">' + nav + page[end:]
            start = page.find('<footer>')
            end = page.find('</footer>', start)
            if start >= 0 and end >= 0:
                page = page[:start] + '<footer><p>Локальная панель · Статус рассылки — в разделе «Рассылка»</p>' + page[end:]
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
            self.workflow_snapshot = (created, getattr(self.server, 'workflow_refresh_error', None) is not None)
        self.workflow_observations = observations
        return result

    def _refresh_workflow(self, generation):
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
            created, refresh_failed = snapshot
            age = max(0, int(time.monotonic() - created))
            content = f'<p>Возраст снимка данных при загрузке страницы: {age} с.</p>' + content
            if refresh_failed:
                content = ('<p role="alert">Фоновое обновление не удалось. Показан последний '
                           'доступный снимок. Обновите страницу позже.</p>') + content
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
            for key, entry in prepared.items():
                binding = entry.get('network') or entry.get('binding') or {}
                result = entry.get('result', {})
                steps = entry.get('steps', {})
                if (key.removesuffix(':draft') != source and entry.get('source_id') != source
                        and (not isinstance(binding, dict) or domain(binding.get('website', '')) != host)):
                    continue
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
        if getattr(self.server, 'maintenance', False) and urlsplit(self.path).path != '/refresh':
            self.respond_json(503, {'error': 'maintenance_mode'})
            return
        self.invalidate_workflow()
        try:
            return self._do_POST()
        finally:
            self.invalidate_workflow()

    def _do_POST(self):
        if urlsplit(self.path).path == '/industry-reviews':
            return self.industry_review_post()
        if urlsplit(self.path).path == '/collect/import':
            return self.import_csv_page()
        if urlsplit(self.path).path not in {'/crm/preview', '/followup/action', '/followup/tasks', '/followup/plan', '/holds/retry', '/mailing', '/analysis/repass'}:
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
            crm_form = urlsplit(self.path).path == '/crm/preview'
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
        job_id = secrets.token_urlsafe(24)
        job = dict(selected=selected, total=len(offers), skipped=len(completed), articles=[],
                   current='', finished=False, failed=False)
        # shortcut: progress is process-local; durable CRM steps survive a service restart.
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
            content += '<details><summary>Полный протокол передачи</summary>'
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
            job['articles'].append((outcome, article, problem, operations))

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
        content = '<h1>От организаций к готовым предложениям</h1><p class="lead">Пройдите четыре шага. После CRM-экспорта письма попадают в очередь; отправка требует отдельного разрешения.</p><p>Показатели по всей доступной базе, включая исторический импорт; организации объединены по домену. Это не итоги последнего запуска.</p><div class="grid">'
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
        mailing = getattr(self.server, 'mailing', None)
        if mailing:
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
  refresh();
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

    def service(self):
        content = '<h1>Служебное</h1><p class="lead">Задания, диагностика и сохранённые технические материалы.</p>'
        for url, title in (('/jobs', 'Журнал заданий и прогресс'), ('/settings', 'Настройки и диагностика'),
                           ('/reports', 'Все технические отчёты и PDF'), ('/organizations', 'Организации и контакты'),
                           ('/mentions', 'Упоминания в аудитах'), ('/analysis?analysis_errors=yes', 'Ошибки анализа')):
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

    def mailing_page(self, message='', status=200):
        content = '<h1>Рассылка</h1>'
        if message:
            content += '<p role="status">' + esc(message) + '</p>'
        try:
            settings = self.server.mailing.load_settings()
        except ValueError as exc:
            self.html(content + '<p role="alert">' + esc(exc) + '</p>', 400)
            return
        content += '<button type="button" id="mailing-schedule-open">График рассылки</button>'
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
        content += '<label>Часовой пояс <input name="timezone" value="Europe/Moscow" readonly></label>'
        content += '<button>Сохранить расписание</button> <button type="button" id="mailing-schedule-close">Закрыть без сохранения</button></form><p>Только будущие назначения. Уже назначенные и отправленные письма сохраняют свой график.</p></dialog>'
        content += self.server.mailing.html(details=True, status=parse_qs(urlsplit(self.path).query).get('status', [''])[0])
        self.followup_nonce = secrets.token_urlsafe(24)
        content += '''<script nonce="''' + self.followup_nonce + '''">
(() => {
  const dialog = document.getElementById('mailing-schedule');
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
        if getattr(self.server, 'maintenance', False):
            if path == '/followup':
                self.html('<h1>Контроль КП</h1><p>Раздел требует обращения к CRM.</p>', 503)
                return
            if path == '/api/status':
                self.respond_json(200, {'service': 'LexRadar Control Center', 'status': 'ok',
                                        'mode': 'maintenance', 'analysis_enabled': False,
                                        'mailing_enabled': False})
                return
        if path == '/industry-reviews':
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
        elif path == '/mailing/summary.json':
            self.respond_json(200, self.server.mailing.summary())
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
                        help='serve saved data without writes or CRM requests')
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error('port must be between 1 and 65535')
    with ThreadingHTTPServer(('127.0.0.1', args.port), MVPHandler) as server:
        server.results_dir = args.results_dir.absolute()
        server.parser_dir = args.parser_dir.absolute()
        server.state_dir = Path(__file__).resolve().parent / '.control-center-state'
        server.csrf_token = secrets.token_urlsafe(32)
        server.catalog = Catalog(server.results_dir, server.parser_dir)
        server.workflow_lock = threading.Lock()
        server.workflow_cache = None
        server.workflow_generation = 0
        server.workflow_refreshing = False
        server.workflow_refresh_error = None
        server.maintenance = args.maintenance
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
            server.mailing.start(resume_transfers=warmer.resume_crm_transfers)
            server.followup.start()
        else:
            print('Режим технического обслуживания', flush=True)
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
