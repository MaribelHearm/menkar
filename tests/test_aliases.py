"""Lookup-based URL aliases (Modrinth project id vs slug)."""
import json
import unittest

import httpx

from menkar import urls as aliases
from menkar.backends import Backends
from menkar.config import Settings
from menkar.context import Context
from menkar.urls import dedupe_sources


def ctx_with(handler):
    settings = Settings()
    return Context(settings, Backends(settings, transport=httpx.MockTransport(handler)))


class ModrinthAliasTests(unittest.IsolatedAsyncioTestCase):
    async def test_id_and_slug_forms_merge(self):
        asked = []

        def handler(request):
            asked.append(json.loads(request.url.params["ids"]))
            return httpx.Response(200, json=[{"id": "cYMFDZ0A", "slug": "create-mass-munitions", "project_type": "mod"}])

        sources = [{"url": "https://modrinth.com/project/cYMFDZ0A", "source": "firecrawl"},
                   {"url": "https://modrinth.com/mod/create-mass-munitions/versions", "source": "ddgs"},
                   {"url": "https://modrinth.com/mod/Create-Mass-Munitions", "source": "tavily"},
                   {"url": "https://example.com/x", "source": "tavily"}]
        changed = await aliases.canonicalize(ctx_with(handler), sources)
        self.assertEqual(len(asked), 1)  # one bulk lookup
        self.assertEqual(changed, 2)
        self.assertEqual(sources[0]["url"], "https://modrinth.com/mod/create-mass-munitions")
        self.assertEqual(sources[1]["url"], "https://modrinth.com/mod/create-mass-munitions/versions")
        merged = dedupe_sources([sources[0], sources[2]])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["providers_seen"], ["firecrawl", "tavily"])

    async def test_lookup_failure_leaves_urls_alone(self):
        sources = [{"url": "https://modrinth.com/project/abc"}]
        self.assertEqual(await aliases.canonicalize(ctx_with(lambda r: httpx.Response(503)), sources), 0)
        self.assertEqual(sources[0]["url"], "https://modrinth.com/project/abc")

    async def test_no_modrinth_means_no_request(self):
        def handler(request):
            raise AssertionError("should not be called")

        self.assertEqual(await aliases.canonicalize(ctx_with(handler), [{"url": "https://github.com/a/b"}]), 0)


if __name__ == "__main__":
    unittest.main()
