"""唯一的屏幕渲染和报错格式；路径始终完整。"""
import json
import math


class Failure(Exception):
    def __init__(self, code, message, hint="", usage="web --help"):
        super().__init__(message)
        self.error = {k: v for k, v in dict(code=code, message=message, hint=hint, usage=usage).items() if v}

    def result(self, command=""):
        return dict(ok=False, status="failed", command=command, error=self.error)


def line(value):
    return " ".join(str(value).split())


def fields(item, labels):
    return " · ".join(prefix + line(item[key]) for key, prefix in labels
                      if item.get(key) not in (None, "", [], {}))


def value_text(value):
    if isinstance(value, dict):
        return "\n".join(str(k) + "：" + value_text(v) for k, v in value.items() if v not in (None, "", [], {}))
    if isinstance(value, list):
        return "\n".join(value_text(v) for v in value)
    return "" if value is None else str(value)


def cost_text(items):
    totals = {}
    for record in (c for item in items for c in item.get("cost", [])):
        name = "Tavily 整批" if "batch" in record else {"tavily_extract": "Tavily", "firecrawl": "Firecrawl", "scrapedo": "Scrape.do"}.get(record.get("method"))
        value = record.get("batch", record)
        while isinstance(value, dict):
            value = next((value[k] for k in ("creditsUsed", "credits_used", "credits", "cost", "usage") if k in value), None)
        if name and isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0:
            totals[name] = totals.get(name, 0) + value
    return " · ".join(f"{name} {cost:g} 点" for name, cost in totals.items())


def render(result, as_json=False):
    if as_json:
        return json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    command = result["command"]
    names = {"search": "搜索", "fetch": "读取", "map": "网站地图", "github": "GitHub", "wolfram": "计算", "status": "状态", "twitter.search": "推特搜索"}
    items = result.get("items", [])
    if result["ok"]:
        state = "部分降级" if result['status'] == 'partial' else "完成"
        segments = [(f"{names[command]} · {state} · {len(items)} 条", False)]
    else:
        error = result["error"]
        segments = [(f"错误 [{error['code']}]：{line(error['message'])}", False)]
        segments += [(prefix + line(error[k]), False) for k, prefix in (("hint", "你是不是想写："), ("usage", "用法：")) if error.get(k)]
    paths = set()
    engines = {name for name, entry in result.get("coverage", {}).items() if entry["status"] not in ("disabled", "skipped")}
    for n, item in enumerate(items[:50] if command == "map" else items, 1):
        if command == "twitter.search":
            segments.append((f"{n}. " + fields(item, (("author", "@"), ("time", ""), ("url", ""), ("likes", "赞 "))), False))
            segments.append(("   " + line(item.get("text", ""))[:400], True))
        elif command == "fetch":
            state = {"ok": "成功", "rejected": "正文不合格", "failed": "失败"}.get(item["status"], item["status"])
            parts = [f"{n}. {item['url']}", state, *([item["via"]] if item.get("via") else [])]
            if item["status"] != "failed" and item.get("chars"):
                parts.append(f"{item['chars']:,} 字")
            segments.append((" · ".join(parts), False))
            segments += [("   " + prefix + line(item[k])[:1500], True)
                         for k, prefix in (("reason", "原因："), ("preview", "")) if item.get(k)]
        elif command in ("search", "github", "map"):
            tail = "".join(" · " + line(item[k]) for k in ("date", "state", "repo", "updated", "id", "author", "time") if item.get(k))
            if item.get("queries"):
                tail += " · 命中查询 " + ",".join(map(str, item["queries"]))
            if "stars" in item:
                tail += f" · ★{item['stars']}"
            if command == "search" and len(engines) > 1 and item.get("engines"):
                tail += " · " + ", ".join(item["engines"])
            heading = " — ".join(line(item[k])[:120] if k == "title" else item[k] for k in ("title", "url") if item.get(k))
            segments.append((f"{n}. {heading}{tail}", False))
            if item.get("snippet"):
                segments.append(("   " + line(item["snippet"])[:160], True))
        else:
            segments.append((f"{n}. " + line(item.get("text", value_text(item))), True))
        if command in ("search", "wolfram") and item.get("body"):
            segments.append(("   正文：" + item["body"], False))
            paths.add(item["body"])
    labels = {"ok": "正常", "empty": "无结果", "failed": "失败", "skipped": "跳过", "disabled": "未启用"}
    coverage = {name: c for name, c in result.get("coverage", {}).items() if c.get("reason") != "未选择此引擎"}
    if coverage and not (len(coverage) == 1 and next(iter(coverage.values()))["status"] == "ok"):
        segments.append(("各家状态：" + " · ".join(
            f"{name} {labels.get(c['status'], c['status'])}" + (f" {c['count']} 条" if "count" in c and c['status'] not in ("skipped", "failed") else "")
            + (f"（{line(c['reason'])}）" if c.get("reason") else "") for name, c in coverage.items()), True))
    if command == "fetch" and (cost := cost_text(items)):
        segments.append(("花费：" + cost, False))
    if command == "twitter.search" and result["ok"]:
        usage = result.get("usage", {})
        segments.append(("命中缓存，本次未请求上游。" if result.get("cache_hit") else
                         f"本次上游返回 {usage.get('returned_tweets', 0)} 条，估算 {usage.get('estimated_credits', 0)} credits（实际以账单为准）。", False))
        pagination = result.get("pagination", {})
        if pagination.get("has_next_page"):
            segments.append(("下一页：保持查询和排序不变，添加 --cursor " + json.dumps(pagination["next_cursor"]), False))
        else:
            segments.append(("没有可用的下一页游标。", False))
    for warning in result.get("warnings", []):
        segments.append(("注意：" + line(warning), True))
    bodies = [{"path": i["body"], "note": "拒绝" if i.get("status") == "rejected" else ""} for i in items if i.get("body")]
    for file in [*result.get("files", []), *bodies]:
        path = file["path"]
        if path == result.get("result") or path in paths:
            continue
        paths.add(path)
        note = "（不合格，已保存）" if file.get("note", "").startswith("拒绝") else f"（{file['chars']:,} 字）" if file.get("chars") else ""
        segments.append((f"文件：{path}{note}", False))
    if result.get("result"):
        segments.append(("完整结果：" + result["result"], False))
    if result.get("output_error"):
        segments.append(("错误：-o 没有复制：" + line(result["output_error"]), False))
    remaining = max(0, 4000 - sum(len(s) + 1 for s, preview in segments if not preview))
    output = []
    for s, preview in segments:
        if not s:
            continue
        if preview:
            if remaining < 5:
                continue
            s = s if len(s) + 1 <= remaining else s[:remaining - 2] + "…"
            remaining -= len(s) + 1
        output.append(s)
    return "\n".join(output)
