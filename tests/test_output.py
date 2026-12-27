"""短文本输出，预览可截短，路径保留完整。"""
import copy
import json
import unittest
from menkar.output import Failure, render

ROOT = "/tmp/menkar/runs/20260101/s-fixture"
SEARCH = {"ok": True, "status": "ok", "command": "search", "items": [
    {"title": "公开规格说明", "url": "https://example.com/spec", "date": "2026-10-01", "snippet": "额定流量、尺寸和接口说明。", "engines": ["tavily"], "queries": [1, 2]}],
    "coverage": {"tavily": {"status": "ok", "count": 1}, "firecrawl": {"status": "disabled", "reason": "未选择此引擎"}},
    "files": [{"path": ROOT + "/result.json", "kind": "result"}], "result": ROOT + "/result.json"}
FETCH = {"ok": True, "status": "partial", "command": "fetch", "items": [
    {"url": "https://example.com/a", "final_url": "https://example.com/a", "status": "ok", "via": "direct", "chars": 12340,
     "body": ROOT + "/01.md", "preview": "这是完整正文的预览。"},
    {"url": "https://example.com/b", "status": "failed", "via": "", "chars": 0, "reason": "全部读取手段失败：目标返回 403"}],
    "coverage": {"direct": {"status": "ok", "count": 1, "reason": "另一个网址返回 403"}, "archive": {"status": "empty", "count": 0}},
    "files": [{"path": ROOT + "/01.md", "kind": "body", "chars": 12340}], "result": ROOT + "/result.json"}


class OutputTests(unittest.TestCase):
    def test_search_success(self):
        text = render(SEARCH)
        self.assertIn("公开规格说明 — https://example.com/spec", text)
        self.assertIn("命中查询 1,2", text)
        self.assertNotIn("各家状态", text)
        self.assertNotIn("未选择此引擎", text)
        value = copy.deepcopy(SEARCH)
        value["coverage"].update(firecrawl={"status": "failed", "count": 0, "reason": "超时"},
                                 scrapedo={"status": "skipped", "count": 0})
        text = render(value)
        self.assertIn("各家状态：tavily 正常 1 条 · firecrawl 失败（超时） · scrapedo 跳过", text)
        self.assertNotIn("0 条", text)
        self.assertIn(SEARCH["result"], text)

    def test_fetch_partial(self):
        value = copy.deepcopy(FETCH)
        value["items"][0]["cost"] = [{"method": "firecrawl", "creditsUsed": 1}, {"method": "scrapedo", "cost": 1},
            {"method": "scrapedo", "cost": 0}, {"method": "scrapedo", "max_credits": 10},
            {"batch": {"usage": {"credits": .2}}}, {"batch": {"usage": {"credits": .3}}}]
        text = render(value)
        self.assertIn("部分降级", text)
        self.assertIn("12,340 字", text)
        self.assertIn("目标返回 403", text)
        self.assertIn(ROOT + "/01.md", text)
        self.assertIn("花费：Firecrawl 1 点 · Scrape.do 1 点 · Tavily 整批 0.5 点", text)
        self.assertEqual(text.count("Tavily 整批"), 1)
        self.assertNotIn("0 点", text)
        self.assertNotIn("花费", render(FETCH))
        self.assertEqual(json.loads(render(value, True)), value)

    def test_failure_has_three_lines(self):
        text = render(Failure("USAGE", "旧写法", 'web search "泵"', 'web search "关键词"').result("search"))
        self.assertEqual(len(text.splitlines()), 3)
        self.assertIn("USAGE", text.splitlines()[0])
        self.assertTrue(text.splitlines()[1].startswith("你是不是想写："))
        self.assertTrue(text.splitlines()[2].startswith("用法："))

    def test_json_is_one_line_and_lossless(self):
        for value in (SEARCH, FETCH, Failure("CONFIG", "缺少凭据").result("github")):
            text = render(value, True)
            self.assertEqual(len(text.splitlines()), 1)
            self.assertEqual(json.loads(text), value)

    def test_only_preview_is_cut_paths_stay_complete(self):
        value = copy.deepcopy(FETCH)
        path = ROOT + "/" + "很长的目录/" * 120 + "正文.md"
        value["items"] = [{**value["items"][0], "body": path, "preview": "正文" * 2000} for _ in range(5)]
        value["files"] = [{"path": path, "kind": "body"}]
        original = copy.deepcopy(value)
        text = render(value)
        self.assertLessEqual(len(text), 4000)
        self.assertIn(path, text)
        self.assertIn(value["result"], text)
        self.assertEqual(value, original)
