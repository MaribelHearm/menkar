"""唯一的命令树、参数归一和真实误写提示；旧写法只提示，不执行。"""
import argparse
import asyncio
from datetime import date
import difflib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sys
import uuid
from urllib.parse import urlsplit

from .config import Settings
from .runner import execute
from .util import ToolError
from .output import Failure, render

# 常见误写对照表；值是新命令，动态部分从原参数提取。
HINTS = {
    "enhanced_search": "search", "web_search": "search", "ddg": "search", "duckduckgo": "search",
    "github_search": "github", "tools": "status", "info": "status", "get_sources": "status",
    "research": "search", "extract": "fetch", "web": "search",
    "search fetch": "fetch", "search request": "search",
}


def mistaken(argv, parser):
    words, opts, payload = [], {}, {}
    tokens = iter(argv)
    for word in tokens:
        if word.lstrip().startswith("{"):
            try:
                data = json.loads(word)
                if isinstance(data, dict):
                    payload.update(data)
                    opts["object"] = len(words)
            except ValueError:
                pass
        if word.startswith("-"):
            key, equal, value = word.partition("=")
            if key in ("--query", "--url", "--limit", "--max-results", "-n", "-o", "--config", "--actions", "--engine", "--via", "--grep", "--site", "--exclude", "--fresh", "--read", "--lang", "--country", "--from", "--to", "--repo", "--sort", "--cursor"):
                opts[key] = value if equal else next(tokens, "")
            else:
                opts[key] = True
        else:
            words.append(word)
    if not words:
        return None
    new = words[0] in parser._subparsers._group_actions[0].choices
    target = HINTS.get(" ".join(words[:2])) or HINTS.get(words[1] if new and len(words) > 1 else words[0])
    if words[0] in ("search", "github") and len(words) == 1 and "--query" in opts:
        target = words[0]
    elif words[0] == "fetch" and len(words) == 2 and opts.get("object"):
        target = "fetch"
    elif new and not (opts.get("object", 0) >= 2 or "--query" in opts or "--url" in opts):
        return None
    if not target:
        return None
    params = payload.get("params") if isinstance(payload.get("params"), dict) else payload
    query = opts.get("--query") or params.get("query") or params.get("keyword") or params.get("question")
    url = opts.get("--url") or params.get("url")
    urls = params.get("urls") or ([url] if url else [])
    candidates = [w for w in words if not w.lstrip().startswith("{") and w not in HINTS and w not in ("search", "get", "fetch", "github")]
    if target in ("search", "github"):
        suggestion = "web " + target + " " + json.dumps(str(query or (candidates[-1] if candidates else "关键词")), ensure_ascii=False)
    elif target == "fetch":
        values = urls or [w for w in words if w.startswith(("https://", "http://"))] or ["网址"]
        suggestion = "web fetch " + " ".join(str(v) for v in values)
    else:
        suggestion = "web " + target
    limit = opts.get("--limit") or opts.get("--max-results") or opts.get("-n") or params.get("max_results") or params.get("maxResults")
    if limit and target in ("search", "github"):
        suggestion += " --limit " + str(limit)
    if opts.get("-o"):
        suggestion += " -o " + shlex.quote(opts["-o"])
    return suggestion


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, examples=(), intro="", **kwargs):
        super().__init__(*args, allow_abbrev=False, formatter_class=argparse.RawTextHelpFormatter, **kwargs)
        self.examples, self.intro = examples, intro
        self._positionals.title, self._optionals.title = "位置参数", "参数"
        self._actions[0].help = "查看本命令的例子和全部参数"
        self.set_defaults(_parser=self)
        for names, kwargs in [(("--json",), dict(action="store_true", help="需要程序解析时，输出一行完整 JSON")),
                              (("--config",), dict(metavar="文件", help="指定 TOML 配置文件（默认 ~/.config/menkar/config.toml）")),
                              (("-o",), dict(dest="output", metavar="路径", help="额外保存主文件；多文件须用目录，不覆盖已有文件")),
                              (("--force",), dict(action="store_true", help="与 -o 一起用，允许覆盖已有文件"))]:
            self.add_argument(*names, default=argparse.SUPPRESS, **kwargs)

    def format_help(self):
        examples = "常用：\n" + "\n".join("  " + e for e in self.examples) + "\n\n"
        return (self.intro + "\n\n" if self.intro else "") + examples + super().format_help().replace("usage:", "用法:")

    def error(self, message):
        hint = ""
        if message.startswith("unrecognized arguments:"):
            for option in re.findall(r"(?<!\S)--?[\w-]+", message):
                if option not in self._option_string_actions and (matches := difflib.get_close_matches(option, self._option_string_actions, n=1, cutoff=0.7)):
                    hint = matches[0]
                    break
        replacements = (("the following arguments are required:", "缺少必要参数："),
                        ("unrecognized arguments:", "不支持这些参数："), ("invalid choice:", "取值无效："),
                        ("choose from", "可选"), ("argument ", "参数 "),
                        ("expected one argument", "需要一个值"), ("not allowed with argument", "不能同时使用参数"))
        for old, new in replacements:
            message = message.replace(old, new)
        usage = " ".join(self.format_usage().split(":", 1)[1].split())
        raise Failure("USAGE", message, hint,
                      (usage if len(usage) <= 200 else usage[:199] + "…") + "（完整见 " + self.prog + " --help）")


