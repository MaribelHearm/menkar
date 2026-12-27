"""Firecrawl/Tavily/sitemap 回退，索引和 gzip 展开；grep 不删文件里的链接。"""
import gzip
import json
import unittest
import httpx
from menkar.backends import Backends
from menkar.config import Settings
from menkar.context import Context
from menkar.mapping import run_map

SITE = "https://93.184.215.14"


def urlset(*paths):
    return '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + ''.join(f'<url><loc>{SITE}{p}</loc></url>' for p in paths) + '</urlset>'


def context(handler, **settings):
    config = Settings(**settings)
    return Context(config, Backends(config, httpx.MockTransport(handler)))


class MapTests(unittest.IsolatedAsyncioTestCase):
    async def test_string_links_and_request_shape(self):
        seen = {}
        def handler(request):
            seen.update(path=request.url.path, body=json.loads(request.content))
            return httpx.Response(200, json={"links": [SITE + "/a", SITE + "/b"]})
        c = context(handler, firecrawl_keys=["fixture"])
        out = await run_map(c, {"url": SITE, "limit": 50})
        self.assertEqual(seen, {"path": "/v2/map", "body": {"url": SITE, "limit": 50, "includeSubdomains": False, "sitemap": "include"}})
        self.assertEqual(out["items"], [{"url": SITE + "/a"}, {"url": SITE + "/b"}])

    async def test_object_links(self):
        out = await run_map(context(lambda r: httpx.Response(200, json={"links": [{"url": SITE + "/x", "title": "X"}]}), firecrawl_keys=["fixture"]), {"url": SITE})
        self.assertEqual(out["items"], [{"url": SITE + "/x", "title": "X"}])

    async def test_fallback_expands_index_and_gzip(self):
        seen = []
        def handler(request):
            seen.append(request.url.path)
            if request.url.host == "api.firecrawl.dev":
                return httpx.Response(500)
            if request.url.path == "/robots.txt":
                return httpx.Response(200, text=f"Sitemap: {SITE}/index.xml")
            if request.url.path == "/index.xml":
                return httpx.Response(200, text=f"<sitemapindex><sitemap><loc>{SITE}/docs.xml.gz</loc></sitemap></sitemapindex>")
            if request.url.path == "/docs.xml.gz":
                return httpx.Response(200, content=gzip.compress(urlset("/install", "/retry").encode()))
            return httpx.Response(404)
        c = context(handler, firecrawl_keys=["fixture"])
        saved = []
        c.sink = lambda metadata, text: saved.append(text)
        out = await run_map(c, {"url": SITE, "grep": "retry"})
        self.assertEqual(out["items"], [{"url": SITE + "/retry"}])
        self.assertIn(SITE + "/install", saved[0])
        self.assertIn("/docs.xml.gz", seen)
        self.assertEqual(out["coverage"]["sitemap"]["status"], "ok")

    async def test_map_order_and_tavily_has_no_instructions(self):
        seen = []
        def handler(request):
            seen.append(request.url.host)
            self.assertNotIn("instructions", json.loads(request.content))
            if request.url.host == "api.firecrawl.dev":
                return httpx.Response(503)
            return httpx.Response(200, json={"results": [SITE + "/retry", SITE + "/other"]})
        out = await run_map(context(handler, firecrawl_keys=["f"], tavily_keys=["t"]), {"url": SITE, "grep": "retry"})
        self.assertEqual(seen, ["api.firecrawl.dev", "api.tavily.com"])
        self.assertEqual(out["items"], [{"url": SITE + "/retry"}])

    async def test_no_robots_uses_default_sitemap_and_limit(self):
        c = context(lambda r: httpx.Response(200, text=urlset("/only", "/second")) if r.url.path == "/sitemap.xml" else httpx.Response(404))
        out = await run_map(c, {"url": SITE, "limit": 1})
        self.assertEqual(out["items"], [{"url": SITE + "/only"}])

    async def test_nothing_found_and_private_site(self):
        c = context(lambda r: httpx.Response(404))
        out = await run_map(c, {"url": SITE})
        self.assertFalse(out["ok"])
        out = await run_map(c, {"url": "http://192.0.2.1"})
        self.assertEqual(out["error"]["code"], "BLOCKED")
