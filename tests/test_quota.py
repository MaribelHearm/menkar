"""密钥轮换、额度缓存和耗尽恢复；全部使用假的 HTTP。"""
import io
import json
import logging
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
import httpx
from menkar.backends import Backends
from menkar.config import Settings
from menkar.context import Context
from menkar.quota import QuotaState, TTL, FAILURE_TTL, key_id
from menkar.enhanced import run_search
from menkar.fetch import run_fetch
from menkar.mapping import run_map
from menkar.runner import execute

URL = 'https://93.184.215.14/page'
BODY = 'A factual paragraph with enough text for extraction. ' * 30

def ctx(handler, **settings):
    config = Settings(**settings)
    return Context(config, Backends(config, httpx.MockTransport(handler)))

def context(settings, handler, quota_path=None):
    return Context(settings, Backends(settings, httpx.MockTransport(handler), quota_path))

class QuotaTests(unittest.IsolatedAsyncioTestCase):
    async def test_cache_persists_unknown_and_refreshes_after_ten_minutes(self):
        seen=[]
        def handler(r):
            seen.append(r.url.host)
            if r.url.host=='api.tavily.com':return httpx.Response(200,json={'key':{'usage':25,'limit':1000}})
            if r.url.host=='api.firecrawl.dev':return httpx.Response(200,json={'data':{'remainingCredits':37,'billingPeriodEnd':'2026-11-05'}})
            return httpx.Response(503)
        with tempfile.TemporaryDirectory() as temp:
            settings=Settings(tavily_keys=['t'],firecrawl_keys=['f'],scrapedo_keys=['s'])
            b=Backends(settings,httpx.MockTransport(handler),Path(temp)/'quota.json')
            report=await b.quota.refresh(b)
            self.assertEqual(report['tavily']['remaining'],975);self.assertEqual(report['scrapedo']['status'],'unknown')
            b2=Backends(settings,httpx.MockTransport(handler),Path(temp)/'quota.json')
            await b2.quota.refresh(b2);self.assertEqual(len(seen),3)
            raw=json.loads(b2.quota.path.read_text())
            for entries in raw.values():
                for entry in entries.values():entry['checked_at']-=TTL+1
            b2.quota.path.write_text(json.dumps(raw))
            await b2.quota.refresh(b2);self.assertEqual(len(seen),6)

    async def test_402_marks_and_skips_key_until_refresh(self):
        used=[]
        def handler(r):
            if r.method=='GET':return httpx.Response(200,json={'key':{'usage':0,'limit':1000}})
            key=r.headers['authorization'].removeprefix('Bearer ');used.append(key)
            return httpx.Response(402) if key=='bad' else httpx.Response(200,json={'results':[]})
        b=ctx(handler,tavily_keys=['bad','good']).backends;b.tavily_pool._index=0
        await b.tavily_search('x',1);await b.tavily_search('y',1)
        self.assertEqual(used,['bad','good','good']);self.assertTrue(b.quota.exhausted('tavily','bad'))
        for entry in b.quota.entries['tavily'].values():entry['checked_at']-=TTL+1
        await b.quota.refresh(b);self.assertFalse(b.quota.exhausted('tavily','bad'))

    async def test_whole_provider_skipped_search_fetch_and_map(self):
        c=ctx(lambda r:self.fail(str(r.url)),tavily_keys=['t'],firecrawl_keys=['f'])
        c.backends.quota.mark_exhausted('tavily','t');c.backends.quota.mark_exhausted('firecrawl','f')
        out=await run_search(c,{'queries':['x'],'engines':['tavily','firecrawl']})
        self.assertEqual(out['error']['code'], 'QUOTA');self.assertEqual(out['coverage']['tavily']['status'],'failed')
        c.backends.fetch_direct=AsyncMock(return_value=('', 'direct:403', None,None,None))
        c.backends.fetch_scrapedo=AsyncMock(return_value=('', []));c.backends.wayback_snapshot=AsyncMock(return_value=None)
        out=await run_fetch(c,{'urls':[URL]})
        self.assertEqual([a['status'] for a in c.details['fetch'][URL]['attempts'][1:3]],['quota_exhausted']*2)
        c.backends.sitemap_links=AsyncMock(return_value=([{'url':URL}],[]))
        out=await run_map(c,{'url':URL});self.assertEqual(out['coverage']['sitemap']['status'],'ok')
        self.assertEqual([a['status'] for a in c.details['map']['attempts'][:2]],['quota_exhausted']*2)

    async def test_quota_unknown_does_not_prevent_normal_request(self):
        calls=[]
        def handler(r):
            calls.append(r.method)
            return httpx.Response(503) if r.method=='GET' else httpx.Response(200,json={'results':[{'url':URL}]})
        b=ctx(handler,tavily_keys=['t']).backends
        await b.quota.refresh(b)
        self.assertFalse(b.provider_exhausted('tavily'))
        self.assertTrue(await b.tavily_search('x',1));self.assertEqual(calls,['GET','POST'])

    async def test_quota_state_io_failure_is_nonblocking(self):
        b=ctx(lambda r:httpx.Response(200,json={'key':{'usage':1,'limit':10}}),tavily_keys=['t']).backends
        with patch.object(b.quota,'_persist',side_effect=OSError('read only')):
            report=await b.quota.refresh(b)
        self.assertEqual(report['tavily']['remaining'],9)
        self.assertEqual(report['warning'],'quota_state_write_failed')

    async def test_unwritable_state_keeps_402_mark_over_previous_snapshot(self):
        used=[]
        def handler(r):
            if r.method=='GET':
                return httpx.Response(200,json={'key':{'usage':0,'limit':1000}})
            key=r.headers['authorization'].removeprefix('Bearer ');used.append(key)
            return httpx.Response(402) if key=='bad' else httpx.Response(200,json={'results':[]})
        with tempfile.TemporaryDirectory() as temp:
            b=Backends(Settings(tavily_keys=['bad','good']),httpx.MockTransport(handler),Path(temp)/'quota.json')
            await b.quota.refresh(b)
            b.tavily_pool._index=0
            with patch.object(b.quota,'_persist',side_effect=OSError('disk full')):
                await b.tavily_search('x',1)
                await b.tavily_search('y',1)
                self.assertEqual(used,['bad','good','good'])
                self.assertTrue(b.quota.exhausted('tavily','bad'))
                self.assertEqual(b.quota.report()['tavily']['remaining'],1000)
            # A later successful usage refresh is allowed to clear the 402 mark.
            with patch('menkar.quota.TTL',0):
                await b.quota.refresh(b)
            self.assertFalse(b.quota.exhausted('tavily','bad'))

    async def test_documented_scrapedo_usage_and_tavily_account_limits(self):
        from menkar.quota import parse_usage
        self.assertEqual(parse_usage('scrapedo',{'RemainingMonthlyRequest':81})['remaining'],81)
        self.assertEqual(parse_usage('scrapedo',{'new-format':0})['status'],'unknown')
        data={'key':{'usage':1000,'limit':None},'account':{'plan_usage':1000,'plan_limit':1000,'paygo_usage':0,'paygo_limit':0}}
        self.assertEqual(parse_usage('tavily',data)['remaining'],0)

    async def test_scrapedo_rotates_exhausted_key_without_upgrading(self):
        keys=[]
        def handler(r):
            self.assertNotIn('super',r.url.params)
            keys.append(r.url.params['token'])
            return httpx.Response(402) if keys[-1]=='bad' else httpx.Response(200,text=BODY,headers={'Scrape.do-Request-Cost':'1'})
        b=ctx(handler,scrapedo_keys=['bad','good']).backends;b.scrapedo_pool._index=0
        body,_=await b.fetch_scrapedo(URL)
        self.assertEqual(body,BODY);self.assertEqual(keys,['bad','good'])

    async def test_firecrawl_and_scrapedo_402_marks_persist(self):
        with tempfile.TemporaryDirectory() as temp:
            settings=Settings(firecrawl_keys=['f'],scrapedo_keys=['s'])
            b=Backends(settings,httpx.MockTransport(lambda r:httpx.Response(402)),Path(temp)/'quota.json')
            await b.fetch_firecrawl(URL);await b.fetch_scrapedo(URL)
            again=QuotaState(settings,Path(temp)/'quota.json')
            self.assertTrue(again.provider_exhausted('firecrawl'));self.assertTrue(again.provider_exhausted('scrapedo'))


