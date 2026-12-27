"""读取顺序、正文质量、预算和地址限制。"""
import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from menkar.backends import Backends
from menkar.config import KeyPool, Settings
from menkar.context import Context
from menkar.fetch import run_fetch
from menkar.guard import BlockedURL, check_url
from menkar.runner import execute

PUBLIC = URL = "https://93.184.215.14/page"
BODY = "# 正文\n\n" + "This is a factual paragraph with preserved evidence. " * 30
FIXTURES = Path(__file__).parent / "fixtures"


def ctx(handler, **options):
    settings = Settings(**options)
    return Context(settings, Backends(settings, httpx.MockTransport(handler)))


class ScriptedBackends(Backends):
    def __init__(self, settings=None, **scripts):
        super().__init__(settings or Settings())
        self.scripts, self.calls = scripts, []

    async def fetch_direct(self, url, info=None, prefer="markdown"):
        self.calls.append("direct")
        return self.scripts.get("direct", ("", "direct:403", None, None, None))

    async def tavily_extract(self, urls, **kwargs):
        self.calls.append("tavily_extract")
        return self.scripts.get("tavily_extract", [])

    async def fetch_firecrawl(self, url, **kwargs):
        self.calls.append("firecrawl")
        return self.scripts.get("firecrawl", ("", [], None))

    async def fetch_scrapedo(self, url, **kwargs):
        self.calls.append("scrapedo")
        return self.scripts.get("scrapedo", ("", []))

    async def wayback_snapshot(self, url):
        self.calls.append("wayback")
        return self.scripts.get("wayback")

    async def fetch_archived(self, url):
        return self.scripts.get("archived", ("", ""))


def context(backends, sink=None):
    return Context(backends.settings, backends, sink)


