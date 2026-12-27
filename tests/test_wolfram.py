"""Wolfram 多接口回退和四位转义解码。"""
import unittest
import httpx
from menkar.backends import Backends
from menkar.config import Settings
from menkar.context import Context
from menkar.wolfram import run_wolfram

def context(settings, handler):
    return Context(settings, Backends(settings, httpx.MockTransport(handler)))

class WolframEscapes(unittest.IsolatedAsyncioTestCase):
    async def test_all_text_modes_decode_four_hex_digits_without_changing_other_text(self):
        cases = [
            (r'\:ffe5669.21  (Chinese yuan)', '￥669.21  (Chinese yuan)'),
            (r'\:FFE5669.21', '￥669.21'),
            (r'\:ffe5\:20Ac\:03A9', '￥€Ω'),
            ('euro89.24', 'euro89.24'),
            ('4 and ￥669.21', '4 and ￥669.21'),
            (r'\:xyz1 \:123 \n', r'\:xyz1 \:123 \n'),
        ]
        for mode in ('short', 'llm', 'full_json', 'full_xml'):
            for raw, expected in cases:
                with self.subTest(mode=mode, raw=raw):
                    if mode == 'full_json':
                        response = httpx.Response(200, json={'queryresult': {'success': True, 'pods': [
                            {'id': 'Input', 'subpods': [{'plaintext': raw}]},
                            {'id': 'Result', 'primary': True, 'subpods': [{'plaintext': raw}]}]}})
                    elif mode == 'full_xml':
                        response = httpx.Response(200, text=(
                            '<queryresult><pod><subpod><plaintext>' + raw +
                            '</plaintext></subpod></pod></queryresult>'))
                    else:
                        response = httpx.Response(200, text=raw)
                    ctx = context(Settings(wolfram_appid='mock'), lambda request: response)
                    result = await run_wolfram(ctx, {'query': 'fixture', 'mode': mode.split('_')[0]})
                    self.assertTrue(result['ok'])
                    data = ctx.details['wolfram']
                    self.assertEqual(data['result'], expected)
                    if mode.startswith('full'):
                        for pod in data['pods']:
                            self.assertEqual(pod['plaintext'], [expected])
                    else:
                        self.assertEqual(data['raw_text'], expected)

    async def test_decoding_happens_before_preview_limit(self):
        ctx = context(Settings(wolfram_appid='mock'), lambda request: httpx.Response(200, text=r'\:ffe5' * 3001))
        result = await run_wolfram(ctx, {'query': 'fixture', 'mode': 'short'})
        self.assertEqual(ctx.details['wolfram']['result'], '￥' * 3000)


class WolframFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_auto_falls_back_after_short_501(self):
        def handler(request):
            if request.url.path == '/v1/result':
                return httpx.Response(501, text='not understood')
            return httpx.Response(200, text='computed response')
        ctx = context(Settings(wolfram_appid='fixture'), handler)
        out = await run_wolfram(ctx, {'query': 'hard query'})
        self.assertEqual(out['items'], [{'text': 'computed response'}])
        self.assertEqual(ctx.details['wolfram']['attempts'][0]['http_status'], 501)
        self.assertEqual(out['status'], 'partial')

    async def test_missing_appid_is_a_tool_error(self):
        with self.assertRaisesRegex(ValueError, 'WOLFRAM_ALPHA_APPID'):
            await run_wolfram(context(Settings(), lambda r: self.fail('no network')), {'query': 'x'})
