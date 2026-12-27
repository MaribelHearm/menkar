"""Acceptance responses reproduced offline; no provider credentials or requests."""
import json
import unittest

import httpx

from menkar.backends import Backends
from menkar.config import Settings
from menkar.quota import parse_usage

SAMPLE = {'key': {'usage': 336, 'limit': None},
          'account': {'current_plan': 'Researcher', 'plan_usage': 336, 'plan_limit': 1000}}


class TavilyAcceptance(unittest.IsolatedAsyncioTestCase):
    async def test_all_endpoints_use_bearer_header_without_body_or_query_key(self):
        seen = []

        def handle(request):
            seen.append((request.method, request.url.path))
            self.assertEqual(request.headers['Authorization'], 'Bearer test-tavily-key')
            self.assertNotIn('test-tavily-key', str(request.url))
            if request.content:
                self.assertNotIn('api_key', json.loads(request.content))
                self.assertNotIn(b'test-tavily-key', request.content)
            return httpx.Response(200, json=SAMPLE if request.url.path == '/usage' else {'results': []})

        backend = Backends(Settings(tavily_keys=['test-tavily-key']), httpx.MockTransport(handle))
        await backend.tavily_search('query', 3)
        await backend.tavily_extract(['https://example.com'])
        await backend.map_tavily('https://example.com', 3, False)
        quota = await backend.quota.refresh(backend)
        self.assertEqual(seen, [('POST', '/search'), ('POST', '/extract'), ('POST', '/map'), ('GET', '/usage')])
        self.assertEqual(quota['tavily']['remaining'], 664)

    def test_account_plan_fallback_without_paygo_fields(self):
        result = parse_usage('tavily', SAMPLE)
        self.assertEqual((result['status'], result['used'], result['limit'], result['remaining']),
                         ('known', 336, 1000, 664))
        # Account usage can differ from the individual key's usage.
        result = parse_usage('tavily', {**SAMPLE, 'key': {'usage': 20, 'limit': None}})
        self.assertEqual(result['used'], 336)
        self.assertEqual(result['remaining'], 664)

    def test_key_limit_takes_priority_including_zero(self):
        for used, limit, remaining in [(20, 100, 80), (20, 0, 0), (120, 100, 0)]:
            with self.subTest(limit=limit, used=used):
                result = parse_usage('tavily', {**SAMPLE, 'key': {'usage': used, 'limit': limit}})
                self.assertEqual((result['used'], result['limit'], result['remaining']), (used, limit, remaining))

    def test_existing_paygo_and_account_cap_are_preserved(self):
        account = {'plan_usage': 1000, 'plan_limit': 1000, 'paygo_usage': 10, 'paygo_limit': 100}
        self.assertEqual(parse_usage('tavily', {'key': {'usage': 1000, 'limit': None}, 'account': account})['remaining'], 90)
        self.assertEqual(parse_usage('tavily', {'key': {'usage': 20, 'limit': 200}, 'account': account})['remaining'], 180)

    def test_incomplete_unknown_formats_do_not_invent_balance(self):
        for data in ({}, {'key': {'usage': 336, 'limit': None}},
                     {'account': {'plan_limit': 1000}}, {'account': {'plan_usage': 336}}):
            self.assertEqual(parse_usage('tavily', data)['status'], 'unknown')
