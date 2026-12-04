import unittest
from copy import deepcopy
from control_followup import ensure_call_task


class FakeAPI:
    def __init__(self):
        self.tasks = []
        self.posts = 0
        self.fail = False
        self.active = True
        self.metadata = True
        self.acl = {'table': {'Task': {'create': 'yes'}}, 'assignmentPermission': 'all'}
        self.email = dict(id='email1', parentType='Account', parentId='account1',
                          status='Sent', dateSent='2026-11-06 21:30:00')

    def request(self, method, route, payload=None):
        if route == 'App/user':
            return {'acl': self.acl}
        if route == 'Metadata':
            fields = {k: {} for k in ('account', 'name', 'description', 'parent', 'assignedUser', 'dateEnd', 'status')}
            fields['parent'] = {'type': 'linkParent', 'entityList': ['Account']}
            fields['status']['options'] = ['Not Started']
            return {'entityDefs': {'Task': {'fields': fields if self.metadata else {}}}}
        if route.startswith('User?'):
            return {'list': [dict(id='admin1', userName='admin', isActive=self.active)], 'total': 1}
        if route.startswith('Task?'):
            return {'list': deepcopy(self.tasks), 'total': len(self.tasks)}
        if method == 'POST':
            self.posts += 1
            self.tasks.append(dict(payload, id='task1'))
            if self.fail:
                raise OSError('response lost')
            return self.tasks[0]
        raise AssertionError(route)

    def get(self, entity, identifier):
        if entity == 'Email':
            return deepcopy(self.email)
        if entity == 'Account':
            return dict(id='account1', name='Организация', phoneNumber='+7 999 123-45-67')
        return self.tasks[0]


