"""URL 去重和正文质量机制。"""
import unittest
from menkar.quality import classify_fetch_error, github_blob_to_raw_url, looks_like_anti_bot
from menkar.urls import dedupe_sources, parse_query_from_reason

class DedupeTests(unittest.TestCase):
    def test_single_hit(self):
        out = dedupe_sources([{"source": "tavily", "reason": "tavily.search[foo]", "url": "https://example.com"}])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["providers_seen"], ["tavily"])
        self.assertEqual(out[0]["providers_count"], 1)
        self.assertEqual(out[0]["queries_hit"], ["foo"])

    def test_two_queries_same_url(self):
        out = dedupe_sources([
            {"source": "tavily", "reason": "tavily.search[foo]", "url": "https://example.com"},
            {"source": "tavily", "reason": "tavily.search[bar]", "url": "https://example.com/"},
        ])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["providers_count"], 1)
        self.assertEqual(out[0]["queries_hit"], ["foo", "bar"])

    def test_two_providers(self):
        out = dedupe_sources([
            {"source": "tavily", "reason": "tavily.search[foo]", "url": "https://example.com"},
            {"source": "firecrawl", "reason": "firecrawl.supplement", "url": "https://example.com/"},
        ])
        self.assertEqual(out[0]["providers_seen"], ["firecrawl", "tavily"])
        self.assertEqual(out[0]["providers_count"], 2)
        self.assertIn("foo", out[0]["queries_hit"])
        self.assertIn("", out[0]["queries_hit"])

    def test_parse_query_from_reason(self):
        self.assertEqual(parse_query_from_reason("tavily.search[hello world]"), "hello world")
        for reason in ("firecrawl.supplement", "firecrawl.url-extracted", "other"):
            self.assertEqual(parse_query_from_reason(reason), "")

    def test_merge_keeps_richest_fields(self):
        out = dedupe_sources([
            {"title": "short", "source": "tavily", "reason": "tavily.search[foo]",
             "url": "https://example.com/a?x=1#frag", "snippet": "one"},
            {"title": "longer title", "source": "tavily", "reason": "tavily.search[bar]",
             "url": "https://EXAMPLE.com/a?x=1", "snippet": "longer snippet"},
            {"source": "firecrawl", "reason": "firecrawl.supplement", "url": "https://example.com/a?x=1#other"},
        ])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["title"], "longer title")
        self.assertEqual(out[0]["snippet"], "longer snippet")
        self.assertEqual(out[0]["providers_seen"], ["firecrawl", "tavily"])
        self.assertEqual(out[0]["queries_hit"], ["foo", "bar", ""])

    def test_non_list_queries_hit_is_ignored(self):
        out = dedupe_sources([{"source": "x", "url": "https://a.test", "queries_hit": "abc"}])
        self.assertEqual(out[0]["queries_hit"], [""])

    def test_tracking_params(self):
        out = dedupe_sources([{"url": "https://a.test/p?id=1&utm_source=x&fbclid=y", "source": "tavily"},
                              {"url": "https://a.test/p?id=1", "source": "ddgs"}])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["providers_count"], 2)

    def test_same_resource_aliases_share_a_key(self):
        from menkar.urls import normalize_url
        same = ["https://github.com/a/b/commit/f8", "http://www.github.com/a/b/commit/f8/",
                "https://github-com.translate.goog/a/b/commit/f8?_x_tr_sl=en&_x_tr_tl=zh", "https://m.github.com/a/b/commit/f8"]
        self.assertEqual({normalize_url(u) for u in same}, {"https://github.com/a/b/commit/f8"})
        self.assertEqual(normalize_url("https://my--site-example-org.translate.goog/x"), "https://my-site.example.org/x")

class QualityTests(unittest.TestCase):
    def test_anti_bot_and_empty(self):
        self.assertEqual(looks_like_anti_bot("verify you are human, please complete captcha", "https://e.com/"),
                         (True, "anti_bot_detected"))
        self.assertEqual(looks_like_anti_bot("<html><head><title>Just a moment...</title></head><body></body></html>",
                                             "https://e.com/"), (True, "anti_bot_detected"))
        self.assertEqual(looks_like_anti_bot("", "https://e.com/"), (True, "empty_content"))

    def test_normal_markdown_and_json_accepted(self):
        markdown = "# Normal README\n\nThis is a normal markdown document with enough structure.\n\n- one\n- two\n"
        self.assertEqual(looks_like_anti_bot(markdown, "https://e.com/readme.md"), (False, ""))
        body = '{"ok": true, "body": "' + "x" * 600 + '"}'
        self.assertEqual(looks_like_anti_bot(body, "https://api.example/t", "application/json; charset=utf-8"), (False, ""))

    def test_github_blob_rewrite(self):
        self.assertEqual(github_blob_to_raw_url("https://github.com/foo/bar/blob/main/README.md"),
                         "https://raw.githubusercontent.com/foo/bar/main/README.md")
        self.assertIsNone(github_blob_to_raw_url("https://github.com/foo/bar"))

    def test_error_classes(self):
        self.assertEqual(classify_fetch_error("direct:404"), "http_404")
        self.assertEqual(classify_fetch_error("direct:blocked_private_address:x"), "blocked_private_address")
        self.assertEqual(classify_fetch_error("direct:raw_html_needs_cleaning"), "raw_html_needs_cleaning")


class HtmlToTextTests(unittest.TestCase):
    def test_strips_markup_scripts_and_keeps_blocks(self):
        from menkar.quality import html_to_text
        title, text = html_to_text("<html><head><title> T </title><style>x{}</style></head><body><h1>A</h1>"
                                   "<p>one &amp; two</p><script>bad()</script><ul><li>i</li></ul></body></html>")
        self.assertEqual(title, "T")
        self.assertEqual(text, "A\n\none & two\n\ni")
