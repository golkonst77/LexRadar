import io
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import control_mvp
from control_jobs import Jobs


def request(server, method, path, body=b''):
    raw = (f'{method} {path} HTTP/1.0\r\nHost: localhost:8080\r\n'
           f'Content-Type: application/x-www-form-urlencoded\r\n'
           f'Content-Length: {len(body)}\r\n\r\n').encode() + body
    output = io.BytesIO()
    connection = SimpleNamespace(makefile=lambda *args: io.BytesIO(raw), sendall=output.write)
    with patch.object(control_mvp.MVPHandler, 'log_message'):
        control_mvp.MVPHandler(connection, ('127.0.0.1', 12345), server)
    headers, response = output.getvalue().split(b'\r\n\r\n', 1)
    return int(headers.split()[1]), response.decode()


class MaintenanceTest(unittest.TestCase):
    def run_main(self, root, maintenance, serve):
        server = SimpleNamespace(serve_forever=Mock(), server_port=8080)
        server.serve_forever.side_effect = lambda: serve(server)
        argv = ['control_mvp.py', '--parser-dir', str(root), '--results-dir', str(root)]
        if maintenance:
            argv.append('--maintenance')
        with (
            patch.object(sys, 'argv', argv),
            patch.object(control_mvp, '__file__', str(root / 'control_mvp.py')),
            patch.object(control_mvp, 'ThreadingHTTPServer') as factory,
            patch.object(control_mvp.secrets, 'token_urlsafe', return_value='test-token'),
            patch.object(control_mvp.Mailing, 'start') as mailing,
            patch.object(control_mvp.Followup, 'start') as followup,
            patch('src.lexradar.espo_export.API', side_effect=AssertionError('unexpected CRM request')),
            patch.object(Path, 'home', return_value=root),
            redirect_stdout(io.StringIO()),
        ):
            factory.return_value.__enter__.return_value = server
            control_mvp.main()
            server.serve_forever.assert_called_once()
            self.assertEqual(mailing.call_count, int(not maintenance))
            self.assertEqual(followup.call_count, int(not maintenance))

    def test_maintenance_serves_local_reads_and_refresh_without_state_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / '.control-center-state'
            with patch.object(Path, 'home', return_value=root):
                Jobs(state, root, root).close()
            db_path = state / 'jobs.sqlite3'
            with closing(sqlite3.connect(db_path)) as db, db:
                db.execute("INSERT INTO jobs(id,kind,status) VALUES('sample','parser-v3','queued')")
            before = {p.name: p.read_bytes() for p in state.iterdir()}

            def serve(server):
                self.assertEqual(server.jobs.get('sample')['status'], 'queued')
                with self.assertRaises(sqlite3.OperationalError):
                    server.jobs.db.execute("DELETE FROM jobs")
                for path in ('/', '/proposals', '/holds', '/crm/preview?lead=sample', '/mailing'):
                    status, html = request(server, 'GET', path)
                    self.assertEqual(status, 200, path)
                    self.assertIn('Режим технического обслуживания', html)
                self.assertEqual(request(server, 'GET', '/health')[0], 200)
                self.assertIn('"mode": "maintenance"', request(server, 'GET', '/api/status')[1])
                self.assertEqual(request(server, 'GET', '/followup?refresh=yes')[0], 503)

                cached = server.workflow_cache
                for path in ('/collect', '/collect/import', '/analysis', '/jobs/sample/cancel',
                             '/holds/retry', '/crm/preview', '/mailing', '/followup/tasks',
                             '/followup/plan', '/followup/action', '/unknown'):
                    self.assertEqual(request(server, 'POST', path, b'csrf=test-token&confirm=yes'),
                                     (503, '{"error": "maintenance_mode"}'))
                self.assertIs(server.workflow_cache, cached)
                self.assertEqual(request(server, 'POST', '/refresh', b'csrf=wrong&confirm=yes')[0], 403)
                self.assertEqual(request(server, 'POST', '/refresh', b'csrf=test-token&confirm=yes')[0], 303)
                self.assertIsNone(server.workflow_cache)
                self.assertEqual(request(server, 'GET', '/')[0], 200)
                self.assertIsNotNone(server.workflow_cache)

                with server.workflow_lock:
                    _, data, observations = server.workflow_cache
                    server.workflow_cache = (time.monotonic() - 6, data, observations)
                thread = threading.Thread
                refreshes = []

                def capture_refresh(*args, **kwargs):
                    refresh = thread(*args, **kwargs)
                    refreshes.append(refresh)
                    return refresh

                with patch.object(control_mvp.threading, 'Thread', side_effect=capture_refresh):
                    self.assertEqual(request(server, 'GET', '/')[0], 200)
                self.assertEqual(len(refreshes), 1)
                refreshes[0].join(timeout=5)
                self.assertFalse(refreshes[0].is_alive())
                self.assertFalse(server.workflow_refreshing)
                self.assertIsNone(server.workflow_refresh_error)
                self.assertEqual(server.jobs.get('sample')['status'], 'queued')

            self.run_main(root, True, serve)
            self.assertEqual({p.name: p.read_bytes() for p in state.iterdir()}, before)

    def test_normal_mode_starts_workers_and_keeps_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            def serve(server):
                self.assertIn('"mode": "confirmed_tasks"', request(server, 'GET', '/api/status')[1])
                self.assertNotIn('Режим технического обслуживания', request(server, 'GET', '/')[1])
                self.assertEqual(request(server, 'POST', '/crm/preview', b'csrf=test-token&stage=preview')[0], 200)

            self.run_main(Path(tmp), False, serve)


if __name__ == '__main__':
    unittest.main()
