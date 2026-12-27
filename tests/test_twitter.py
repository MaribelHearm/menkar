import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

from menkar.backends import Backends
from menkar.config import Settings
from menkar.context import Context
from menkar.runner import execute
from menkar.twitter import run_twitter
from menkar.util import ToolError
from menkar.cli import parse
from menkar.output import Failure, render


TWEET = {"id": "123", "text": "完整推文\n第二行", "author": {"userName": "OpenAI"}, "likeCount": 7}
PAGE = {"tweets": [TWEET], "has_next_page": True, "next_cursor": "next-page"}


class TwitterTests(unittest.IsolatedAsyncioTestCase):
    def context(self, handler, key="test-secret"):
        settings = Settings(twitterapi_key=key)
        return Context(settings, Backends(settings, transport=httpx.MockTransport(handler)))

    async def test_request_and_mapping(self):
        seen = []
        def handler(request):
            seen.append(request)
            return httpx.Response(200, json={**PAGE, "tweets": [TWEET, TWEET]})
        ctx = self.context(handler)
        out = await run_twitter(ctx, {"query": "from:OpenAI lang:en", "sort": "top", "cursor": "page-1"})
        self.assertEqual(len(seen), 1)
        self.assertEqual(str(seen[0].url.copy_with(query=None)), "https://api.twitterapi.io/twitter/tweet/advanced_search")
        self.assertEqual(dict(seen[0].url.params), {"query": "from:OpenAI lang:en", "queryType": "Top", "cursor": "page-1"})
        self.assertEqual(seen[0].headers["x-api-key"], "test-secret")
        self.assertEqual(len(out["items"]), 1)
        self.assertEqual(out["items"][0]["text"], TWEET["text"])
        self.assertEqual(out["usage"]["estimated_credits"], 30)
        self.assertIn("--cursor", render(out))
        self.assertEqual(out["pagination"]["next_cursor"], "next-page")

    async def test_errors_do_not_retry_or_leak_key(self):
        for status, code in ((401, "AUTH"), (403, "AUTH"), (402, "QUOTA"), (429, "RATE_LIMIT"), (503, "UPSTREAM"), (302, "UPSTREAM")):
            with self.subTest(status=status):
                calls = []
                def handler(request):
                    calls.append(request)
                    return httpx.Response(status, json={"error": "test-secret"}, headers={"location": "https://example.com"})
                ctx = self.context(handler)
                with self.assertRaises(ToolError) as caught:
                    await run_twitter(ctx, {"query": "AI"})
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(len(calls), 1)
                self.assertNotIn("test-secret", str(caught.exception))
                self.assertNotIn("test-secret", json.dumps(ctx.backends.responses))

    async def test_service_discontinued(self):
        ctx = self.context(lambda request: httpx.Response(410, json={"code": "service_discontinued"}))
        with self.assertRaisesRegex(ToolError, "永久停服.*410") as caught:
            await run_twitter(ctx, {"query": "AI"})
        self.assertEqual(caught.exception.code, "UPSTREAM")

    async def test_validation_before_request(self):
        def handler(request):
            self.fail("Invalid arguments must not call upstream")
        for args in ({"query": " "}, {"query": "a" * 513}, {"query": "AI", "sort": "bad"}, {"query": "AI", "cursor": 3}):
            with self.assertRaises(ToolError):
                await run_twitter(self.context(handler), args)
        with self.assertRaises(ToolError) as caught:
            await run_twitter(self.context(handler, key=""), {"query": "AI"})
        self.assertEqual(caught.exception.code, "CONFIG")

    async def test_bad_responses(self):
        for data in ({}, [], {**PAGE, "status": "error"}, {**PAGE, "tweets": [None]},
                     {**PAGE, "has_next_page": "true"}, {**PAGE, "next_cursor": None},
                     {**PAGE, "tweets": [{"text": "missing id"}]}):
            with self.subTest(data=data), self.assertRaises(ToolError):
                await run_twitter(self.context(lambda r: httpx.Response(200, json=data)), {"query": "AI"})
        with self.assertRaises(ToolError):
            await run_twitter(self.context(lambda r: httpx.Response(200, text="not JSON")), {"query": "AI"})

    async def test_empty_and_stalled_pagination(self):
        for nxt, cursor in (("", ""), ("same", "same")):
            ctx = self.context(lambda r: httpx.Response(200, json={"tweets": [], "has_next_page": True, "next_cursor": nxt}))
            out = await run_twitter(ctx, {"query": "AI", "cursor": cursor})
            self.assertFalse(out["pagination"]["has_next_page"])
            self.assertEqual(out["usage"]["estimated_credits"], 15)
            self.assertTrue(out["warnings"])

    async def test_runner_cache_files_and_no_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            request = dict(v=1, command="twitter.search", args={"query": "AI"}, state=directory)
            settings = Settings(twitterapi_key="test-secret")
            with patch.object(Backends, "twitter_search", return_value=PAGE) as upstream:
                first = await execute(request, settings=settings)
                second = await execute(request, settings=settings)
                self.assertTrue(first["ok"], first)
                self.assertFalse(first["cache_hit"])
                self.assertTrue(second["cache_hit"])
                self.assertEqual(second["usage"]["estimated_credits"], 0)
                self.assertEqual(second["usage"]["upstream_requests"], 0)
                self.assertEqual(upstream.call_count, 1)
                self.assertIn("命中缓存", render(second))
                body = next(f["path"] for f in second["files"] if f["kind"] == "body")
                self.assertIn(TWEET["text"], Path(body).read_text())
                self.assertNotIn("test-secret", Path(second["result"]).read_text())
                await execute({**request, "args": {"query": "AI", "no_cache": True}}, settings=settings)
                self.assertEqual(upstream.call_count, 2)
                await execute({**request, "args": {"query": "AI", "cursor": "next-page"}}, settings=settings)
                self.assertEqual(upstream.call_count, 3)

    def test_cli(self):
        name, args, _ = parse(["twitter", "search", "AI"])
        self.assertEqual(name, "twitter.search")
        self.assertEqual(args, dict(query="AI", sort="latest", no_cache=False))
        name, args, _ = parse(["twitter", "search", "AI", "--sort", "top", "--cursor", "abc"])
        self.assertEqual(name, "twitter.search")
        self.assertEqual(args, dict(query="AI", sort="top", cursor="abc", no_cache=False))
        for argv in (["twitter", "search", "a" * 513], ["twitter", "search", "AI", "--limit", "1"]):
            with self.assertRaises(Failure):
                parse(argv)

    def test_credentials(self):
        self.assertEqual(Settings.from_env({"TWITTERAPI_API_KEY": "test-secret"}).twitterapi_key, "test-secret")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "credential.json"
            path.write_text(json.dumps({"api_key": "test-secret"}))
            self.assertEqual(Settings.from_env({"TWITTERAPI_KEY_FILE": str(path)}).twitterapi_key, "test-secret")
            path.write_text("[]")
            with self.assertRaises(ToolError):
                Settings.from_env({"TWITTERAPI_KEY_FILE": str(path)})
