"""Bounded CSV import into the existing Parser CSV reader; no jobs or network."""
import csv
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import tempfile

from control_analysis import target
from control_leads import CSV_HEADERS, load_leads

MAX_BYTES = 2_000_000
MAX_ROWS = 2000
IMPORT_HEADERS = {'id', 'name', 'website', 'email', 'phone', 'city', 'industry',
                  'source_url', 'http_status', 'site_status', 'final_url', 'checked_at'}
ALIASES = {
    'Организация': ('Организация', 'Название', 'название', 'company_name', 'name'),
    'Официальный сайт': ('Официальный сайт', 'Сайт', 'сайт', 'website'),
    'Email': ('Email', 'email'),
    'Телефон': ('Телефон', 'телефон', 'phone'),
    'Отрасль': ('Отрасль', 'отрасль', 'industry'),
    'Исходная карточка': ('Исходная карточка', 'source_url', 'source_card'),
}


def parse_csv(raw):
    if not raw or len(raw) > MAX_BYTES:
        raise ValueError('CSV должен быть непустым и не больше 2 МБ')
    text = raw.decode('utf-8-sig')
    delimiter = csv.Sniffer().sniff(text[:8192], delimiters=';,\t').delimiter
    reader = csv.DictReader(io.StringIO(text, newline=''), delimiter=delimiter, strict=True)
    headers = reader.fieldnames or []
    if (not headers or len(headers) > 64 or len(headers) != len(set(headers))
            or any(not h or len(h) > 200 for h in headers)):
        raise ValueError('Некорректные или повторяющиеся заголовки CSV')
    if 'name' in headers and not IMPORT_HEADERS <= set(headers):
        raise ValueError('Неполный набор столбцов универсального CSV')
    mapping = {}
    for key, aliases in ALIASES.items():
        matches = [h for h in headers if h in aliases]
        if len(matches) > 1:
            raise ValueError('Неоднозначный столбец: ' + key)
        if matches:
            mapping[key] = matches[0]
    if not {'Организация', 'Официальный сайт'} <= mapping.keys():
        raise ValueError('Нужны столбцы «Организация»/«Название» и «Официальный сайт»/«Сайт»')
    accepted, errors = [], []
    for number, row in enumerate(reader, 2):
        if number > MAX_ROWS + 1:
            raise ValueError('Допускается не больше 2000 строк')
        try:
            if None in row or any(v is None or len(v) > 4000 or
                    any(ord(c) < 32 and c not in '\r\n\t' for c in v) for v in row.values()):
                raise ValueError()
            item = {k: v.strip() for k, v in row.items()}
            item.update({key: row[column].strip() for key, column in mapping.items()})
            if not item['Организация'] or len(item['Организация']) > 300:
                raise ValueError()
            url = item['Официальный сайт']
            url, host = target(url if '://' in url else 'https://' + url)
            if not all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', p) for p in host.split('.')):
                raise ValueError()
            item['Официальный сайт'] = 'https://' + host + '/'
            for key in CSV_HEADERS:
                item.setdefault(key, '')
            for email in item['Email'].split('|') if item['Email'] else []:
                if not re.fullmatch(r'[^\s@;,|]+@[^\s@;,|]+\.[^\s@;,|]+', email.strip()):
                    raise ValueError()
            for phone in item['Телефон'].split('|') if item['Телефон'] else []:
                if (not re.fullmatch(r"[+\d\s().,;#'/-]{5,200}", phone.strip())
                        or not 5 <= len(re.sub(r'\D', '', phone)) <= 15):
                    raise ValueError()
            if 'id' in row:
                item['external_id'] = row['id'].strip()
            # Imported labels never grant an audit/CRM status.
            if item.get('Статус скрининга'):
                item['CSV:Статус скрининга'] = item['Статус скрининга']
                item['Статус скрининга'] = ''
            accepted.append((host, item))
        except ValueError:
            errors.append(number)
    return accepted, errors


