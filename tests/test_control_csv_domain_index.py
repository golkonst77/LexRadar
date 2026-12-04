import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from control_csv_import import complete_domains, import_csv


class DomainIndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.history = self.root / 'history'
        self.imports = self.root / 'imports'
        self.history.mkdir()
        self.imports.mkdir()
        self.raw = 'Организация;Официальный сайт;Телефон;Email;Исходная карточка\nClinic;https://clinic.ru/;;;\n'.encode()

    def snapshot(self):
        return dict(leads=[], reports=[], warnings=2, domain_index_complete=True,
                    existing_domains=complete_domains([(self.history, True), (self.imports, False)]))

    def test_complete_history_beyond_ui_limits_allows_import(self):
        for number in range(530):
            (self.history / str(number)).mkdir()
        source = self.history / '529' / 'organizations.json'
        source.write_text(json.dumps(dict(audience='internal_only', rows=[
            dict(id='old', name='Old', website='https://old-clinic.ru/')])) )
        (self.history / '529' / 'audit.json').write_text(json.dumps(dict(
            schema_version='primary-audit-0.1', target_url='https://audited.ru/',
            organizations=[dict(id='other', name='Other', websites=['https://other.ru/'])])))
        self.assertTrue({'audited.ru', 'other.ru'} <= self.snapshot()['existing_domains'])
        # A malformed PDF is irrelevant to the domain index.
        (self.history / 'proposal.pdf').write_bytes(b'broken PDF')
        self.assertIn('old-clinic.ru', self.snapshot()['existing_domains'])
        self.assertEqual(import_csv(self.raw, self.imports, self.snapshot), (1, 0, []))
        old = self.raw.replace(b'clinic.ru', b'old-clinic.ru')
        self.assertEqual(import_csv(old, self.imports, self.snapshot), (0, 1, []))

    def test_incomplete_index_blocks_without_writing_csv(self):
        source = self.history / 'audit.json'
        source.write_text('{bad json')
        with self.assertRaisesRegex(ValueError, 'Индекс организаций неполон'):
            import_csv(self.raw, self.imports, self.snapshot)
        self.assertEqual(list(self.imports.glob('*.csv')), [])
        source.unlink()
        source.write_text('{}')
        with patch('control_results.read_file', side_effect=PermissionError('denied')):
            with self.assertRaisesRegex(ValueError, 'Индекс организаций неполон'):
                import_csv(self.raw, self.imports, self.snapshot)
        with self.assertRaises(ValueError):
            complete_domains([(self.root / 'missing', True)])
        with self.assertRaisesRegex(ValueError, 'Индекс организаций неполон'):
            import_csv(self.raw, self.imports,
                       lambda: dict(leads=[], warnings=0, domain_index_complete=False))

    def test_repeated_import_does_not_duplicate(self):
        self.assertEqual(import_csv(self.raw, self.imports, self.snapshot), (1, 0, []))
        self.assertEqual(import_csv(self.raw, self.imports, self.snapshot), (0, 1, []))
        self.assertEqual(len(list(self.imports.glob('*.csv'))), 1)
