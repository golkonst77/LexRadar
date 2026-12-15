"""Schedule settings checks use temporary files only; no CRM or worker."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from control_mailing import Mailing, MOSCOW, UTC, load_settings, next_slot
from control_sales_dry_run import key_for
import control_second_touch as touch
from src.lexradar.espo_export import SENDER


class MailingSettingsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.path = self.directory / 'mailing-settings.json'
        self.queue = Mailing(self.directory)
        self.settings = load_settings(self.path)

    def slot(self, local, used=()):
        value = next_slot(datetime.fromisoformat(local).replace(tzinfo=MOSCOW), used, self.path)
        return datetime.fromisoformat(value).replace(tzinfo=UTC).astimezone(MOSCOW)

    def test_default_boundaries_and_weekend(self):
        for now, expected in [
                ('2026-11-09T08:00', '2026-11-09T09:00'),
                ('2026-11-09T08:50', '2026-11-09T09:15'),
                ('2026-11-09T17:34', '2026-11-09T17:45'),
                ('2026-11-09T17:35', '2026-11-10T09:00'),
                ('2026-11-14T18:00', '2026-11-16T09:00')]:
            with self.subTest(now=now):
                self.assertEqual(self.slot(now).isoformat(timespec='minutes')[:16], expected)
        self.assertFalse(self.path.exists())

    def test_intervals_and_occupied_tail(self):
        for interval in (5, 17, 30, 120):
            with self.subTest(interval=interval):
                self.queue.save_settings(dict(self.settings, interval_minutes=interval))
                occupied = datetime(2026, 11, 9, 9, 1, tzinfo=MOSCOW)
                slot = self.slot('2026-11-09T08:00', [occupied])
                self.assertGreaterEqual(slot - occupied, timedelta(minutes=interval))
                self.assertEqual((slot.hour * 60 + slot.minute - 540) % interval, 0)

    def test_weekdays_and_custom_window(self):
        self.queue.save_settings(dict(self.settings, weekdays=[7], start_time='10:07',
                                      end_time='10:38', interval_minutes=30))
        self.assertEqual(self.slot('2026-11-09T08:00').isoformat(), '2026-11-15T10:07:00+03:00')
        self.assertEqual(self.slot('2026-11-15T10:08').isoformat(), '2026-11-15T10:37:00+03:00')
        self.assertEqual(self.slot('2026-11-15T10:28').isoformat(), '2026-11-22T10:07:00+03:00')

    def test_save_reload_preserves_journals_and_rejects_invalid(self):
        journals = {name: '{"protected":true}' for name in
                    ('mailing.json', 'mailing-reschedule.json')}
        for name, value in journals.items():
            (self.directory / name).write_text(value)
        settings = dict(self.settings, interval_minutes=20, weekdays=[2, 4])
        self.queue.save_settings(settings)
        self.assertEqual(load_settings(self.path), settings)
        for name, value in journals.items():
            self.assertEqual((self.directory / name).read_text(), value)
        saved = self.path.read_bytes()
        for invalid in ({}, [], dict(settings, interval_minutes=True),
                        dict(settings, interval_minutes=4), dict(settings, interval_minutes=121),
                        dict(settings, weekdays=[]), dict(settings, weekdays=[0]),
                        dict(settings, weekdays=[True]), dict(settings, weekdays=[1, 1]),
                        dict(settings, start_time='9:00'), dict(settings, end_time='24:00'),
                        dict(settings, end_time='09:00'), dict(settings, timezone='UTC')):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.queue.save_settings(invalid)
            self.assertEqual(self.path.read_bytes(), saved)
            self.path.write_text(json.dumps(invalid))
            with self.assertRaises(ValueError):
                self.slot('2026-11-09T08:00')
            self.path.write_bytes(saved)
        self.path.write_text('{broken')
        with self.assertRaises(ValueError):
            self.slot('2026-11-09T08:00')

    def repeat_fixture(self):
        repeat = dict(id='repeat', status='Draft', dateSent=None, sendAt='2026-11-09 14:05:00',
                      parentType='Account', parentId='account', to='client@example.test',
                      modifiedAt='2026-11-08 10:00:00', attachmentsIds=['copy'], **{'from': SENDER})
        origin = 'https://staging.example.test/api/v1/'
        key = key_for('account', 'original', touch.Queue.LEGAL_RED_TEAM)
        path = self.directory / 'second-touch-transfer.json'
        path.write_text(json.dumps({key: dict(status='DRAFT_VERIFIED', target={'url': origin},
                                             steps={'email': {'id': 'repeat'},
                                                    'doc_email_attachment': {'id': 'copy'}})}))
        return repeat, origin, key, path

    def test_three_queue_tails_are_independent(self):
        repeat, origin, _, _ = self.repeat_fixture()
        first = dict(id='first', sendAt='2026-11-09 06:00:00')
        api = SimpleNamespace(base_url=origin, get=lambda *_: repeat)
        mailer = SimpleNamespace(API=SimpleNamespace(scheduled=lambda _: [first, repeat]),
                                 utc=lambda value: datetime.fromisoformat(value).replace(tzinfo=UTC))
        used, reserved = self.queue.first_touch_occupancy(api, mailer, {})
        now = datetime(2026, 11, 9, 8, tzinfo=MOSCOW)
        self.assertEqual(next_slot(now, used, self.path, reserved=reserved), '2026-11-09 06:15:00')
        repeat['attachmentsIds'] = []
        used, reserved = self.queue.first_touch_occupancy(api, mailer, {})
        self.assertEqual(next_slot(now, used, self.path, reserved=reserved), '2026-11-09 14:30:00')

        rows = [dict(email_id=stage, account_id=stage, recipient=stage + '@example.test',
                     stage=stage, status='READY', business_state='sent_1', token=stage,
                     evidence_valid_until=(now + timedelta(minutes=5)).isoformat(),
                     original_sent_at=(now - timedelta(days=6)).isoformat(), attach_original=False)
                for stage in (touch.Queue.LEGAL_RED_TEAM, touch.Queue.FINAL_OFFER)]
        report = dict(rows=rows, occupied=[first['sendAt'], repeat['sendAt']], primary_scope_verified=True,
                      repeat_occupied=[dict(stage=touch.Queue.LEGAL_RED_TEAM, slot=repeat['sendAt'])])
        planned = touch.simulate_schedule(report, {}, self.settings, now)
        second = planned['assignments']['legal_red_team:legal_red_team']
        third = planned['assignments']['final_offer:final_offer']
        self.assertEqual(second['slot'], '2026-11-09T17:20:00+03:00')
        self.assertEqual(third['slot'], '2026-11-09T09:10:00+03:00')
        self.assertEqual(touch.simulate_schedule({**report, 'occupied': [], 'repeat_occupied': []},
                                                 planned, self.settings, now)['assignments'],
                         planned['assignments'])

    def test_scheduled_repeat_uses_crm_stop_and_records_only_one_claim(self):
        repeat, origin, key, path = self.repeat_fixture()
        original = dict(id='original', status='Sent', dateSent='2026-11-01 10:00:00', sendAt=None,
                        messageId='<original@example.test>', parentType='Account', parentId='account',
                        to=repeat['to'], **{'from': SENDER})
        reply = dict(id='reply', status='Archived', dateSent=None, sendAt=None,
                     messageId='<reply@example.test>', repliedId='original', isAutoReply=False,
                     createdAt='2026-11-09 13:59:00', bodyPlain='Спасибо за письмо.',
                     **{'from': repeat['to']})
        emails = {row['id']: row for row in (original, repeat, reply)}
        entities = dict(Email=list(emails.values()), Account=[dict(id='account')], Task=[])

        def request(method, route):
            self.assertEqual(method, 'GET')
            if route == 'Metadata':
                return {'entityDefs': {name: {'fields': {}} for name in ('Account', 'Task')}}
            rows = entities[route.split('?')[0]]
            return dict(list=rows, total=len(rows))

        api = SimpleNamespace(base_url=origin, request=request, get=lambda _, eid: emails[eid].copy())
        initial = path.read_text()
        args = (api, self.directory, self.directory / 'evidence.json', (), 'repeat',
                repeat['sendAt'], repeat['modifiedAt'])
        with patch.object(touch, 'control_bindings', return_value=({'original': {'account_id': 'account'}}, [])), \
                patch.object(touch, 'live_observations', return_value={}):
            self.assertEqual(touch.scheduled_repeat_decision(*args[:4], 'first', *args[5:]), 'FIRST')
            self.assertEqual(touch.scheduled_repeat_decision(*args, enabled=True), 'CANCEL')
            self.assertEqual(json.loads(path.read_text())[key]['dispatch']['decision'], 'CANCEL')
            path.write_text(initial)
            ready = dict(rows=[dict(email_id='original', status='READY')], primary_scope_verified=True)
            with patch.object(touch, 'reconcile', return_value=ready):
                self.assertEqual(touch.scheduled_repeat_decision(*args), 'HOLD')
                self.assertEqual(touch.scheduled_repeat_decision(*args, enabled=True), 'HOLD')
                touch.set_repeat_enabled(self.directory, True)
                self.assertEqual(touch.scheduled_repeat_decision(*args), 'HOLD')
                self.assertEqual(touch.scheduled_repeat_decision(*args, enabled=True), 'HOLD')
                ready['rows'][0]['evidence_valid_until'] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
                self.assertEqual(touch.scheduled_repeat_decision(*args, enabled=True), 'HOLD')
                ready['rows'][0]['evidence_valid_until'] = (datetime.now(UTC) + timedelta(minutes=1)).isoformat()
                self.assertEqual(touch.scheduled_repeat_decision(*args, enabled=True), 'CLAIM')
                self.assertEqual(touch.scheduled_repeat_decision(*args, enabled=True), 'HOLD')


if __name__ == '__main__':
    unittest.main()
