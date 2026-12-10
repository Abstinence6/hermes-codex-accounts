import json
import unittest
from uuid import UUID
from unittest.mock import patch
import httpx
import test_accounts as fixtures


class ResetTests(unittest.TestCase):
    setUp = fixtures.AccountsTest.setUp
    tearDown = fixtures.AccountsTest.tearDown
    list_accounts = fixtures.AccountsTest.list_accounts

    def test_reset_unavailable_never_posts_or_changes_local_status(self):
        self.list_accounts()

        before = self.auth.read_bytes()
        methods = []
        def transport(req):
            methods.append(req.method)
            return httpx.Response(200, json={'rate_limit_reset_credits': {'available_count': 0}})
        with patch('httpx.Client', return_value=httpx.Client(transport=httpx.MockTransport(transport))):
            self.assertIn('not requested', self.command('reset 1', session_key='test'))
        self.assertEqual(['GET'], methods)
        self.assertEqual(before, self.auth.read_bytes())

    def test_reset_stale_index_and_unauthorized_owner_do_not_request(self):
        self.list_accounts()
        self.rows.reverse()
        self.rows[0]['priority'], self.rows[1]['priority'] = 0, 1
        self.auth.write_text(json.dumps(self.store))
        with patch('httpx.Client', side_effect=AssertionError('must not contact provider')):
            self.assertIn('changed', self.command('reset 1', session_key='test'))
            self.assertIn('owner', self.command('reset 1', platform='telegram', session_id='s'))

    def test_reset_refuses_missing_view_index_token_and_untrusted_route(self):
        with patch('httpx.Client') as client:
            self.assertIn('changed or expired', self.command('reset 1', session_key='test'))
            self.list_accounts()
            self.assertIn('Invalid account index', self.command('reset 9', session_key='test'))
            self.assertEqual(self.plugin.USAGE, self.command('reset 1 confirm deadbeef', session_key='test'))
            for fields in ({'access_token': ''}, {'base_url': 'http://chatgpt.com/backend-api/codex'},
                           {'base_url': 'https://example.invalid/backend-api/codex'}):
                with self.subTest(fields=fields):
                    self.rows[0] = {**self.rows[0], 'access_token': 'fake-token-one', **fields}
                    self.auth.write_text(json.dumps(self.store))
                    before = self.auth.read_bytes()
                    self.list_accounts()
                    self.assertIn('missing token or unsupported route', self.command('reset 1', session_key='test'))
                    self.assertEqual(before, self.auth.read_bytes())
            client.assert_not_called()

    def test_credit_without_exhaustion_never_posts(self):
        self.list_accounts()
        before = self.auth.read_bytes()
        methods = []
        def transport(req):
            methods.append(req.method)
            return httpx.Response(200, json={'rate_limit_reset_credits': {'available_count': 1},
                                            'rate_limit': {'primary_window': {'used_percent': 50}}})
        with patch('httpx.Client', return_value=httpx.Client(transport=httpx.MockTransport(transport))):
            self.assertIn('not requested', self.command('reset 1', session_key='test'))
        self.assertEqual(['GET'], methods)
        self.assertEqual(before, self.auth.read_bytes())

    def test_uncertain_provider_post_is_not_retried(self):
        self.list_accounts()
        before = self.auth.read_bytes()
        methods = []
        def transport(req):
            methods.append(req.method)
            if req.method == 'POST':
                raise httpx.ReadTimeout('synthetic timeout')
            return httpx.Response(200, json={'rate_limit_reset_credits': {'available_count': 1},
                                            'rate_limit': {'primary_window': {'used_percent': 100}}})
        with patch('httpx.Client', return_value=httpx.Client(transport=httpx.MockTransport(transport))):
            self.assertIn('Do not blindly retry', self.command('reset 1', session_key='test'))
        self.assertEqual(['GET', 'POST'], methods)
        self.assertEqual(before, self.auth.read_bytes())

    def test_provider_reset_immediately_reads_back_nth_account(self):
        self.list_accounts()
        before = self.auth.read_bytes()
        calls = []
        redemptions = []
        payload = {'rate_limit': {'primary_window': {'used_percent': 100}}, 'rate_limit_reset_credits': {'available_count': 1}}
        def transport(req):
            calls.append((req.method, req.headers['authorization']))
            if req.method == 'POST':
                redemptions.append(json.loads(req.content)['redeem_request_id'])
            return httpx.Response(200, json={'code': 'reset'} if req.method == 'POST' else payload)
        client = httpx.Client(transport=httpx.MockTransport(transport))
        with patch('httpx.Client', return_value=client):
            output = self.command('reset 2', session_key='test')
        self.assertNotIn(' confirm ', output)
        self.assertEqual({}, self.command.pending)
        self.assertIn('Provider confirmed', output)
        self.assertEqual([('GET', 'Bearer fake-token-two'), ('POST', 'Bearer fake-token-two'), ('GET', 'Bearer fake-token-two')], calls)
        self.assertEqual(1, len(redemptions))
        self.assertEqual(4, UUID(redemptions[0]).version)
        self.assertEqual(before, self.auth.read_bytes())
