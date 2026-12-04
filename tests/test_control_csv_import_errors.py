"""Handler-only checks: importer is mocked; no server or data writes."""
import csv
import io
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from control_mvp import MVPHandler


class CSVImportErrorTest(unittest.TestCase):
    def test_safe_reason_and_server_log(self):
        known = 'Индекс организаций неполон; импорт остановлен для защиты от дублей'
        for error, expected in (
                (ValueError(known), known),
                (ValueError('Неоднозначный столбец: Email'), 'Неоднозначный столбец: Email'),
                (PermissionError(13, 'secret-token', '/private/index.csv'), 'Недостаточно прав'),
                (OSError('secret-token /private/index.csv'), 'Ошибка доступа или записи'),
                (UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'secret-token'), 'кодировке UTF-8'),
                (csv.Error('secret-token /private/index.csv'), 'разделители'),
                (ValueError('<script>secret-token /private/index.csv</script>'), 'Недопустимые данные')):
            with self.subTest(error=type(error).__name__, expected=expected):
                raw = (b'--test\r\nContent-Disposition: form-data; name="csrf"\r\n\r\n'
                       b'token\r\n--test\r\nContent-Disposition: form-data; name="csv"; '
                       b'filename="test.csv"\r\n\r\nmocked\r\n--test--\r\n')
                headers = Message()
                headers['Content-Length'] = str(len(raw))
                headers['Content-Type'] = 'multipart/form-data; boundary=test'
                handler = SimpleNamespace(
                    headers=headers, rfile=io.BytesIO(raw),
                    server=SimpleNamespace(csrf_token='token', state_dir=Path('/unused')),
                    valid_local_request=lambda: True, origin_rejection=lambda: False,
                    html=Mock(), log_error=Mock())
                with patch('control_csv_import.import_csv', side_effect=error) as importer:
                    MVPHandler.import_csv_page(handler)
                importer.assert_called_once()
                page, status = handler.html.call_args.args
                self.assertEqual(status, 400)
                self.assertIn(expected, page)
                for private in ('secret-token', '/private/', 'Traceback', '<script>'):
                    self.assertNotIn(private, page)
                handler.log_error.assert_called_once_with(
                    'CSV import failed: %s: %r', type(error).__name__, str(error))
