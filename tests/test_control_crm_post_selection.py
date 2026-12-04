"""Large CRM selection stays in POST; no server, CRM or workers."""
import io
from email.message import Message
from types import SimpleNamespace
import unittest
from urllib.parse import urlencode

from control_mvp import MVPHandler


class CRMPostSelectionTest(unittest.TestCase):
    def test_large_selection_preview_csrf_and_stale_confirmation(self):
        ids = [f'domain-{i:064x}' for i in range(1491)]
        offers = [dict(lead=dict(id=key, name=key, websites=['https://example.org'],
                                  email='office@example.org'),
                       saved={'contacts': []}, job={'id': key}) for key in ids]
        handler = MVPHandler.__new__(MVPHandler)
        handler.path = '/crm/preview'
        handler.server = SimpleNamespace(csrf_token='test-csrf')
        handler.valid_local_request = lambda: True
        handler.origin_rejection = lambda: None
        handler.workflow = lambda: ({'offers': offers}, [], {})
        handler.crm_availability = lambda data: {'networks': {}, 'remaining': ids}
        output = []
        rejected = []
        handler.html = lambda body, status=200: output.append((body, status))
        handler.reject_post = lambda *args: rejected.append(args)

        def post(stage, csrf='test-csrf'):
            body = urlencode({'csrf': csrf, 'stage': stage, 'lead': ids, 'mailing': ids}, doseq=True).encode()
            self.assertGreater(len(body), 16384)
            handler.headers = Message()
            handler.headers['Content-Length'] = str(len(body))
            handler.headers['Content-Type'] = 'application/x-www-form-urlencoded'
            handler.rfile = io.BytesIO(body)
            handler.do_POST()

        for offer in offers:
            offer.update(basis=[], latest_status='READY')
            offer['job'].update(ended='', created='')
        handler.workflow = lambda: ({'offers': offers, 'leads': []}, [],
                                    {'READY': 1491, 'REJECT': 0, 'HOLD': 0, 'ERROR': 0})
        handler.path = '/proposals?select=all'
        handler.proposals_page()
        self.assertIn('<form method="post" action="/crm/preview" id="crm-selection">', output[-1][0])
        self.assertIn('name="stage" value="preview"', output[-1][0])
        self.assertEqual(output[-1][0].count(' checked'), 2982)
        handler.path = '/crm/preview'
        post('preview')
        self.assertFalse(rejected)
        self.assertIn('Доступно READY с КП: 1491', output[-1][0])
        self.assertEqual(output[-1][0].count('name="lead"'), 1491)
        self.assertIn('<form method="post" action="/crm/preview">', output[-1][0])
        post('preview', csrf='wrong')
        self.assertEqual(rejected[-1][0], 403)
        handler.crm_availability = lambda data: {'networks': {}, 'remaining': ids[1:]}
        post('preview')
        self.assertNotIn('<button', output[-1][0])
        post('account')
        self.assertEqual(output[-1][1], 400)
        self.assertIn('Подтверждение отклонено', output[-1][0])


if __name__ == '__main__':
    unittest.main()