class TaskTest(unittest.TestCase):
    def setUp(self):
        self.api = FakeAPI()
        self.row = dict(id='email1', account_id='account1')
        self.email = deepcopy(self.api.email)
        self.saved = []

    def run_task(self):
        ensure_call_task(self.api, self.row, self.email, lambda: self.saved.append(deepcopy(self.row)))

    def test_create_and_repeat(self):
        self.run_task()
        self.run_task()
        self.assertEqual(self.api.posts, 1)
        self.assertEqual(self.row['task_id'], 'task1')
        task = self.api.tasks[0]
        self.assertEqual(task['dateEnd'], '2026-11-10 21:30:00')
        self.assertEqual(task['assignedUserId'], 'admin1')
        self.assertEqual(task['parentId'], 'account1')
        self.assertEqual(task['parentType'], 'Account')
        self.assertNotIn('accountId', task)
        self.assertEqual(self.row['task_post_id'], 'task1')
        self.assertEqual(self.row['task_intent'], self.saved[0]['task_intent'])
        self.assertIn('07.11.2026 00:30 МСК', task['description'])
        self.assertIn('/#Email/view/email1', task['description'])
        self.assertNotIn('task_id', self.saved[0])
        self.assertIn('task_intent', self.saved[0])

    def test_unknown_post_recovery(self):
        self.api.fail = True
        with self.assertRaises(OSError):
            self.run_task()
        self.run_task()
        self.assertEqual(self.api.posts, 1)
        self.assertEqual(self.row['task_id'], 'task1')
        # Recovery preserves a manually completed task and does not require create ACL.
        self.row.pop('task_id')
        self.api.tasks[0]['status'] = 'Completed'
        self.api.acl = {}
        self.run_task()
        self.assertEqual(self.api.tasks[0]['status'], 'Completed')
        self.assertEqual(self.api.posts, 1)

    def test_unknown_absent_never_reposts(self):
        for intent in (True, False, None, {}, ''):
            self.row['task_intent'] = intent
            with self.assertRaisesRegex(ValueError, 'повтор запрещён'):
                self.run_task()
        self.assertEqual(self.api.posts, 0)
        self.row.pop('task_intent')
        self.row['id'] = self.email['id'] = '6ae97b4789921f041'
        with self.assertRaisesRegex(ValueError, 'повтор запрещён'):
            self.run_task()
        self.assertEqual(self.api.posts, 0)

    def test_unknown_metadata_structure(self):
        request = self.api.request
        for metadata in ({}, {'scopes': {'Task': {}}}, {'entityDefs': None},
                         {'entityDefs': {'Task': {'fields': []}}}):
            with self.subTest(metadata=metadata):
                self.api.request = lambda method, route, payload=None: metadata if route == 'Metadata' else request(method, route, payload)
                with self.assertRaisesRegex(ValueError, 'не означает отсутствия Task'):
                    self.run_task()
                self.assertEqual(self.api.posts, 0)

    def test_metadata_readonly_account_and_invalid_options(self):
        request = self.api.request
        metadata = request('GET', 'Metadata')
        fields = metadata['entityDefs']['Task']['fields']
        fields['account'] = {'type': 'link', 'readOnly': True,
                             'customizationReadOnlyDisabled': True}
        self.api.request = lambda method, route, payload=None: metadata if route == 'Metadata' else request(method, route, payload)
        fields['parent']['readOnly'] = True
        with self.assertRaisesRegex(ValueError, 'readOnly у полей parent'):
            ensure_call_task(self.api, self.row, self.email, lambda: self.fail('save'), apply=False)
        fields['parent']['readOnly'] = False
        for attribute in ('parentType', 'parentId'):
            fields[attribute] = {'readOnly': True}
            with self.assertRaisesRegex(ValueError, attribute):
                ensure_call_task(self.api, self.row, self.email, lambda: self.fail('save'), apply=False)
            del fields[attribute]
        fields['parent']['entityList'] = ['Contact']
        with self.assertRaisesRegex(ValueError, 'linkParent с Account'):
            ensure_call_task(self.api, self.row, self.email, lambda: self.fail('save'), apply=False)
        fields['parent']['entityList'] = ['Account']
        fields['status']['options'] = 'Not Started'
        with self.assertRaisesRegex(ValueError, 'status.options'):
            ensure_call_task(self.api, self.row, self.email, lambda: self.fail('save'), apply=False)
        fields['status']['options'] = ['Not Started']
        self.assertEqual(ensure_call_task(self.api, self.row, self.email,
                                         lambda: self.fail('save'), apply=False), 'READY')
        self.assertEqual(self.api.posts, 0)
        self.assertNotIn('task_intent', self.row)
        self.run_task()
        self.assertEqual(self.api.tasks[0]['parentId'], 'account1')
        self.assertEqual(self.api.tasks[0]['parentType'], 'Account')
        self.assertNotIn('accountId', self.api.tasks[0])
        self.row.pop('task_id')
        self.run_task()
        self.assertEqual(self.api.posts, 1)

    def test_metadata_unavailable(self):
        request = self.api.request
        def unavailable(method, route, payload=None):
            if route == 'Metadata':
                raise PermissionError('GET blocked')
            return request(method, route, payload)
        self.api.request = unavailable
        with self.assertRaisesRegex(ValueError, 'GET Metadata недоступен; схема не проверена'):
            self.run_task()
        self.assertEqual(self.api.posts, 0)

    def test_recovery_rejects_other_account(self):
        self.api.tasks = [dict(id='task1', accountId='other',
                               description='LexRadar followup Email/email1\nexisting')]
        with self.assertRaisesRegex(ValueError, 'изменена привязка'):
            self.run_task()
        self.assertEqual(self.api.posts, 0)
        self.api.tasks = [dict(id='task1', accountId='account1',
                               description='LexRadar followup Email/email10\nother Email')]
        with self.assertRaisesRegex(ValueError, 'изменена привязка'):
            self.run_task()
        self.api.tasks *= 2
        with self.assertRaisesRegex(ValueError, 'неоднозначный'):
            self.run_task()
        self.assertEqual(self.api.posts, 0)

    def test_unconfirmed_conditions(self):
        for field, value in [('status', 'Draft'), ('dateSent', None), ('dateSent', '2099-01-01 00:00:00'), ('parentId', 'other')]:
            with self.subTest(field=field):
                original = self.email.copy()
                self.email[field] = value
                with self.assertRaises(ValueError):
                    self.run_task()
                self.email = original
        for field in ('active', 'metadata'):
            setattr(self.api, field, False)
            with self.assertRaises(ValueError):
                self.run_task()
            setattr(self.api, field, True)
        for acl in ({}, {'table': None}, {'table': {'Task': None}},
                    {'table': {'Task': {'create': 'no'}}, 'assignmentPermission': 'all'},
                    {'table': {'Task': {'create': 'yes'}}, 'assignmentPermission': 'team'}):
            with self.subTest(acl=acl):
                self.api.acl = acl
                with self.assertRaisesRegex(ValueError, 'POST запрещён'):
                    self.run_task()
                self.assertNotIn('task_intent', self.row)
        self.api.acl = {'table': {'Task': {'create': 'yes'}}, 'assignmentPermission': 'all'}
        self.api.email['parentId'] = 'changed'
        with self.assertRaisesRegex(ValueError, 'Email изменён'):
            self.run_task()
        self.assertNotIn('task_intent', self.row)
        self.assertEqual(self.api.posts, 0)


if __name__ == '__main__':
    unittest.main()
