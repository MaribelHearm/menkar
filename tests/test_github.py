"""github_search: request shape, item mapping, token handling, rate limit and validation."""
import unittest

import httpx

from menkar.backends import Backends
from menkar.config import Settings
from menkar.context import Context
from menkar.github import run_github

ISSUE = {"title": "SIGSEGV on download", "html_url": "https://github.com/microsoft/playwright/issues/1",
         "repository_url": "https://api.github.com/repos/microsoft/playwright", "body": "crash details",
         "state": "open", "comments": 7, "labels": [{"name": "bug"}], "pull_request": {},
         "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-02-01T00:00:00Z",
         "text_matches": [{"fragment": "Received signal 11 SEGV"}]}


def run(handler, arguments, token=""):
    settings = Settings(github_token=token)
    backends = Backends(settings, transport=httpx.MockTransport(handler))
    return run_github(Context(settings, backends), arguments)


class GitHubSearchTests(unittest.IsolatedAsyncioTestCase):
    async def test_issue_search_maps_items(self):
        seen = {}

        def handler(request):
            seen["url"], seen["auth"] = request.url, request.headers.get("authorization")
            return httpx.Response(200, json={"total_count": 42, "items": [ISSUE]})

        out = await run(handler, {"query": "SIGSEGV repo:microsoft/playwright", "sort": "comments", "limit": 5}, "gh-tok")
        self.assertEqual(seen["url"].path, "/search/issues")
        self.assertEqual(dict(seen["url"].params), {"q": "SIGSEGV repo:microsoft/playwright is:issue", "per_page": "5",
                                                   "sort": "comments", "order": "desc"})
        self.assertEqual(seen["auth"], "Bearer gh-tok")
        item = out["items"][0]
        self.assertEqual((item["repo"], item["state"], item["updated"]),
                         ("microsoft/playwright", "open", "2026-02-01T00:00:00Z"))

    async def test_repositories_and_anonymous(self):
        def handler(request):
            assert "authorization" not in request.headers
            return httpx.Response(200, json={"total_count": 1, "items": [
                {"full_name": "example/library", "html_url": "https://github.com/example/library", "description": "library",
                 "stargazers_count": 900, "language": "Go", "topics": ["llm"], "pushed_at": "2026-09-01"}]})

        out = await run(handler, {"query": "python library", "kind": "repos", "sort": "stars"})
        self.assertEqual(out["items"][0]["stars"], 900)

    async def test_code_search_needs_token(self):
        with self.assertRaisesRegex(ValueError, "GITHUB_TOKEN"):
            await run(lambda r: httpx.Response(200, json={}), {"query": "x", "kind": "code"})

    async def test_rate_limit_is_explained(self):
        def handler(request):
            return httpx.Response(403, headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1790000000"})

        with self.assertRaisesRegex(ValueError, "限流.*1790000000"):
            await run(handler, {"query": "x"})

    async def test_repo_argument_becomes_qualifier(self):
        seen = []

        def handler(request):
            seen.append(request.url.params["q"])
            return httpx.Response(200, json={"total_count": 0, "items": []})

        await run(handler, {"query": "musical chairs", "repo": "twbs/bootstrap"})
        await run(handler, {"query": "x repo:a/b", "repo": "a/b"})
        self.assertEqual(seen, ["musical chairs repo:twbs/bootstrap is:issue", "x repo:a/b is:issue"])
        with self.assertRaises(ValueError):
            await run(handler, {"query": "x", "repo": "not a repo"})

    async def test_issue_or_pr_qualifier_is_required(self):
        seen = []

        def handler(request):
            seen.append((request.url.path, request.url.params["q"]))
            return httpx.Response(200, json={"total_count": 0, "items": []})

        await run(handler, {"query": "crash", "kind": "prs"})
        await run(handler, {"query": "crash is:pr is:open"})  # already qualified: left alone
        await run(handler, {"query": "crash type:issue"})
        self.assertEqual(seen, [("/search/issues", "crash is:pr"), ("/search/issues", "crash is:pr is:open"),
                                ("/search/issues", "crash type:issue")])

if __name__ == "__main__":
    unittest.main()
