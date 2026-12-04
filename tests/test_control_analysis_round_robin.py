"""Queue ordering only: no worker, files, network or persistent database."""
import sqlite3
import threading
import unittest

from control_analysis import AnalysisJobs
from control_mvp import MVPJobs


class RoundRobinTest(unittest.TestCase):
    def test_interleaving_exhaustion_and_no_record_loss(self):
        records = [dict(id=str(i), name=f'{i:02}', websites=[f'https://org{i}.ru'],
                        row={'Отрасль': industry})
                   for i, industry in enumerate(['beauty'] * 3 + ['barber'] * 2 + ['construction'])]
        for cls in (AnalysisJobs, MVPJobs):
            with self.subTest(queue=cls.__name__):
                jobs = cls.__new__(cls)
                jobs.lock = threading.RLock()
                jobs.previews = {}
                jobs.db = sqlite3.connect(':memory:')
                jobs.db.row_factory = sqlite3.Row
                self.addCleanup(jobs.db.close)
                jobs.db.execute('CREATE TABLE jobs (id TEXT, kind TEXT, status TEXT, params TEXT)')
                _, preview = jobs.preview_analysis(list(reversed(records)))
                ids = [site['lead_id'] for site in preview['params']['sites']]
                self.assertEqual(ids, ['0', '3', '5', '1', '4', '2'])
                self.assertCountEqual(ids, [r['id'] for r in records])
                if cls is MVPJobs:
                    _, limited = jobs.preview_analysis(records, count=3, completed={'org3.ru'})
                    self.assertEqual([s['lead_id'] for s in limited['params']['sites']], ['0', '4', '5'])


if __name__ == '__main__':
    unittest.main()
