"""Approved industry review revisions in the local Control Center state."""

import hashlib
import sqlite3
from calendar import monthrange
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

STATE_DIR = Path(__file__).resolve().parent / '.control-center-state'
REVIEW_CODES = ('MED', 'FIT', 'BEAUTY', 'BUILD', 'GENERAL')
INDUSTRIES = REVIEW_CODES + ('FITNESS', 'REALTY')  # Keep older publications accessible.
MAX_PDF = 10 * 1024 * 1024


def today():
    return datetime.now(ZoneInfo('Europe/Moscow')).date()


def review_due(day):
    year, month = divmod(day.year * 12 + day.month + 1, 12)
    return day.replace(year=year, month=month + 1,
                       day=min(day.day, monthrange(year, month + 1)[1]))


class Reviews:
    def __init__(self, state_dir):
        self.path = state_dir / 'industry-reviews.sqlite3'

    @contextmanager
    def connect(self, *, write=False):
        if write:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        mode = 'rwc' if write else 'ro'
        with closing(sqlite3.connect(self.path.resolve().as_uri() + '?mode=' + mode,
                                    uri=True, timeout=2)) as db, db:
            db.row_factory = sqlite3.Row
            if write:
                db.execute('BEGIN IMMEDIATE')
                db.execute('''CREATE TABLE IF NOT EXISTS reviews (
                    id INTEGER PRIMARY KEY, industry TEXT NOT NULL, version TEXT NOT NULL,
                    approved_on TEXT NOT NULL, checked_on TEXT NOT NULL,
                    active INTEGER NOT NULL, sha256 TEXT NOT NULL, pdf BLOB NOT NULL,
                    UNIQUE(industry, version))''')
                db.execute('''CREATE UNIQUE INDEX IF NOT EXISTS active_review
                    ON reviews(industry) WHERE active = 1''')
            yield db

    def list(self, *, archived=False):
        if not self.path.exists():
            return []
        with self.connect() as db:
            return db.execute('''SELECT id, industry, version, approved_on, checked_on, active, sha256
                FROM reviews WHERE active = 1 OR ? ORDER BY id DESC''', (archived,)).fetchall()

    @staticmethod
    def verified(row):
        if row is None:
            raise ValueError('Утверждённый PDF отсутствует.')
        pdf = row['pdf']
        if (not pdf.startswith(b'%PDF-') or len(pdf) > MAX_PDF
                or hashlib.sha256(pdf).hexdigest() != row['sha256']):
            raise ValueError('Проверка SHA-256 не пройдена.')
        return pdf

    def current(self, industry):
        row = self._get_row(industry)
        return row, self.verified(row)

    def get(self, industry, revision):
        return self.verified(self._get_row(industry, revision))

    def _get_row(self, industry, revision=None):
        if industry not in INDUSTRIES or not self.path.exists():
            raise ValueError('Утверждённый PDF отсутствует.')
        with self.connect() as db:
            row = db.execute('''SELECT * FROM reviews WHERE industry = ? AND
                ((? IS NULL AND active = 1) OR id = ?)''',
                             (industry, revision, revision)).fetchone()
            return row

    def update(self, industry, expected, *, version=None, pdf=None):
        if industry not in INDUSTRIES:
            raise ValueError('Неизвестная отрасль.')
        day = today().isoformat()
        with self.connect(write=True) as db:
            current = db.execute('SELECT id FROM reviews WHERE industry = ? AND active = 1',
                                 (industry,)).fetchone()
            if expected != (current['id'] if current else 0):
                raise ValueError('Действующая версия изменилась. Обновите страницу.')
            if pdf is None:
                self.verified(db.execute('SELECT * FROM reviews WHERE id = ?', (expected,)).fetchone())
                db.execute('UPDATE reviews SET checked_on = ? WHERE id = ?', (day, expected))
                return
            if (not version or len(version) > 40 or not version.isprintable()
                    or len(pdf) > MAX_PDF or not pdf.startswith(b'%PDF-')
                    or not pdf.rstrip().endswith(b'%%EOF')):
                raise ValueError('Укажите версию и выберите PDF размером до 10 МиБ.')
            if db.execute('SELECT 1 FROM reviews WHERE industry = ? AND version = ?',
                          (industry, version)).fetchone():
                raise ValueError('Эта версия уже зарегистрирована.')
            db.execute('UPDATE reviews SET active = 0 WHERE id = ?', (expected,))
            db.execute('''INSERT INTO reviews (industry, version, approved_on, checked_on, active, sha256, pdf)
                VALUES (?, ?, ?, ?, 1, ?, ?)''',
                       (industry, version, day, day, hashlib.sha256(pdf).hexdigest(), pdf))
