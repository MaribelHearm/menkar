"""多查询原样并发、融合去重、服务商状态及 search --read。"""
import asyncio
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from ddgs.exceptions import DDGSException
from unittest.mock import patch

from menkar import backends as backends_module
from menkar.backends import Backends
from menkar.config import Settings
from menkar.context import Context
from menkar.enhanced import run_search
from menkar.runner import execute


def hit(url, source="tavily"):
    return {"url": url, "title": url, "snippet": "摘要", "source": source}


class FakeBackends(Backends):
    def __init__(self, **scripts):
        super().__init__(Settings())
        self.scripts, self.calls = scripts, []

    def answer(self, name, q, options):
        self.calls.append((name, q, options))
        value = self.scripts.get(name, {}).get(q, self.scripts.get(name, {}).get("*", []))
        if isinstance(value, Exception):
            raise value
        return [dict(item) for item in value]

    async def tavily_search(self, query, max_results, options=None):
        await asyncio.sleep(0)
        return self.answer("tavily", query, options)

    async def firecrawl_search(self, query, max_results, options=None):
        return self.answer("firecrawl", query, options)

    async def ddg_search(self, query, max_results, timeout_s, **options):
        return self.answer("ddgs", query, options), None


def make_ctx(backend):
    return Context(backend.settings, backend)


class SearchTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_without_keys_preserves_query(self):
        b = FakeBackends(ddgs={"*": [hit("https://a.test/1", "ddgs")]})
        out = await run_search(make_ctx(b), {"queries": ["exact words the agent chose"]})
        self.assertEqual(b.calls, [("ddgs", "exact words the agent chose", {"timelimit": None})])
        self.assertEqual(out["coverage"]["tavily"]["status"], "disabled")
        self.assertEqual(out["items"][0]["queries"], [1])

    async def test_fan_out_and_rank_fusion(self):
        b = FakeBackends(tavily={"q1": [hit("https://only-t.test"), hit("https://both.test")],
                                "q2": [hit("https://both.test")]},
                         firecrawl={"*": [hit("https://both.test", "firecrawl"), hit("https://only-f.test", "firecrawl")]})
        out = await run_search(make_ctx(b), {"queries": ["q1", "q2"], "engines": ["tavily", "firecrawl"]})
        self.assertEqual(len(b.calls), 4)
        self.assertEqual(out["items"][0]["url"], "https://both.test")
        self.assertEqual(out["items"][0]["engines"], ["firecrawl", "tavily"])
        self.assertEqual(out["items"][0]["queries"], [1, 2])
        self.assertEqual(len(out["items"]), 3)

    async def test_filters_map_and_are_enforced_locally(self):
        b = FakeBackends(tavily={"*": [hit("https://docs.python.org/a"), hit("https://leak.example/b")]},
                         firecrawl={"*": [hit("https://docs.python.org/c", "firecrawl")]},
                         ddgs={"*": [hit("https://spam.example/d", "ddgs")]})
        out = await run_search(make_ctx(b), {"queries": ["asyncio"], "engines": ["tavily", "firecrawl", "ddgs"],
            "site": ["docs.python.org"], "fresh": "week", "news": True, "exact": True})
        options = {c[0]: c[2] for c in b.calls}
        self.assertEqual(options["tavily"]["include_domains_mode"], "restrict")
        self.assertEqual(options["firecrawl"], {"includeDomains": ["docs.python.org"], "tbs": "qdr:w", "sources": ["news"]})
        self.assertEqual(options["ddgs"], {"timelimit": "w"})
        self.assertTrue(all(call[1] == "asyncio" for call in b.calls))
        self.assertEqual([i["url"] for i in out["items"]], ["https://docs.python.org/a", "https://docs.python.org/c"])

    async def test_coverage_reports_failures_and_empty(self):
        b = FakeBackends(tavily={"*": [hit("https://a.test")]}, firecrawl={"*": RuntimeError("fixture failure")})
        out = await run_search(make_ctx(b), {"queries": ["q"], "engines": ["tavily", "firecrawl", "ddgs"]})
        self.assertEqual(out["status"], "partial")
        self.assertEqual(out["coverage"]["firecrawl"]["status"], "failed")
        self.assertEqual(out["coverage"]["ddgs"]["status"], "empty")

    async def test_nothing_found_is_failure_with_coverage(self):
        out = await run_search(make_ctx(FakeBackends()), {"queries": ["q"]})
        self.assertFalse(out["ok"])
        self.assertEqual(out["coverage"]["ddgs"]["status"], "empty")

    async def test_search_read_uses_fused_order_and_shared_fetch(self):
        first, second, third = [f"https://93.184.215.14/{n}" for n in (1, 2, 3)]
        body = "Original full article. " * 1000
        class ReadingBackends(FakeBackends):
            async def tavily_extract(self, urls, **kwargs):
                self.read_urls = urls
                return [{"url": u, "raw_content": body + u} for u in urls]
        backend = ReadingBackends(tavily={"q1": [hit(first), hit(second)], "q2": [hit(second), hit(third)]})
        backend.settings.tavily_keys = ["fixture"]
        with tempfile.TemporaryDirectory() as state, patch("menkar.runner.Context.create", side_effect=lambda **kw: Context(backend.settings, backend, kw["sink"])):
            out = await execute(dict(v=1, command="search", args={"queries": ["q1", "q2"], "read": 2}, state=state), settings=backend.settings)
            self.assertTrue(out["ok"], out)
            self.assertEqual(backend.read_urls, [second, first])
            self.assertEqual([Path(i["body"]).name for i in out["items"][:2]], ["01.md", "02.md"])
            self.assertNotIn("body", out["items"][2])
            self.assertEqual(Path(out["items"][0]["body"]).read_text(), body + second)
class DuckDuckGoTests(unittest.IsolatedAsyncioTestCase):
    async def test_rate_limit_and_empty_are_classified(self):
        async def boom(func, *args):
            raise DDGSException("429 rate limit")

        async def empty(func, *args):
            raise DDGSException("No results found.")

        with patch("asyncio.to_thread", side_effect=boom):
            self.assertEqual(await Backends(Settings()).ddg_search("hello"), ([], "rate_limited"))
        with patch("asyncio.to_thread", side_effect=empty):
            self.assertEqual(await Backends(Settings()).ddg_search("hello"), ([], "no_results"))

    def test_sync_result_format(self):
        calls = []

        class FakeDDGS:
            def __init__(self, timeout):
                pass

            def text(self, query, max_results, backend, timelimit=None):
                calls.append((backend, timelimit))
                return [{"title": "Example", "href": "https://example.com/a", "body": "Example body"}]

        module = types.ModuleType("ddgs")
        module.DDGS = FakeDDGS
        with patch.dict(sys.modules, {"ddgs": module}):
            out = backends_module._ddg_sync("hello", 5, 8.0, "w")
        self.assertEqual(calls, [("auto", "w")])
        self.assertEqual(out[0]["source"], "ddgs")