def integer(low=1, high=None):
    def parse(value):
        try:
            number = int(value)
            if number < low or (high is not None and number > high):
                raise ValueError
            return number
        except ValueError:
            raise argparse.ArgumentTypeError(f"需要 {low} 以上的整数" + (f"，最多 {high}" if high else "")) from None
    return parse


def nonempty(value):
    if not value.strip():
        raise argparse.ArgumentTypeError("内容不能为空")
    return value


def url(value):
    try:
        parts = urlsplit(value)
        valid = parts.scheme in ("https", "http") and parts.hostname and parts.port != 0
    except ValueError:
        valid = False
    if not valid:
        raise argparse.ArgumentTypeError("网址须以 http:// 或 https:// 开头，并包含主机名")
    return value


def day(value):
    try:
        if date.fromisoformat(value).isoformat() != value:
            raise ValueError
        return value
    except ValueError:
        raise argparse.ArgumentTypeError("日期用 YYYY-MM-DD，例如 2026-11-01") from None


def csv(value):
    values = list(dict.fromkeys(s.strip() for s in value.split(",") if s.strip()))
    if not values:
        raise argparse.ArgumentTypeError("至少填写一个值，用逗号分开")
    return values


def engines(value):
    values = [{"ddg": "ddgs", "duckduckgo": "ddgs"}.get(v, v) for v in csv(value)]
    if any(v not in ("tavily", "firecrawl", "ddgs") for v in values):
        raise argparse.ArgumentTypeError("引擎可选 tavily、firecrawl、ddgs（也认 ddg、duckduckgo）")
    return list(dict.fromkeys(values))


def actions(value):
    try:
        data = json.loads(value)
        if not isinstance(data, list) or not all(isinstance(a, dict) for a in data):
            raise ValueError
        return data
    except ValueError:
        raise argparse.ArgumentTypeError("页面动作须为 JSON 对象数组，例如 '[{\"type\":\"wait\",\"milliseconds\":1000}]'") from None


def limit(parser, default=10, maximum=50):
    parser.add_argument("--limit", "-n", "--max-results", type=integer(1, maximum), default=default, metavar="N",
                        help=f"控制返回条数（默认 {default}，最多 {maximum}）；搜索时每条查询也取此数")