def complete_domains(roots):
    """Read every identity source; UI traversal budgets must not certify completeness.

    roots contains (directory, historical_results). Materials are never opened.
    Any unreadable source, unsupported schema or symlink fails closed.
    """
    from control_organizations import working_directory
    from control_results import read_file
    domains = set()

    def add(value):
        if value in ('', None):
            return
        domains.add(target(value)[1])

    def row_domains(row):
        if not isinstance(row, dict):
            raise ValueError('Invalid organization row')
        for key in ('website', 'official_website', 'target_url', 'Официальный сайт'):
            add(row.get(key))
        urls = row.get('websites', [])
        if not isinstance(urls, list):
            raise ValueError('Invalid organization websites')
        for url in urls:
            add(url)

    def walk_error(error):
        raise error

    try:
        for root, historical in roots:
            root = Path(root).absolute()
            if any(p.is_symlink() for p in (root, *root.parents)):
                raise ValueError('Symlink in domain index')
            # Missing configured sources cannot certify a complete index.
            root.stat()
            for directory, dirs, files in os.walk(root, followlinks=False, onerror=walk_error):
                relative = Path(directory).relative_to(root)
                dirs[:] = [d for d in dirs if not d.startswith('.') and
                           (not historical or working_directory(root, relative / d))]
                if any((Path(directory) / d).is_symlink() for d in dirs):
                    raise ValueError('Symlink in domain index')
                for name in files:
                    candidate = name == 'crm-candidates.json'
                    historical_json = historical and name in {'audit.json', 'organizations.json'}
                    parser_csv = not historical and name.endswith('.csv') and name not in {'results.csv', 'lexradar.csv'}
                    if not (candidate or historical_json or parser_csv):
                        continue
                    raw = read_file(root, relative / name)
                    if parser_csv:
                        reader = csv.DictReader(io.StringIO(raw.decode('utf-8-sig')), delimiter=';', strict=True)
                        headers = reader.fieldnames or []
                        if not CSV_HEADERS <= set(headers) or len(headers) != len(set(headers)):
                            raise ValueError('Unsupported Parser CSV')
                        for row in reader:
                            if None in row or any(v is None for v in row.values()) or not row['Организация'].strip():
                                raise ValueError('Invalid Parser row')
                            row_domains(row)
                    else:
                        data = json.loads(raw.decode('utf-8-sig'))
                        if candidate:
                            rows = data
                        else:
                            if not isinstance(data, dict):
                                raise ValueError('Invalid historical source')
                            if name == 'audit.json':
                                if data.get('schema_version') != 'primary-audit-0.1':
                                    raise ValueError('Unsupported audit schema')
                                add(data.get('target_url'))
                                rows = data.get('organizations')
                            else:
                                if data.get('audience') != 'internal_only':
                                    raise ValueError('Unsupported organization matrix')
                                rows = data.get('rows')
                        if not isinstance(rows, list):
                            raise ValueError('Invalid organization list')
                        for row in rows:
                            row_domains(row)
    except (OSError, ValueError, csv.Error, RecursionError) as exc:
        raise ValueError('Индекс организаций неполон; импорт остановлен для защиты от дублей') from exc
    return domains


def import_csv(raw, directory, snapshot):
    candidates, errors = parse_csv(raw)
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / '.import.lock').open('a') as lock:
        os.fchmod(lock.fileno(), 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = snapshot()
        saved, warnings = load_leads(directory)
        if ((warnings or data['warnings']) and data.get('domain_index_complete') is not True
                or data.get('domain_index_complete') is False):
            raise ValueError('Индекс организаций неполон; импорт остановлен для защиты от дублей')
        seen = set(data.get('existing_domains', ()))
        for record in data['leads'] + data.get('mentions', []) + saved:
            for url in record['websites']:
                try:
                    seen.add(target(url)[1])
                except ValueError:
                    continue
        seen.update(target(r['target'])[1] for r in data.get('reports', []) if r.get('target'))
        rows = []
        added = skipped = 0
        for host, row in candidates:
            if host in seen:
                skipped += 1
                continue
            seen.add(host)
            rows.append(row)
            added += 1
        if added:
            fields = sorted(set(CSV_HEADERS) | {k for row in rows for k in row})
            output = io.StringIO(newline='')
            writer = csv.DictWriter(output, fieldnames=fields, delimiter=';')
            writer.writeheader()
            writer.writerows(rows)
            encoded = output.getvalue().encode('utf-8-sig')
            exports = list(directory.glob('*.csv'))
            if (len(saved) + len(rows) > 20000 or len(encoded) > MAX_BYTES
                    or len(exports) >= 127
                    or sum(p.stat().st_size for p in exports) + len(encoded) > 30_000_000):
                raise ValueError('Достигнут предел существующего CSV-индекса')
            with tempfile.NamedTemporaryFile(dir=directory, delete=False) as tmp:
                name = Path(tmp.name)
                try:
                    tmp.write(encoded)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                    destination = directory / ('import-' + hashlib.sha256(encoded).hexdigest() + '.csv')
                    os.link(name, destination)
                finally:
                    name.unlink(missing_ok=True)
        return added, skipped, errors
