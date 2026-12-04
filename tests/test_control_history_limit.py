import json
import sqlite3
import threading
import time
from unittest.mock import patch

import pytest

from control_jobs import Jobs


@pytest.fixture
def jobs():
    jobs = Jobs.__new__(Jobs)
    jobs.lock = threading.RLock()
    jobs.stopping = threading.Event()
    jobs.wake = threading.Event()
    jobs.parser_dir = jobs.results_dir = '/tmp'
    jobs.previews = {}
    jobs.db = sqlite3.connect(':memory:')
    jobs.db.row_factory = sqlite3.Row
    jobs.db.execute('CREATE TABLE jobs (id TEXT PRIMARY KEY, kind TEXT, status TEXT, created TEXT, started TEXT, ended TEXT, error TEXT, cancel INTEGER DEFAULT 0, params TEXT, result TEXT)')
    jobs.db.executemany('INSERT INTO jobs (id, kind, status) VALUES (?, ?, ?)',
                        [(f'old{i}', 'inspect-import', 'succeeded') for i in range(1000)])
    yield jobs
    jobs.db.close()


def preview(jobs, count=1):
    sites = [dict(domain=f'clinic{i}.ru') for i in range(count)]
    jobs.previews['token'] = dict(id='batch', time=time.monotonic(), analysis=True,
                                  params=dict(sites=sites, skipped=[]))
    return 'token'


def test_submissions_keep_history_over_1000(jobs):
    with patch('pathlib.Path.is_file', return_value=True), jobs.lock:
        identifier = jobs.submit('inspect-import')
        parent = jobs.submit_analysis(preview(jobs, 2))
        assert jobs.get(identifier)['status'] == 'queued'
        assert len(jobs.analysis_children(parent)) == 2
        assert len(jobs.list()) == 1004
        assert jobs.db.execute("SELECT count(*) FROM jobs WHERE status='succeeded'").fetchone()[0] == 1000


def test_queue_limit_and_shutdown_remain_enforced(jobs):
    with patch('pathlib.Path.is_file', return_value=True), jobs.lock:
        jobs.db.executemany('INSERT INTO jobs (id, kind, status, params) VALUES (?, ?, ?, ?)',
                            [(f'active{i}', 'analysis-site', 'pending', json.dumps({'domain': f'active{i}.ru'}))
                             for i in range(200)])
        with pytest.raises(ValueError, match='Очередь заполнена'):
            jobs.submit_analysis(preview(jobs))
        jobs.db.execute("DELETE FROM jobs WHERE status='pending'")
        jobs.stopping.set()
        with pytest.raises(ValueError, match='Сервер останавливается'):
            jobs.submit_analysis(preview(jobs))
        with pytest.raises(ValueError, match='Сервер останавливается'):
            jobs.submit('inspect-import')