def tree():
    root = Parser(prog="web", intro="web：搜索、读网页、查项目和计算。完整内容存成文件，直接 cat 路径就能读。",
                  examples=['web search "关键词" "换个说法" --read 3', 'web fetch https://example.com',
                            'web github "asyncio" --repo python/cpython'])
    commands = root.add_subparsers(dest="command", required=True, title="命令", metavar="命令")

    def command(parent, name, help, examples, aliases=()):
        return parent.add_parser(name, aliases=aliases, help=help, examples=examples)

    p = command(commands, "search", "网页搜索：原查询并发，合并去重", [
        'web search "关键词"', 'web search "q1" "q2" --limit 5 --read 3',
        'web search "最新进展" --fresh week --site example.com'])
    p.add_argument("queries", nargs="+", type=nonempty, metavar="关键词", help="一个或多个查询，原样并发，不改写、不加词；最多 6 条")
    limit(p, maximum=20)
    p.add_argument("--read", type=integer(0, 20), default=0, metavar="N", help="顺便读取融合排序后前 N 篇正文，失败自动回退（默认 0）")
    p.add_argument("--fresh", choices=("day", "week", "month", "year"), help="只找近期内容时使用")
    for name, desc in (("site", "只要这些站点"), ("exclude", "排除这些站点")):
        p.add_argument("--" + name, type=csv, default=[], metavar="a.com,b.com", help=desc + "，用逗号分开")
    p.add_argument("--engine", dest="engines", type=engines, metavar="引擎列表",
                   help="指定 tavily,firecrawl,ddgs；默认用 ddgs（DuckDuckGo 等公开搜索源）和已配密钥的引擎，ddgs 也认 ddg、duckduckgo")
    p.add_argument("--deep", action="store_true", help="需要更深入检索时用 Tavily advanced（2 点额度）；默认 fast")
    p.add_argument("--exact", action="store_true", help="要求精确匹配查询文字时使用")
    p.add_argument("--news", action="store_true", help="查新闻时使用新闻索引")
    p.add_argument("--lang", metavar="zh", help="希望结果使用指定语言时填写")
    p.add_argument("--country", metavar="cn", help="希望搜索面向指定国家时填写")
    p.add_argument("--from", dest="from_date", type=day, metavar="日期", help="限定最早发布日期（YYYY-MM-DD）")
    p.add_argument("--to", dest="to_date", type=day, metavar="日期", help="限定最晚发布日期（YYYY-MM-DD）")
    p.add_argument("--no-cache", action="store_true", help="需要重新搜索时跳过结果缓存")
    p = command(commands, "fetch", "读正文：自动尝试下一种手段", [
        'web fetch https://example.com', 'web fetch https://a.com/1 https://b.com/2 --grep 价格',
        'web fetch --url https://example.com -o page.md'])
    p.add_argument("urls", nargs="*", action="extend", default=[], type=url, metavar="网址", help="一个或多个网址；多个先并发直连，失败的整批交给 Tavily，再逐个回退")
    p.add_argument("--url", dest="urls", action="append", type=url, metavar="网址", help="读取单个网址时也可用此写法，可重复")
    p.add_argument("--via", choices=("direct", "tavily", "firecrawl", "scrapedo", "archive"), help="先尝试这家，其余按原顺序回退")
    p.add_argument("--grep", metavar="关键词", help="屏幕只预览匹配段落；文件永远保存全文")
    p.add_argument("--html", action="store_true", help="需要原始网页时使用")
    p.add_argument("--country", metavar="XX", help="Scrape.do / Firecrawl 需要指定出口国家时使用")
    p.add_argument("--render", action="store_true", help="与 --via scrapedo 一起渲染脚本，最多 25 点；默认回退最多 10 点")
    p.add_argument("--network", action="store_true", help="只用 Scrape.do 渲染并抓网络请求，最多 5 点，不降为普通读取")
    p.add_argument("--actions", type=actions, metavar="JSON", help="需要等待、点击或滚动时给 Firecrawl 页面动作数组（高级用法）")
    p = command(commands, "map", "列出网站页面网址", ['web map https://docs.example.com',
        'web map https://docs.example.com --grep install', 'web map https://docs.example.com --limit 100'])
    p.add_argument("url", type=url, metavar="网站", help="要列出页面的网站根网址")
    p.add_argument("--grep", help="屏幕上只显示匹配网址；links 文件保留全部结果")
    limit(p, 200, 5000)
    p = command(commands, "github", "搜 issue、PR、仓库或代码", ['web github "报错原文" --issues',
        'web github "timeout" --repo owner/repo --prs', 'web github "搜索工具" --repos --sort stars'])
    p.add_argument("query", type=nonempty, metavar="关键词", help="错误原文或 GitHub 查询语法")
    group = p.add_mutually_exclusive_group()
    for flag, kind, desc in (("issues", "issues", "问题单（默认）"), ("prs", "prs", "拉取请求"), ("repos", "repos", "仓库"), ("code", "code", "代码，需要配置 GITHUB_TOKEN")):
        group.add_argument("--" + flag, action="store_const", const=kind, dest="kind", help="搜索" + desc)
    p.set_defaults(kind="issues")
    p.add_argument("--repo", metavar="所有者/仓库", help="限定在一个仓库内搜索")
    p.add_argument("--sort", help="issue/PR：comments,reactions,created,updated,interactions；仓库：stars,forks,updated,help-wanted-issues；代码不排序")
    limit(p)
    p = command(commands, "twitter", "推特 / X 搜索（TwitterAPI.io 已停服）", [
        'web twitter search "from:OpenAI -filter:replies"',
        'web twitter search "人工智能 lang:zh" --sort top'])
    sub = p.add_subparsers(dest="action", required=True, title="动作", metavar="动作")
    p = command(sub, "search", "搜索一页推文", [
        'web twitter search "from:OpenAI -filter:replies"',
        'web twitter search "AI" --sort top',
        'web twitter search "AI" --cursor "上次的 next_cursor"'])
    p.intro = "TwitterAPI.io 已于 2026-12-19 停服，当前无法获取新结果。以下为原接口用法。\n每次只请求一页，最多 20 条；不自动翻页或重试。相同请求默认缓存 10 分钟。\n按上游返回条数计费，空结果也有最低费用；全文与原始数据保存在结果文件。"
    p.add_argument("query", type=nonempty, metavar="查询", help="原样传给上游；支持 from:、lang:、since_time:、until_time:，最多 512 字符")
    p.add_argument("--sort", choices=("latest", "top"), default="latest", help="最新或热门（默认 latest）")
    p.add_argument("--cursor", type=nonempty, help="用上次 next_cursor 取下一页，查询和排序保持不变")
    p.add_argument("--no-cache", action="store_true", help="跳过缓存，重新请求会再次消耗额度")
    p = command(commands, "wolfram", "计算和数值事实", ['web wolfram "100 USD to CNY"',
        'web wolfram "2+2" --short', 'web wolfram "integrate x^2" --full'])
    p.add_argument("query", type=nonempty, metavar="问题", help="计算式、单位换算或数值问题")
    group = p.add_mutually_exclusive_group()
    group.add_argument("--short", action="store_const", const="short", dest="mode", help="只要简短答案")
    group.add_argument("--full", action="store_const", const="full", dest="mode", help="需要完整 pods 时使用")
    p.set_defaults(mode="auto")
    p = command(commands, "status", "查看各家剩余额度", ['web status', 'web status --refresh', 'web status --verbose'])
    p.add_argument("--refresh", action="store_true", help="现查额度；默认只读缓存并显示查询时间")
    p.add_argument("--verbose", action="store_true", help="需要排查单个 key 时逐项列出（不显示密钥）")
    return root