class FetchOrderTests(unittest.IsolatedAsyncioTestCase):
    async def test_auto_order_uses_tavily_before_firecrawl(self):
        b = ScriptedBackends(tavily_extract=[{"url": PUBLIC, "raw_content": BODY}])
        out = await run_fetch(context(b), {"urls": [PUBLIC]})
        self.assertEqual(out["items"][0]["via"], "tavily")
        self.assertEqual(b.calls, ["direct", "tavily_extract"])

    async def test_explicit_provider_goes_first(self):
        b = ScriptedBackends(scrapedo=(BODY, []))
        out = await run_fetch(context(b), {"urls": [PUBLIC], "via": "scrapedo", "html": True})
        self.assertTrue(out["ok"])
        self.assertEqual(b.calls, ["scrapedo"])

    async def test_all_backends_fail_keeps_attempts(self):
        b = ScriptedBackends()
        c = context(b)
        out = await run_fetch(c, {"urls": [PUBLIC]})
        self.assertFalse(out["ok"])
        self.assertIn("wayback:no_snapshot", out["items"][0]["reason"])
        self.assertEqual(b.calls, ["direct", "tavily_extract", "firecrawl", "scrapedo", "wayback"])
        self.assertEqual(c.details["fetch"][PUBLIC]["attempts"][0]["error_class"], "http_403")

    async def test_sink_gets_full_body_and_grep_only_changes_preview(self):
        body = BODY * 10 + "\n\n价格：123\n\n结束"
        saved = []
        b = ScriptedBackends(direct=(body, None, PUBLIC, "text/plain", None))
        out = await run_fetch(context(b, lambda meta, text: saved.append(text) or {"body": "/tmp/01.md"}),
                              {"urls": [PUBLIC], "grep": "价格"})
        self.assertEqual(saved, [body])
        self.assertEqual(out["items"][0]["preview"], "价格：123")
        self.assertEqual(out["items"][0]["chars"], len(body))

    async def test_last_resort_archive_is_marked(self):
        snap = {"timestamp": "20250102030405", "url": "https://web.archive.org/web/20250102030405/https://gone.example/a",
                "raw_url": "https://web.archive.org/web/20250102030405id_/https://gone.example/a"}
        b = ScriptedBackends(wayback=snap, archived=("<html><body><h1>Gone</h1><p>" + BODY + "</p></body></html>", "text/html"))
        out = await run_fetch(context(b), {"urls": [PUBLIC]})
        self.assertEqual(out["status"], "partial")
        self.assertEqual(out["items"][0]["via"], "archive")
        self.assertIn("2025-01-02", out["warnings"][0])
        self.assertNotIn("<p>", out["items"][0]["preview"])

    async def test_fetch_multiple_urls_batches_then_falls_back(self):
        second = PUBLIC + "2"
        calls = []
        def handler(request):
            calls.append((request.url.host, request.url.path))
            if request.url.host == "api.tavily.com":
                self.assertEqual(json.loads(request.content)["urls"], [PUBLIC, second])
                return httpx.Response(200, json={"results": [{"url": PUBLIC, "raw_content": BODY},
                    {"url": second, "raw_content": "Too short."}], "usage": {"credits": 0.2}})
            if request.url.host == "93.184.215.14":
                return httpx.Response(403)
            if request.url.host == "api.firecrawl.dev":
                return httpx.Response(200, json={"data": {"markdown": BODY + "second"}})
            self.fail(str(request.url))
        settings = Settings(tavily_keys=["fixture-t"], firecrawl_keys=["fixture-f"])
        backend = Backends(settings, httpx.MockTransport(handler))
        with tempfile.TemporaryDirectory() as state, patch("menkar.runner.Context.create", side_effect=lambda **kw: Context(settings, backend, kw["sink"])):
            out = await execute(dict(v=1, command="fetch", args={"urls": [PUBLIC, second]}, state=state), settings=settings)
            self.assertTrue(out["ok"], out)
            self.assertEqual([i["via"] for i in out["items"]], ["tavily", "firecrawl"])
            self.assertEqual([Path(i["body"]).name for i in out["items"]], ["01.md", "02.md"])
            self.assertEqual([Path(i["body"]).read_text() for i in out["items"]], [BODY, BODY + "second"])
            saved = json.loads(Path(out["result"]).read_text())
            self.assertEqual(saved["details"]["batch"]["usage"]["usage"]["credits"], 0.2)
            self.assertTrue(any(f.get("note", "").startswith("拒绝") for f in out["files"]))
        self.assertEqual(calls, [("93.184.215.14", "/page"), ("93.184.215.14", "/page2"), ("api.tavily.com", "/extract"), ("api.firecrawl.dev", "/v2/scrape")])

    async def test_batch_runs_all_direct_first_with_five_slots(self):
        urls = [PUBLIC + str(i) for i in range(7)]
        active, peak, finished = 0, 0, []
        async def handler(request):
            nonlocal active, peak
            if request.url.host == "93.184.215.14":
                active += 1
                peak = max(peak, active)
                await asyncio.sleep(.01)
                active -= 1
                finished.append(str(request.url))
                return httpx.Response(403) if str(request.url) == urls[-1] else httpx.Response(200, text=BODY)
            self.assertEqual(len(finished), len(urls))
            self.assertEqual(json.loads(request.content)["urls"], urls[-1:])
            return httpx.Response(200, json={"results": [{"url": urls[-1], "raw_content": BODY}], "usage": {"credits": .2}})
        out = await run_fetch(ctx(handler, tavily_keys=["fixture-t"]), {"urls": urls})
        self.assertEqual(peak, 5)
        self.assertCountEqual(finished, urls)
        self.assertEqual([i["via"] for i in out["items"]], ["direct"] * 6 + ["tavily"])
        self.assertEqual(sum("batch" in c for i in out["items"] for c in i.get("cost", [])), 1)

    async def test_direct_404_and_410_skip_paid_fallbacks(self):
        for status in (404, 410, 403, 429, 500):
            for size in (1, 2):
                with self.subTest(status=status, size=size):
                    b = ScriptedBackends(direct=("", f"direct:{status}", PUBLIC, None, None))
                    out = await run_fetch(context(b), {"urls": [PUBLIC + str(i) for i in range(size)]})
                    self.assertFalse(out["ok"])
                    self.assertEqual(b.calls.count("direct"), size)
                    self.assertEqual(b.calls.count("wayback"), size)
                    for provider in ("tavily_extract", "firecrawl", "scrapedo"):
                        self.assertEqual(b.calls.count(provider), 0 if status in (404, 410) else 1 if provider == "tavily_extract" else size)

    async def test_request_budget_and_fallback_concurrency(self):
        for options, budget, cost, expected in (({}, 10, .75, 13),
                ({"via": "scrapedo", "render": True}, 25, 4, 6), ({"network": True}, 5, 5, 1)):
            with self.subTest(options=options):
                active, peak, charges = 0, 0, []
                async def handler(request):
                    nonlocal active, peak
                    active += 1
                    peak = max(peak, active)
                    try:
                        await asyncio.sleep(.005)
                        if request.url.host == "api.scrape.do":
                            charges.append(cost)
                            headers = {"Scrape.do-Request-Cost": str(cost)}
                            return httpx.Response(200, headers=headers, **({"json": {"network": []}} if options.get("network") else {"text": BODY}))
                        if request.url.host == "archive.org":
                            return httpx.Response(200, json={"archived_snapshots": {}})
                        return httpx.Response(403)
                    finally:
                        active -= 1
                c = ctx(handler, scrapedo_keys=["fixture-s"])
                urls = [PUBLIC + str(n) for n in range(20)]
                out = await run_fetch(c, {"urls": urls, **options})
                self.assertEqual([item["url"] for item in out["items"]], urls)
                self.assertEqual(len(charges), expected)
                self.assertLessEqual(sum(charges), budget)
                self.assertEqual(sum(item["status"] == "ok" for item in out["items"]), expected)
                self.assertTrue(all("本次 Scrape.do 预算已用完" in item["reason"] for item in out["items"] if item["status"] != "ok"))
                self.assertLessEqual(peak, 5)
                if not options:
                    self.assertEqual(peak, 5)

