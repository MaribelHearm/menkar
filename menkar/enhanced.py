"""原查询并发检索，保留 URL 去重和 k=60 的倒数排名融合。"""
import asyncio
import re

from . import results
from .config import RETRIEVERS
from .fetch import run_fetch
from .urls import canonicalize, dedupe_sources, hostname, normalize_url
from .util import error_text

RRF_K = 60
TIME_RANGES = {"day": "d", "week": "w", "month": "m", "year": "y"}


def search_options(args):
    opts = {"search_depth": "advanced" if args.get("deep") else "fast",
            "include_domains": [hostname(v if "://" in v else "https://" + v) for v in args.get("site", [])],
            "exclude_domains": [hostname(v if "://" in v else "https://" + v) for v in args.get("exclude", [])]}
    for key, target in (("fresh", "time_range"), ("from_date", "start_date"), ("to_date", "end_date"), ("lang", "language"), ("country", "country")):
        if args.get(key):
            opts[target] = args[key]
    if args.get("exact"):
        opts["exact_match"] = True
    if args.get("news"):
        opts["topic"] = "news"
    return opts


def tavily_options(opts):
    out = {k: v for k, v in opts.items() if v}
    if opts["include_domains"]:
        out["include_domains_mode"] = "restrict"
    return out


def firecrawl_options(opts):
    out = {}
    for key, target in (("include_domains", "includeDomains"), ("exclude_domains", "excludeDomains"), ("country", "country")):
        if opts.get(key):
            out[target] = opts[key]
    if opts.get("time_range"):
        out["tbs"] = "qdr:" + TIME_RANGES[opts["time_range"]]
    if opts.get("topic") == "news":
        out["sources"] = ["news"]
    return out


def ddgs_region(opts):
    language = opts.get("language", "")
    parts = language.lower().split("-")
    country = opts.get("country") or (parts[1] if len(parts) == 2 else "")
    lang = parts[0] or "en"
    if re.fullmatch("[a-zA-Z]{2}", country) and re.fullmatch("[a-z]{2}", lang):
        return f"{country.lower()}-{lang}", [k for k in ("country", "language") if opts.get(k)]
    return None, []


def _in_domains(url, domains):
    host = hostname(url)
    return any(host == d or host.endswith("." + d) for d in domains)


async def run_search(ctx, args):
    queries, limit = args["queries"], args.get("limit", 10)
    engines = args.get("engines")
    if engines is None:
        engines = [name for name in RETRIEVERS if name == "ddgs" or getattr(ctx.settings, name + "_keys")]
    opts = search_options(args)
    coverage = {name: {"status": "disabled", "reason": "未选择此引擎"} for name in RETRIEVERS if name not in engines}
    jobs, warnings = [], []
    region, mapped = ddgs_region(opts)
    for name in engines:
        if ctx.backends.provider_exhausted(name):
            coverage[name] = {"status": "failed", "reason": "额度用完", "count": 0}
            continue
        for q in queries:
            if name == "tavily":
                job = ctx.backends.tavily_search(q, limit, options=tavily_options(opts))
            elif name == "firecrawl":
                job = ctx.backends.firecrawl_search(q, limit, options=firecrawl_options(opts))
            else:
                job = ctx.backends.ddg_search(q, limit, ctx.settings.ddgs_timeout_s,
                    timelimit=TIME_RANGES.get(opts.get("time_range")), **({"region": region} if region else {}))
            jobs.append((name, q, job))
    outcomes = await asyncio.gather(*(job for _, _, job in jobs), return_exceptions=True)
    lists, errors, failure_codes = [], {}, []
    for (name, q, _), outcome in zip(jobs, outcomes):
        entry = coverage.setdefault(name, {"status": "ok", "count": 0})
        if isinstance(outcome, BaseException):
            errors.setdefault(name, []).append(error_text(outcome))
            failure_codes.append(getattr(outcome, "code", "UPSTREAM"))
            continue
        if name == "ddgs":
            items, error = outcome
            if error:
                errors.setdefault(name, []).append(error)
        else:
            items = outcome
        for item in items:
            item["queries_hit"] = [q]
        entry["count"] += len(items)
        lists.append(items)
    for name in engines:
        entry = coverage[name]
        if name in errors:
            entry.update(status="ok" if entry["count"] else "failed", reason="；".join(errors[name])[:300])
            warnings.append(f"{name} 部分查询失败：{entry['reason']}")
        elif entry.get("status") == "ok" and not entry["count"]:
            entry["status"] = "empty"
        ignored = []
        if name in ("firecrawl", "ddgs"):
            ignored = [k for k in ("start_date", "end_date", "exact_match", "language") if k in opts and k not in mapped]
        if name == "ddgs":
            ignored += [k for k in ("country", "topic") if k in opts and k not in mapped]
        if ignored:
            warnings.append(f"{name} 不支持这些筛选：" + ", ".join(ignored))
    ctx.details["search"] = {"lists": lists, "queries": queries, "filters": opts}
    await canonicalize(ctx, [item for items in lists for item in items])
    fused, kept = {}, []
    for items in lists:
        rank = 0
        for item in items:
            url = item.get("url", "")
            if not url or (opts["include_domains"] and not _in_domains(url, opts["include_domains"])) or _in_domains(url, opts["exclude_domains"]):
                continue
            rank += 1
            key = normalize_url(url)
            fused[key] = fused.get(key, 0.0) + 1.0 / (RRF_K + rank)
            kept.append(item)
    merged = dedupe_sources(kept)
    for source in merged:
        source["rrf"] = round(fused.get(normalize_url(source["url"]), 0.0), 5)
    merged.sort(key=lambda source: -source["rrf"])
    ctx.details["search"]["merged"] = merged
    if not merged:
        code = "QUOTA" if all(ctx.backends.provider_exhausted(name) for name in engines) else "UPSTREAM"
        if failure_codes and set(failure_codes) == {"CONFIG"} and all(coverage[n]["status"] == "failed" for n in engines):
            code = "CONFIG"
        return results.problem("search", code, "没有找到搜索结果，请查看各家状态", coverage=coverage)
    items = [{"title": s["title"], "url": s["url"], "snippet": s["snippet"], "engines": s["providers_seen"],
              "queries": [n for n, q in enumerate(queries, 1) if q.strip() in s["queries_hit"]],
              **({"date": s["published_date"]} if s.get("published_date") else {})} for s in merged[:limit]]
    partial = bool(warnings) or any(coverage[n]["status"] == "failed" for n in engines)
    if args.get("read"):
        fetched = await run_fetch(ctx, {"urls": [s["url"] for s in items[:args["read"]]]})
        for item, body in zip(items, fetched.get("items", [])):
            if body["status"] == "ok" and body.get("body"):
                item["body"] = body["body"]
            elif body["status"] != "ok":
                warnings.append(f"正文读取失败 {item['url']}：{body.get('reason', '正文不合格')}")
        partial |= fetched["status"] != "ok"
        warnings.extend(fetched.get("warnings", []))
    return results.make("search", items, partial=partial, coverage=coverage, warnings=warnings)