class QuotaRecovery(unittest.IsolatedAsyncioTestCase):

    async def test_last_known_survives_repeated_failures_and_process_restart(self):
        for remaining in (0, 81):
            with self.subTest(remaining=remaining), tempfile.TemporaryDirectory() as state:
                settings = Settings(tavily_keys=['fixture'])
                response = {'key': {'usage': 100 - remaining, 'limit': 100}}
                failure = None
                calls = []
                def handler(request):
                    calls.append(request.method)
                    if request.method == 'POST':
                        return httpx.Response(200, json={'results': []})
                    if failure == 'timeout':
                        raise httpx.ReadTimeout('fixture', request=request)
                    return httpx.Response(200, json=response)
                path = Path(state) / 'quota.json'
                backend = context(settings, handler, path).backends
                with patch('menkar.quota.time.time', return_value=1000):
                    await backend.quota.refresh(backend)
                failure = 'timeout'
                backend = context(settings, handler, path).backends
                with patch('menkar.quota.time.time', return_value=1000 + TTL):
                    report = await backend.quota.refresh(backend)
                entry = report['tavily']['keys'][0]
                self.assertEqual(entry['last_known'], {'remaining': remaining, 'checked_at': 1000})
                self.assertEqual((entry['status'], entry['reason']), ('unknown', 'ReadTimeout'))
                self.assertIsNone(report['tavily']['remaining'])
                self.assertNotIn('remaining', entry)
                self.assertFalse(backend.provider_exhausted('tavily'))
                await backend.tavily_search('fixture', 1)
                self.assertEqual(calls[-1], 'POST')  # even last_known.remaining=0 is eligible
                failure, response = None, {'new_format': True}
                backend = context(settings, handler, path).backends
                with patch('menkar.quota.time.time', return_value=1000 + TTL + FAILURE_TTL):
                    entry = (await backend.quota.refresh(backend))['tavily']['keys'][0]
                self.assertEqual(entry['reason'], 'unrecognized_usage_response')
                self.assertEqual(entry['last_known'], {'remaining': remaining, 'checked_at': 1000})
                response = {'key': {'usage': 1, 'limit': 100}}
                with patch('menkar.quota.time.time', return_value=1000 + TTL + 2 * FAILURE_TTL):
                    entry = (await backend.quota.refresh(backend))['tavily']['keys'][0]
                self.assertEqual((entry['status'], entry['remaining']), ('known', 99))
                self.assertNotIn('last_known', entry)
                self.assertNotIn('reason', entry)

    async def test_last_known_survives_state_write_failure(self):
        settings = Settings(firecrawl_keys=['fixture'])
        with tempfile.TemporaryDirectory() as state:
            backend = context(settings, lambda r: httpx.Response(200, json={'data': {'remainingCredits': 37}}),
                              Path(state) / 'quota.json').backends
            with patch('menkar.quota.time.time', return_value=1000):
                await backend.quota.refresh(backend)
            backend.transport = httpx.MockTransport(lambda r: httpx.Response(503))
            with patch('menkar.quota.time.time', return_value=1600), patch.object(
                    backend.quota, '_persist', side_effect=OSError('read only')):
                report = await backend.quota.refresh(backend)
            self.assertEqual(report['warning'], 'quota_state_write_failed')
            self.assertEqual(report['firecrawl']['keys'][0]['last_known'], {'remaining': 37, 'checked_at': 1000})
            self.assertEqual(report['firecrawl']['keys'][0]['status'], 'unknown')
            self.assertFalse(backend.provider_exhausted('firecrawl'))

    async def test_old_failed_probe_cannot_overwrite_new_quota_exhaustion(self):
        backend = context(Settings(tavily_keys=['fixture']), lambda r: httpx.Response(200)).backends
        async def handler(request):
            with patch('menkar.quota.time.time', return_value=1001):
                backend.quota.mark_exhausted('tavily', 'fixture')
            raise httpx.ReadTimeout('fixture', request=request)
        backend.transport = httpx.MockTransport(handler)
        with patch('menkar.quota.time.time', return_value=1000):
            await backend.quota.refresh(backend)
        self.assertTrue(backend.provider_exhausted('tavily'))
        self.assertEqual(backend.quota.entries['tavily'][key_id('fixture')]['reason'], 'upstream_quota_error')