class FirecrawlStatusTests(unittest.IsolatedAsyncioTestCase):
    async def test_target_error_page_is_not_content(self):
        calls = []

        def handler(request):
            calls.append(request.headers["authorization"])
            return httpx.Response(200, json={"success": True, "data": {
                "markdown": "**404.** That's an error.", "metadata": {"statusCode": 404, "title": " Error 404 "}}})

        b = Backends(Settings(firecrawl_keys=["k1", "k2"]), transport=httpx.MockTransport(handler))
        content, errors, title = await b.fetch_firecrawl(PUBLIC)
        self.assertEqual((content, title), ("", None))
        self.assertEqual(errors, ["firecrawl:target:404"])
        self.assertEqual(len(calls), 1)  # not retried with the next key

    async def test_title_is_trimmed(self):
        body = "# Doc\n\n" + "text " * 200
        b = Backends(Settings(firecrawl_keys=["k"]), transport=httpx.MockTransport(lambda r: httpx.Response(
            200, json={"data": {"markdown": body, "metadata": {"statusCode": 200, "title": "\n  Google Reader \n"}}})))
        self.assertEqual((await b.fetch_firecrawl(PUBLIC))[2], "Google Reader")


class GuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_non_public_targets_are_blocked(self):
        settings = Settings()
        for url in ("http://127.0.0.1:8080/", "http://198.51.100.5/", "http://192.0.2.10/", "http://169.254.169.254/",
                    "http://[::1]/", "http://[::ffff:127.0.0.1]/", "http://100.64.0.1/", "file:///etc/passwd",
                    "http://localhost/"):
            with self.subTest(url), self.assertRaises(BlockedURL):
                await check_url(url, settings)

    async def test_fake_ip_dns_answers_are_allowed_for_names_only(self):
        def resolve_to(address):
            return lambda host, port, type=0: [(2, 1, 6, "", (address, port))]

        settings = Settings()
        with patch("socket.getaddrinfo", resolve_to("198.18.0.42")):
            await check_url("https://github.com/x", settings)  # proxy placeholder: allowed
        with patch("socket.getaddrinfo", resolve_to("192.0.2.8")), self.assertRaises(BlockedURL):
            await check_url("https://intranet.example/x", settings)  # real private answer: blocked
        with self.assertRaises(BlockedURL):
            await check_url("http://198.18.0.42/", settings)  # literal fake-ip address: blocked
        custom = Settings.from_env({"MENKAR_FETCH_FAKE_IP_CIDRS": "100.100.0.0/16"})
        with patch("socket.getaddrinfo", resolve_to("198.18.0.42")), self.assertRaises(BlockedURL):
            await check_url("https://github.com/x", custom)
        with patch("socket.getaddrinfo", resolve_to("100.100.3.4")):
            await check_url("https://github.com/x", custom)

    async def test_public_and_opt_in(self):
        await check_url(PUBLIC, Settings())
        await check_url("http://127.0.0.1/", Settings(allow_private_fetch=True))
        await check_url("http://127.0.0.1/", Settings(allow_fetch_hosts=frozenset({"127.0.0.1"})))

    async def test_fetch_refuses_private_url_without_calling_any_backend(self):
        b = ScriptedBackends()
        result = await run_fetch(context(b), {"urls": ["http://192.0.2.1/admin"]})
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "BLOCKED")
        self.assertIn("blocked_private_address", result["error"]["message"])
        self.assertEqual(b.calls, [])

    async def test_direct_fetch_stops_at_redirect_into_private_network(self):
        requested = []

        def handler(request):
            requested.append(str(request.url))
            return httpx.Response(302, headers={"location": "http://127.0.0.1/secret"})

        b = Backends(Settings(), transport=httpx.MockTransport(handler))
        content, error, *_ = await b.fetch_direct(PUBLIC)
        self.assertEqual(content, "")
        self.assertTrue(error.startswith("direct:blocked_private_address"))
        self.assertEqual(requested, [PUBLIC])

    async def test_direct_fetch_follows_public_redirect(self):
        body = "<html><head><title>Doc</title></head><body>" + "<p>text paragraph</p>" * 60 + "</body></html>"

        def handler(request):
            if request.url.path == "/page":
                return httpx.Response(301, headers={"location": "/final"})
            return httpx.Response(200, text=body, headers={"content-type": "text/html"})

        b = Backends(Settings(), transport=httpx.MockTransport(handler))
        content, error, final_url, content_type, title = await b.fetch_direct(PUBLIC)
        self.assertIsNone(error)
        self.assertEqual(final_url, "https://93.184.215.14/final")
        self.assertEqual(title, "Doc")