def parse(argv):
    parser = tree()
    hint = mistaken(argv, parser)
    if hint:
        raise Failure("USAGE", "这是旧写法，请使用新命令", hint, "web 命令 --help")
    namespace, extras = parser.parse_known_args(argv)
    data = vars(namespace)
    active = data.pop("_parser", parser)
    if extras:
        active.error("unrecognized arguments: " + " ".join(extras))
    command = ".".join(filter(None, (data.pop("command"), data.pop("action", None))))
    host = {k: data.pop(k) for k in ("json", "config", "output", "force") if k in data}
    if host.get("force") and not host.get("output"):
        raise Failure("USAGE", "--force 需要和 -o 一起使用", "web … -o 路径 --force")
    if command == "fetch":
        unique = list(dict.fromkeys(data["urls"]))
        if unique != data["urls"]:
            host["warnings"] = ["重复网址已合并"]
        data["urls"] = unique
        if not data["urls"] or len(data["urls"]) > 20:
            raise Failure("USAGE", "fetch 需要 1～20 个网址", "web fetch https://example.com", "web fetch 网址 [网址 …]")
    if command == "search":
        if len(data["queries"]) > 6:
            raise Failure("USAGE", "一次最多 6 条查询", "web search \"q1\" \"q2\"")
        if data.get("from_date") and data.get("to_date") and data["from_date"] > data["to_date"]:
            raise Failure("USAGE", "--from 不能晚于 --to", "web search \"关键词\" --from 2026-01-01 --to 2026-11-01")
    if command == "twitter.search" and len(data["query"]) > 512:
        raise Failure("USAGE", "推特查询最多 512 字符", "web twitter search --help")
    if command == "github":
        sorts = {"issues": ("comments", "reactions", "created", "updated", "interactions"), "prs": ("comments", "reactions", "created", "updated", "interactions"), "repos": ("stars", "forks", "updated", "help-wanted-issues"), "code": ()}
        if data.get("sort") and data["sort"] not in sorts[data["kind"]]:
            raise Failure("USAGE", "当前 GitHub 搜索类型不支持这个 --sort", "web github --help")
        if data.get("repo") and not re.fullmatch(r"[\w.-]+/[\w.-]+", data["repo"]):
            raise Failure("USAGE", "--repo 需要 所有者/仓库", 'web github "关键词" --repo owner/repo')
    return command, {k: v for k, v in data.items() if v is not None}, host


