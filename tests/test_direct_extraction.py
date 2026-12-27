"""Offline loss detection against sample pages; no paid calls."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock

import httpx

from menkar.backends import Backends
from menkar.config import Settings
from menkar.context import Context
from menkar.fetch import run_fetch
from menkar.quality import extract_html, extraction_quality, looks_like_raw_html


FIXTURES = Path(__file__).parent / "fixtures"
URL = "https://93.184.215.14/article"


class ExtractionTests(unittest.TestCase):
    def test_saved_tables_definitions_and_figure_code_are_preserved(self):
        examples = {
            "simple-table.html": ("Lake Pine", "West Pier", "500 ml"),
            "definition-list.html": ("Retry-After", "Idempotency key", "Exponential backoff", "maximum delay"),
            "code-figure.html": ('"total": 167', "East Pier", "criteria"),
        }
        for name, passages in examples.items():
            for output_format in ("markdown", "text"):
                with self.subTest(name=name, format=output_format):
                    _, body, reason = extract_html((FIXTURES / name).read_text(), URL, output_format)
                    self.assertIsNone(reason)
                    for passage in passages:
                        self.assertIn(passage, body)

    def test_lost_structured_block_rejected_despite_long_article(self):
        prose = "Clients preserve evidence and inspect the full response before deciding whether another request is needed. " * 40
        table = "<table><tr><th>Operation</th><th>Definition</th></tr><tr><td>Idempotency</td><td>" + (
            "Unique keys prevent duplicate side effects during retry handling. " * 6) + "</td></tr></table>"
        raw = "<main><p>" + prose + "</p>" + table + "</main>"
        info = {}
        self.assertEqual(extraction_quality(raw, prose, info), "extraction_incomplete")
        self.assertGreater(info["extracted_ratio"], 0.8)
        self.assertEqual(info["incomplete_tag"], "table")


class DirectFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_mislabeled_json_challenge_still_rejected(self):
        body = '<html><head><title>Just a moment...</title></head><body>Checking your browser</body></html>'
        self.assertTrue(looks_like_raw_html(body, "application/json"))
        backend = Backends(Settings(), httpx.MockTransport(lambda request: httpx.Response(
            200, text=body, headers={"content-type": "application/json"})))
        info = {}
        content, error, *_ = await backend.fetch_direct(URL, info=info)
        self.assertEqual(content, "")
        self.assertEqual(error, "direct:anti_bot_detected")
        self.assertEqual(info["rejected_content"], body)

    async def test_saved_loss_reaches_tavily_and_records_reason_and_original(self):
        for fixture, detail in (("short-article.html", "readable_text_ratio"),
                                ("nested-table.html", "structured_text_loss"),
                                ("attributes.html", "structured_text_loss")):
            for prefer in ("markdown",):
                with self.subTest(fixture=fixture, prefer=prefer), tempfile.TemporaryDirectory() as tmp:
                    raw = (FIXTURES / fixture).read_text()
                    calls, saved = [], []

                    def respond(request):
                        calls.append(str(request.url))
                        self.assertEqual(str(request.url), URL)
                        return httpx.Response(200, text=raw, headers={"content-type": "text/html"})

                    settings = Settings()
                    backend = Backends(settings, httpx.MockTransport(respond), Path(tmp) / "quota.json")
                    backend.tavily_extract = AsyncMock(return_value=[{
                        "url": URL, "raw_content": "# Complete fallback\n\n" + "Evidence retained in the complete article. " * 20}])
                    backend.fetch_firecrawl = AsyncMock(side_effect=AssertionError("Unexpected Firecrawl call"))

                    def sink(metadata, body):
                        saved.append((dict(metadata), body))
                        return {"body": str(Path(tmp) / f"{len(saved)}.txt")}

                    ctx = Context(settings, backend, sink)
                    result = await run_fetch(ctx, {"urls": [URL]})
                    self.assertTrue(result["ok"], result)
                    self.assertEqual(ctx.details["fetch"][URL]["attempted_chain"], ["direct", "tavily_extract"])
                    first = ctx.details["fetch"][URL]["attempts"][0]
                    self.assertEqual(first["error"], "direct:extraction_incomplete")
                    self.assertEqual(first["error_class"], "extraction_incomplete")
                    self.assertEqual(first["incomplete_reason"], detail)
                    self.assertEqual(saved[0][1], raw)
                    self.assertFalse(saved[0][0]["accepted"])
                    self.assertEqual(calls, [URL])
                    backend.tavily_extract.assert_awaited_once()
                    backend.fetch_firecrawl.assert_not_awaited()

    async def test_json_mime_preserves_exact_body_even_with_html_and_short_values(self):
        bodies = ('{ "html": "<article>Checking your browser</article>", "ok": true }\n',
                  '{"ok":true}',
                  json.dumps({"items": ["<main>" + "repository metadata " * 1000 + "</main>"]}))
        for content_type in ("application/json; charset=utf-8", "application/vnd.github+json"):
            for body in bodies:
                with self.subTest(content_type=content_type, size=len(body)), tempfile.TemporaryDirectory() as tmp:
                    settings = Settings()
                    backend = Backends(settings, httpx.MockTransport(lambda request: httpx.Response(
                        200, text=body, headers={"content-type": content_type})), Path(tmp) / "quota.json")
                    backend.tavily_extract = AsyncMock(side_effect=AssertionError("Unexpected fallback"))
                    saved = []
                    context = Context(settings, backend, lambda meta, text: saved.append(text) or {})
                    result = await run_fetch(context, {"urls": [URL]})
                    self.assertTrue(result["ok"], result)
                    self.assertEqual(context.details["fetch"][URL]["attempted_chain"], ["direct"])
                    self.assertEqual(context.details["fetch"][URL]["content_type"], content_type)
                    self.assertEqual(context.details["fetch"][URL]["extractor"], "none")
                    self.assertEqual(context.details["fetch"][URL]["field"], "text")
                    self.assertEqual(saved, [body])
                    self.assertFalse(looks_like_raw_html(body, content_type))
                    backend.tavily_extract.assert_not_awaited()