class TavilyKeyTests(unittest.IsolatedAsyncioTestCase):
    def backends(self, keys, handler):
        b = Backends(Settings(tavily_keys=keys), transport=httpx.MockTransport(handler))
        b.tavily_pool = KeyPool(keys)  # deterministic start for the assertion
        return b

    async def test_round_robin_across_calls(self):
        used = []

        def handler(request):
            import json
            used.append(request.headers["authorization"].removeprefix("Bearer "))
            return httpx.Response(200, json={"results": [{"title": "t", "url": "https://a.test", "content": "c"}]})

        b = self.backends(["key-a", "key-b"], handler)
        for _ in range(3):
            out = await b.tavily_search("hello", 1)
        self.assertEqual(used, ["key-a", "key-b", "key-a"])
        self.assertEqual(out[0], {"title": "t", "url": "https://a.test", "snippet": "c", "source": "tavily",
                                  "reason": "tavily.search[hello]"})

    async def test_options_and_published_date_pass_through(self):
        bodies = []

        def handler(request):
            import json
            bodies.append(json.loads(request.content))
            return httpx.Response(200, json={"results": [{"url": "https://a.test", "title": "t", "content": "c",
                                                           "published_date": "2026-09-01", "raw_content": "full"}]})

        out = await self.backends(["k"], handler).tavily_search("q", 5, options={"time_range": "day"})
        self.assertEqual(bodies[0]["time_range"], "day")
        self.assertTrue(bodies[0]["include_published_date"])
        self.assertEqual(out[0]["published_date"], "2026-09-01")

    async def test_quota_error_fails_over_to_next_key(self):
        used = []

        def handler(request):
            import json
            used.append(request.headers["authorization"].removeprefix("Bearer "))
            if len(used) == 1:
                return httpx.Response(432)
            return httpx.Response(200, json={"results": [{"url": "https://e.test", "raw_content": "ok"}]})

        out = await self.backends(["bad-key", "good-key"], handler).tavily_extract(["https://e.test"])
        self.assertEqual(used, ["bad-key", "good-key"])
        self.assertEqual(out, [{"url": "https://e.test", "raw_content": "ok"}])

    async def test_overlong_query_is_truncated(self):
        seen = []

        def handler(request):
            import json
            seen.append(json.loads(request.content)["query"])
            return httpx.Response(200, json={"results": []})

        await self.backends(["k"], handler).tavily_search("x" * 1000, 3)
        self.assertEqual(len(seen[0]), 400)


    async def test_single_key_error_is_raised(self):
        b = self.backends(["only"], lambda request: httpx.Response(401))
        with self.assertRaises(httpx.HTTPStatusError):
            await b.tavily_search("q", 1)

    def test_settings_merge_plural_and_single_keys(self):
        s = Settings.from_env({"TAVILY_API_KEYS": "key-a, key-b", "TAVILY_API_KEY": "key-a"})
        self.assertEqual(s.tavily_keys, ["key-a", "key-b"])