class StatusQuotaTests(unittest.IsolatedAsyncioTestCase):
    async def test_status_uses_cache_until_explicit_refresh(self):
        calls = []
        settings = Settings(tavily_keys=['fixture'])
        def handler(request):
            calls.append(request.url.path)
            return httpx.Response(200, json={'key': {'usage': 10, 'limit': 100}})
        with tempfile.TemporaryDirectory() as state:
            def create(**kwargs):
                return context(settings, handler, kwargs['quota_path'])
            request = dict(v=1, command='status', args={}, state=state)
            with patch('menkar.runner.Context.create', side_effect=create):
                first = await execute(request, settings=settings)
                self.assertIsNone(first['items'][0]['remaining'])
                self.assertEqual(calls, [])
                await execute({**request, 'args': {'refresh': True}}, settings=settings)
                cached = await execute(request, settings=settings)
                self.assertEqual(cached['items'][0]['remaining'], 90)
                self.assertEqual(calls, ['/usage'])
                await execute({**request, 'args': {'refresh': True}}, settings=settings)
                self.assertEqual(calls, ['/usage', '/usage'])

class QuotaLoggingTests(unittest.IsolatedAsyncioTestCase):
    async def test_quota_logs_never_contain_scrapedo_key(self):
        for status in (200, 500):
            with self.subTest(status=status):
                secret = 'fixture-token'
                def handler(request):
                    if request.url.host == 'api.scrape.do':
                        self.assertEqual(request.url.params['token'], secret)
                    return httpx.Response(status, json={'RemainingMonthlyRequest': 100})
                context = ctx(handler, scrapedo_keys=[secret])
                stream = io.StringIO()
                handler_log = logging.StreamHandler(stream)
                logger = logging.getLogger('httpx')
                previous = logger.level
                logger.setLevel(logging.INFO)
                logger.addHandler(handler_log)
                try:
                    report = await context.backends.quota.refresh(context.backends)
                    async with context.backends.client() as client:
                        await client.get('https://example.com/ordinary')
                finally:
                    logger.removeHandler(handler_log)
                    logger.setLevel(previous)
                self.assertNotIn(secret, stream.getvalue() + json.dumps(report))
                self.assertIn('https://example.com/ordinary', stream.getvalue())
                self.assertEqual(report['scrapedo']['status'], 'known' if status == 200 else 'unknown')