def copy_output(result, output, force=False):
    files = {f["path"]: f for f in result.get("files", []) if f["kind"] != "result" and not f.get("note", "").startswith("拒绝")}
    if not files:
        raise Failure("NOT_FOUND", "这次没有可复制的文件")
    dest = Path(output).expanduser().absolute()
    directory = dest.is_dir() or str(output).endswith(os.sep)
    if len(files) > 1 and not directory:
        raise Failure("USAGE", "有多个主文件，-o 必须指定目录", "web … -o 输出目录/", "web … -o 路径 [--force]")
    targets = [dest / Path(path).name if directory else dest for path in files]
    if len(set(targets)) != len(targets):
        raise Failure("USAGE", "主文件同名，请分别复制到不同路径")
    for target in targets:
        if target.exists() and not force:
            raise Failure("USAGE", f"文件已存在：{target}", "web … -o 路径 --force", "web … -o 路径 [--force]")
        if target.is_dir():
            raise Failure("USAGE", f"目标是目录：{target}")
    for file, target in zip(files.values(), targets):
        target.parent.mkdir(parents=True, exist_ok=True)
        if Path(file["path"]).resolve() == target.resolve():
            continue
        temp = target.with_name("." + target.name + "." + uuid.uuid4().hex + ".tmp")
        try:
            shutil.copyfile(file["path"], temp)
            if force:
                temp.replace(target)
            else:
                os.link(temp, target)  # No overwrite even if another process created the target meanwhile.
        finally:
            temp.unlink(missing_ok=True)
        result.setdefault("files", []).append({**file, "path": str(target), "note": "额外副本"})


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    command = ""
    try:
        command, arguments, host = parse(argv)
        settings = Settings.load(host.get("config"))
        state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "menkar"
        request = dict(v=1, command=command, args=arguments, state=str(state))
        result = asyncio.run(execute(request, settings=settings))
        if host.get("warnings"):
            result.setdefault("warnings", []).extend(host["warnings"])
        if host.get("output"):
            try:
                copy_output(result, host["output"], host.get("force", False))
            except (Failure, OSError) as exc:
                result["output_error"] = str(exc)
    except ToolError as exc:
        result = Failure(exc.code, str(exc)).result(command)
    except (Failure, OSError) as exc:
        result = (exc if isinstance(exc, Failure) else Failure("CONFIG", f"本机文件操作失败：{exc}")).result(command)
    print(render(result, "--json" in argv))
    return 0 if result["ok"] and not result.get("output_error") else 2