class DirectTests(unittest.IsolatedAsyncioTestCase):
    async def test_saved_html_quality_and_fallback(self):
        for fixture,reason,skip in [('article.html',None,False),('challenge.html','anti_bot_detected',True),
                                    ('js-shell.html','js_shell',True),('short.html','content_too_short',False),
                                    ('login.html','login_wall',False),('static-shell.html','js_shell',True),('footer-shell.html','js_shell',True)]:
            seen=[]
            def handler(r):
                seen.append(r.url.host)
                if r.url.host=='93.184.215.14':
                    return httpx.Response(200,text=(FIXTURES/fixture).read_text(),headers={'content-type':'text/html'})
                if r.url.host=='api.tavily.com':
                    return httpx.Response(200,json={'results':[{'urls':[URL],'raw_content':BODY}], 'usage':{'credits':0.2}})
                if r.url.host=='api.firecrawl.dev':
                    return httpx.Response(200,json={'data':{'markdown':BODY,'metadata':{'title':'Document'}},'creditsUsed':1})
                self.fail(str(r.url))
            with self.subTest(fixture=fixture):
                c=ctx(handler,tavily_keys=['t'],firecrawl_keys=['f'])
                out=await run_fetch(c,{'urls':[URL]})
                self.assertTrue(out['ok'],out)
                if reason is None:
                    self.assertEqual(seen,['93.184.215.14']); self.assertEqual(c.details['fetch'][URL]['extractor'],'trafilatura')
                    self.assertIn('Retry-After',out['items'][0]['preview']);self.assertNotIn('<nav>',out['items'][0]['preview'])
                else:
                    self.assertIn(reason,c.details['fetch'][URL]['attempts'][0]['error'])
                    self.assertEqual('api.tavily.com' not in seen,skip)
                    self.assertEqual(out['items'][0]['via'],'firecrawl' if skip else 'tavily')
                    self.assertTrue(any('usage' in a or 'creditsUsed' in a for a in c.details['fetch'][URL]['attempts']))


    async def test_actions_and_country_move_firecrawl_first(self):
        seen=[]; actions=[{'type':'wait','milliseconds':100},{'type':'click','selector':'#more'}]
        def handler(r):
            seen.append(json.loads(r.content))
            return httpx.Response(200,json={'data':{'markdown':BODY}})
        c=ctx(handler,firecrawl_keys=['f'])
        out=await run_fetch(c,{'urls':[URL],'actions':actions,'country':'cn'})
        self.assertEqual(c.details['fetch'][URL]['attempted_chain'],['firecrawl'])
        self.assertEqual(seen[0]['actions'],actions);self.assertEqual(seen[0]['location'],{'country':'CN'})
        self.assertEqual((seen[0]['proxy'],seen[0]['onlyMainContent']),('auto',True))

    async def test_scrapedo_escalation_and_accumulated_budget(self):
        for status,cost,expected in [(403,'0',2),(200,'1',1),(200,None,1)]:
            seen=[];info={}
            def handler(r):
                seen.append(dict(r.url.params))
                if len(seen)==1:
                    return httpx.Response(status,text=(FIXTURES/'challenge.html').read_text(),
                        headers={'content-type':'text/html',**({'Scrape.do-Request-Cost':cost} if cost else {})})
                return httpx.Response(200,text=BODY,headers={'Scrape.do-Request-Cost':'10'})
            b=ctx(handler,scrapedo_keys=['s']).backends
            body,errors=await b.fetch_scrapedo(URL,info=info,country='CN')
            self.assertEqual(len(seen),expected)
            self.assertNotIn('super',seen[0]);self.assertEqual(seen[0]['output'],'markdown')
            self.assertEqual(seen[0]['geoCode'],'CN');self.assertLessEqual(info['reserved_credits'],10)
            if expected==2:self.assertEqual(seen[1]['super'],'true');self.assertEqual(body,BODY)
            else:self.assertEqual(info['attempts'][-1]['status'],'budget_exceeded')

    async def test_scrapedo_explicit_render_and_special_target_budget(self):
        seen=[]
        def handler(r):
            seen.append(dict(r.url.params))
            return httpx.Response(403,text='blocked',headers={'Scrape.do-Request-Cost':'0'}) if len(seen)==1 else httpx.Response(200,text=BODY,headers={'Scrape.do-Request-Cost':'25'})
        c=ctx(handler,scrapedo_keys=['s'])
        out=await run_fetch(c,{'urls':[URL],'via':'scrapedo','render':True})
        self.assertTrue(out['ok']);self.assertEqual([p.get('super') for p in seen],[None,'true'])
        self.assertTrue(all(p['render']=='true' for p in seen))
        seen.clear()
        _,errors=await c.backends.fetch_scrapedo('https://www.linkedin.com/in/example')
        self.assertFalse(seen);self.assertIn('budget_exceeded',' '.join(errors))

    async def test_capture_network_stores_bodies_not_in_preview(self):
        secret_body='FULL-RESPONSE-'*3000
        payload={'network':[{'url':'https://api.example/data','response':{'headers':{'Content-Type':'application/json'},'body':secret_body}}]}
        seen=[];saved=[]
        def handler(r):
            seen.append(dict(r.url.params));return httpx.Response(200,json=payload,headers={'Scrape.do-Request-Cost':'5'})
        c=ctx(handler,scrapedo_keys=['s'])
        with tempfile.TemporaryDirectory() as temp:
            def sink(meta,body):
                path=Path(temp)/'network.json';path.write_text(body);saved.append(path);return {'body':str(path)}
            c.sink=sink
            out=await run_fetch(c,{'urls':[URL],'network':True})
            self.assertTrue(out['ok']);self.assertEqual(json.loads(saved[0].read_text()),payload)
            self.assertNotIn('FULL-RESPONSE',json.dumps(out));self.assertEqual(c.details['fetch'][URL]['requests'][0]['size_bytes'],len(secret_body))
            self.assertEqual((seen[0]['render'],seen[0]['returnJSON']),('true','true'))

    async def test_unknown_capture_shape_is_partial_and_keeps_original(self):
        c=ctx(lambda r:httpx.Response(200,json={'future-format':{'content':'body'}}),scrapedo_keys=['s'])
        saved=[];c.sink=lambda meta,body:saved.append(body) or {'body':'/tmp/network.json'}
        out=await run_fetch(c,{'urls':[URL],'network':True})
        self.assertEqual(out['status'], 'partial');self.assertFalse(c.details['fetch'][URL]['network_format_recognized'])
        self.assertEqual(json.loads(saved[0]),{'future-format':{'content':'body'}})
        self.assertNotIn('future-format',json.dumps(out))


class RunnerFetchTests(unittest.IsolatedAsyncioTestCase):
    """原集成测试中的全文、缓存、认证拒绝与超时；服务商替换为离线传输。"""
    async def test_cache_and_full_body_survive_new_request_directory(self):
        calls = []
        def handler(request):
            calls.append(str(request.url))
            return httpx.Response(200, text=BODY * 20, headers={'content-type': 'text/plain'})
        settings = Settings()
        with tempfile.TemporaryDirectory() as state:
            def create(**kwargs):
                return Context(settings, Backends(settings, httpx.MockTransport(handler)), kwargs['sink'])
            request = dict(v=1, command='fetch', args={'urls': [PUBLIC]}, state=state)
            with patch('menkar.runner.Context.create', side_effect=create):
                with patch('menkar.runner.time.time', return_value=1000):
                    first = await execute(request, settings=settings)
                with patch('menkar.runner.time.time', return_value=1599):
                    second = await execute(request, settings=settings)
            self.assertEqual(calls, [PUBLIC])
            self.assertNotEqual(first['result'], second['result'])
            self.assertEqual(Path(second['items'][0]['body']).read_text(), BODY * 20)
            self.assertEqual(len(second['items'][0]['preview']), 1500)
            saved = json.loads(Path(second['result']).read_text())
            self.assertTrue(saved['details']['cache']['hit'])
            self.assertTrue(all(Path(f['path']).parent == Path(second['result']).parent for f in second['files']))
            with patch('menkar.runner.Context.create', side_effect=create), patch('menkar.runner.time.time', return_value=1601):
                await execute(request, settings=settings)
            self.assertEqual(calls, [PUBLIC, PUBLIC])  # Cache hits must not extend the original TTL.

    async def test_rejects_nested_browser_auth_before_backend(self):
        with patch('menkar.runner.Context.create', side_effect=AssertionError('no backend')):
            out = await execute(dict(v=1, command='fetch', args={'urls': [PUBLIC], 'nested': [{'headers': {'Cookie': 'secret'}}]}, state='/tmp/unused'))
        self.assertEqual(out['error']['code'], 'BLOCKED')
        self.assertNotIn('secret', json.dumps(out))

    async def test_private_address_does_not_reuse_permissive_cached_result(self):
        target = 'http://127.0.0.1/private'
        with tempfile.TemporaryDirectory() as state:
            request = dict(v=1, command='fetch', args={'urls': [target]}, state=state)
            def create(**kwargs):
                cfg = kwargs['settings']
                backend = ScriptedBackends(cfg, direct=(BODY, None, target, 'text/plain', None))
                return Context(cfg, backend, kwargs['sink'])
            with patch('menkar.runner.Context.create', side_effect=create):
                self.assertTrue((await execute(request, settings=Settings(allow_private_fetch=True)))['ok'])
                denied = await execute(request, settings=Settings())
            self.assertEqual(denied['error']['code'], 'BLOCKED')

    async def test_timeout_saves_failure_result(self):
        import asyncio
        async def slow(request):
            await asyncio.sleep(.1)
            return httpx.Response(200, text=BODY)
        with tempfile.TemporaryDirectory() as state:
            settings = Settings()
            def create(**kwargs):
                return Context(settings, Backends(settings, httpx.MockTransport(slow)), kwargs['sink'])
            with patch('menkar.runner.Context.create', side_effect=create):
                out = await execute(dict(v=1, command='fetch', args={'urls': [PUBLIC]}, state=state), settings=settings, timeout=.01)
            self.assertEqual(out['error']['code'], 'TIMEOUT')
            self.assertEqual(json.loads(Path(out['result']).read_text())['error']['code'], 'TIMEOUT')

    async def test_rejected_tavily_charge_counted_once(self):
        def handler(request):
            if request.url.host == 'api.tavily.com':
                return httpx.Response(200, json={'results': [{'url': PUBLIC, 'raw_content': 'Too short.'}], 'usage': {'credits': .2}})
            if request.url.host == '93.184.215.14':
                return httpx.Response(403)
            return httpx.Response(200, json={'data': {'markdown': BODY}})
        c = ctx(handler, tavily_keys=['fixture-t'], firecrawl_keys=['fixture-f'])
        out = await run_fetch(c, {'urls': [PUBLIC], 'via': 'tavily'})
        self.assertTrue(out['ok'])
        attempts = [a for a in c.details['fetch'][PUBLIC]['attempts'] if a['method'] == 'tavily_extract']
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]['status'], 'failed')
        self.assertEqual(attempts[0]['usage']['credits'], .2)
