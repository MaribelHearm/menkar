"""Public fetch: local extraction, Tavily basic, Firecrawl, Scrape.do, then Wayback.

Explicit mode moves that provider first; actions move Firecrawl first. Network capture
is a Scrape.do operation and never silently becomes an ordinary page fetch.
"""
import asyncio
import ipaddress
import json
from typing import Any
from urllib.parse import urlsplit

import httpx

from . import results
from .context import Context
from .guard import BlockedURL, check_url
from .quality import classify_fetch_error, classify_fetch_exception, extract_html, looks_like_raw_html, page_quality
from .util import error_text
from .validation import country_code

DEFAULT_ORDER = ["direct", "tavily_extract", "firecrawl", "scrapedo", "wayback"]
PROVIDERS = {"tavily_extract": "tavily", "firecrawl": "firecrawl", "scrapedo": "scrapedo"}


def _public_host(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return "." in host and host != "localhost" and not host.endswith((".local", ".internal", ".lan"))
    return address.is_global


def _failed(method: str, error: str, **extra) -> dict:
    return {"method": method, "status": "failed", "error": error,
            "error_class": classify_fetch_error(error), **extra}


def network_preview(payload: dict) -> list[dict]:
    """Project request metadata only; response bodies stay exclusively in the artifact."""
    entries = payload.get("network") or payload.get("networkRequests") or payload.get("requests") or []
    if isinstance(entries, dict):
        entries = entries.get("requests") or []
    out = []
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        request = entry.get("request") or {}
        response = entry.get("response") or {}
        headers = response.get("headers") or entry.get("headers") or {}
        content_type = entry.get("contentType") or response.get("contentType")
        if isinstance(headers, dict):
            content_type = content_type or next((v for k, v in headers.items() if k.lower() == "content-type"), None)
        body = response.get("body", entry.get("body", entry.get("content")))
        size = response.get("size", entry.get("size"))
        if size is None and body is not None:
            size = len((body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)).encode())
        out.append({"url": entry.get("url") or request.get("url") or response.get("url"),
                    "content_type": content_type, "size_bytes": size})
    return out


def direct_gone(value, info):
    return info.get("http_status") in (404, 410) or (value and str(value[1]).split(":")[0:2] in (["direct", "404"], ["direct", "410"]))


async def _fetch_one(ctx: Context, url: str, arguments: dict[str, Any], scrapedo, *, direct=None, batch=None):
    mode = {"direct": "direct", "tavily": "tavily_extract", "firecrawl": "firecrawl", "scrapedo": "scrapedo", "archive": "wayback"}[arguments["via"]] if arguments.get("via") else "auto"
    prefer = "html" if arguments.get("html") else "markdown"
    country = arguments.get("country")
    actions = arguments.get("actions")
    capture = arguments.get("network", False)
    render = capture or (mode == "scrapedo" and arguments.get("render", False))
    order = list(DEFAULT_ORDER) if mode == "auto" else [mode, *[m for m in DEFAULT_ORDER if m != mode]]
    if actions is not None:
        order = ["firecrawl", *[m for m in order if m != "firecrawl"]]
    if capture:
        order = ["scrapedo"]
    attempts, attempted, warnings = [], [], []
    if arguments.get("render") and mode != "scrapedo" and not capture:
        warnings.append("--render 仅在 --via scrapedo 时生效")
    if capture and actions is not None:
        warnings.append("--network 只使用 Scrape.do，忽略 --actions")
    skip_tavily = gone = False

    detail = ctx.details.setdefault("fetch", {}).setdefault(url, {})
    detail.update(planned_chain=order, attempted_chain=attempted, attempts=attempts, warnings=warnings)
    rejected_bodies = []

    def rejected(method, content):
        if content:
            rejected_bodies.append((method, content))
            return ctx.save(url, content, method, accepted=False, main=False)
        return {}

    def success(method, content, *, field="markdown", final_url=None, content_type=None, title=None, extra=None):
        detail.update(final_url=final_url, field=field, content_type=content_type, title=title, **(extra or {}))
        return {"url": url, "final_url": final_url or url, "status": "ok", "via": method,
                **ctx.save(url, content, method, grep=arguments.get("grep"))}

    try:
        await check_url(url, ctx.settings)
    except BlockedURL as exc:
        attempts.append(_failed("guard", str(exc)))
        return {"url": url, "status": "failed", "reason": "内网护栏拒绝访问：" + str(exc), "code": "BLOCKED"}

    for method in order:
        if gone and method != "wayback":
            attempts.append({"method": method, "status": "skipped", "reason": "直连返回 404/410，只尝试网页存档"})
            continue
        provider = PROVIDERS.get(method)
        if provider and ctx.backends.provider_exhausted(provider):
            attempts.append({"method": method, "status": "quota_exhausted", "reason": "all keys exhausted"})
            continue
        if method == "tavily_extract" and skip_tavily and batch is None:
            attempts.append({"method": method, "status": "skipped", "reason": "direct detected anti-bot page or JS shell"})
            continue
        attempted.append(method)
        info = {}
        try:
            if method == "direct":
                if direct is not None:
                    info.update(direct["info"])
                    if "error" in direct:
                        raise direct["error"]
                value = direct["value"] if direct is not None else await ctx.backends.fetch_direct(url, info=info, prefer=prefer)
                content, err, final, ct, title = value
                gone = direct_gone(value, info)
                saved = rejected(method, info.pop("rejected_content", ""))
                if err is None:
                    attempts.append({"method": method, "status": "ok", **info})
                    return success(method, content, field="html" if looks_like_raw_html(content, ct) else "text",
                                   final_url=final, content_type=ct, title=title,
                                   extra={"extractor": info.get("extractor", "pypdf" if ct == "application/pdf" else "none")})
                skip_tavily = any(reason in err for reason in ("anti_bot_detected", "js_shell", "script_heavy"))
                attempts.append(_failed(method, err, **info, **saved))
            elif method == "tavily_extract":
                if batch is not None and "error" in batch:
                    raise batch["error"]
                extracted = batch["results"].get(url, []) if batch is not None else await ctx.backends.tavily_extract([url], depth="basic", info=info)
                first = extracted[0] if extracted else {}
                content = str(first.get("raw_content") or "")
                bad, reason = page_quality(content, "text/markdown")
                records = info.pop("attempts", [])
                attempts.extend(records)
                if not bad:
                    if not records:
                        attempts.append({"method": method, "status": "ok", **info})
                    return success(method, content, field="raw_content", final_url=first.get("url"), title=first.get("title"))
                rejection = _failed(method, reason, **rejected(method, content))
                if records:
                    records[-1].update(rejection)
                else:
                    attempts.append({**info, **rejection})
            elif method == "firecrawl":
                content, errors, title = await ctx.backends.fetch_firecrawl(url, info=info, country=country, actions=actions)
                saved = rejected(method, info.pop("rejected_content", ""))
                for raw in info.pop("rejected_contents", []):
                    attempts.append({"method": method, "status": "rejected", **rejected(method, raw)})
                records = info.pop("attempts", [])
                attempts.extend(records)
                if content:
                    if records:
                        records[-1]["status"] = "ok"
                    else:
                        attempts.append({"method": method, "status": "ok"})
                    return success(method, content, title=title, extra={"firecrawl_cache": info})
                attempts.append(_failed(method, "; ".join(errors) or "missing_credentials", **saved))
            elif method == "scrapedo":
                content, errors = await scrapedo(url, country=country, render=render, capture_network=capture, info=info)
                records = info.get("attempts", [])
                attempts.extend(records)
                for raw in info.get("rejected_contents", []):
                    attempts.append({"method": method, "status": "rejected", **rejected(method, raw)})
                if capture and "network_payload" in info:
                    payload = info["network_payload"]
                    preview = network_preview(payload)
                    recognized = any(isinstance(payload.get(k), list) for k in ("network", "networkRequests", "requests"))
                    if not recognized:
                        warnings.append("无法识别网络请求列表格式，完整返回已保存")
                    detail.update(network_format_recognized=recognized, requests=preview)
                    item = success("scrapedo", json.dumps(payload, ensure_ascii=False))
                    lines = [f"{p['url']} | {p['content_type']} | {p['size_bytes']} 字节" for p in preview]
                    keyword = arguments.get("grep", "").casefold()
                    item["preview"] = "\n".join(s for s in lines if keyword in s.casefold())[:1500]
                    return item
                if content:
                    if not records:
                        attempts.append({"method": method, "status": "ok"})
                    return success(method, content, field="html" if looks_like_raw_html(content) else "markdown")
                if not records:
                    attempts.append(_failed(method, "; ".join(errors) or "missing_credentials"))
            elif method == "wayback":
                if not _public_host(url):
                    attempts.append({"method": method, "status": "skipped", "reason": "not a public host"})
                    continue
                snapshot = await ctx.backends.wayback_snapshot(url)
                if not snapshot:
                    attempts.append(_failed(method, "wayback:no_snapshot"))
                    continue
                raw, ct = await ctx.backends.fetch_archived(snapshot["raw_url"])
                title, content, reason = None, raw, None
                field = "html" if looks_like_raw_html(raw, ct) else "text"
                if field == "html" and prefer != "html":
                    title, content, reason = await asyncio.to_thread(extract_html, raw, url, prefer)
                    field = "markdown" if prefer == "markdown" else "text"
                if reason is None:
                    bad, reason = page_quality(content, "text/plain" if field != "html" else "text/html")
                if reason:
                    attempts.append(_failed(method, reason, **rejected(method, raw)))
                    continue
                ts = snapshot["timestamp"]
                warnings.append(f"存档：读取的是 {ts[:4]}-{ts[4:6]}-{ts[6:8]} 的网页快照")
                attempts.append({"method": method, "status": "ok"})
                return success(method, content, field=field, final_url=snapshot["url"], title=title,
                               extra={"archived": True, "snapshot_timestamp": ts, "snapshot_url": snapshot["url"]})
        except (httpx.HTTPError, ValueError, TimeoutError) as exc:
            saved = rejected(method, info.pop("rejected_content", ""))
            info.pop("network_payload", None)
            info.pop("rejected_contents", None)
            records = info.pop("attempts", [])
            attempts.extend(r for r in records if r not in attempts)
            status = "quota_exhausted" if provider and ctx.backends.provider_exhausted(provider) else "failed"
            attempts.append({**_failed(method, f"{method}:{classify_fetch_exception(exc)}:{error_text(exc)}", **info, **saved),
                             "status": status})

    error = "全部读取手段失败：" + "; ".join(f"{a['method']}:{a.get('error') or a.get('reason') or a['status']}" for a in attempts)
    item = {"url": url, "status": "rejected" if rejected_bodies else "failed", "reason": error}
    if any(a.get("error_class") == "blocked_private_address" for a in attempts):
        item["code"] = "BLOCKED"
    elif any(a.get("status") == "quota_exhausted" for a in attempts):
        item["code"] = "QUOTA"
    if rejected_bodies:
        method, body = rejected_bodies[-1]
        item.update(via=method, **ctx.save(url, body, method, accepted=False, grep=arguments.get("grep")))
    return item


async def run_fetch(ctx: Context, arguments: dict[str, Any]):
    arguments = {**arguments, "country": country_code(arguments.get("country"))}
    urls = arguments["urls"]
    ctx.details["body_order"] = urls
    remaining = 5 if arguments.get("network") else 25 if arguments.get("via") == "scrapedo" and arguments.get("render") else 10
    slots, budget_lock = asyncio.Semaphore(5), asyncio.Lock()

    async def scrapedo(url, *, info, **options):
        nonlocal remaining
        async with budget_lock:
            if remaining <= 0:
                info["attempts"] = [{"method": "scrapedo", "status": "skipped", "reason": "本次 Scrape.do 预算已用完"}]
                return "", []
            try:
                return await ctx.backends.fetch_scrapedo(url, max_credits=remaining, info=info, **options)
            finally:
                remaining -= info.get("reserved_credits", 0)

    direct, batch, eligible, batch_attempts = {}, None, [], []
    # Explicit provider, raw HTML, actions and network capture keep their per-page chain.
    if len(urls) > 1 and not (arguments.get("via") or arguments.get("html") or arguments.get("actions") is not None or arguments.get("network")):
        async def prefetch(url):
            info = {}
            try:
                async with slots:
                    await check_url(url, ctx.settings)
                    return {"value": await ctx.backends.fetch_direct(url, info=info), "info": info}
            except (httpx.HTTPError, ValueError, TimeoutError) as exc:
                return {"error": exc, "info": info}

        direct = dict(zip(urls, await asyncio.gather(*(prefetch(url) for url in urls))))
        eligible = [url for url, d in direct.items() if not isinstance(d.get("error"), BlockedURL)
                    and ("error" in d or d["value"][1] is not None) and not direct_gone(d.get("value"), d["info"])]
        info, batch = {}, {"results": {}}
        if eligible and not ctx.backends.provider_exhausted("tavily"):
            try:
                raw = await ctx.backends.tavily_extract(eligible, depth="basic", info=info)
                batch["results"] = {item.get("url"): [item] for item in raw}
            except (httpx.HTTPError, ValueError, TimeoutError) as exc:
                batch["error"] = exc
            batch_attempts = info.get("attempts") or ([_failed("tavily_extract", error_text(batch["error"]))] if "error" in batch else [])
        ctx.details["batch"] = {"urls": eligible, "attempts": batch_attempts, "usage": info}

    async def read(url):
        try:
            async with slots:
                return await _fetch_one(ctx, url, arguments, scrapedo, direct=direct.get(url), batch=batch if url in eligible else None)
        except (httpx.HTTPError, ValueError, TimeoutError) as exc:
            return {"url": url, "status": "failed", "reason": "读取失败：" + error_text(exc), "code": getattr(exc, "code", "UPSTREAM")}

    items = await asyncio.gather(*(read(url) for url in urls))
    attempts = [a for d in ctx.details.get("fetch", {}).values() for a in d.get("attempts", [])]
    coverage = results.coverage(attempts, ("direct", "tavily", "firecrawl", "scrapedo", "archive"))
    warnings = [w for d in ctx.details.get("fetch", {}).values() for w in d.get("warnings", [])]
    for item in items:
        if item.get("via"):
            item["via"] = {"tavily_extract": "tavily", "wayback": "archive"}.get(item["via"], item["via"])
        records = ctx.details.get("fetch", {}).get(item["url"], {}).get("attempts", [])
        def charges(records):
            return [{"method": a["method"], **c} for a in records
                    if (c := {k: a[k] for k in ("usage", "cost", "credits", "credits_used", "creditsUsed", "max_credits") if k in a})]
        costs = charges(records)
        if eligible and item["url"] == eligible[0]:
            costs += [{"batch": c, "note": "整批费用，不按页分摊"} for c in charges(batch_attempts)]
        if costs:
            item["cost"] = costs
    if not any(i["status"] == "ok" for i in items):
        codes = {i.get("code", "UPSTREAM") for i in items}
        code = "BLOCKED" if codes == {"BLOCKED"} else "QUOTA" if codes == {"QUOTA"} else "UPSTREAM"
        return results.problem("fetch", code, "所有网址均未读到合格正文；" + items[0].get("reason", ""), items=items, coverage=coverage)
    partial = bool(warnings) or any(i["status"] != "ok" or i.get("via") == "archive" for i in items)
    return results.make("fetch", items, partial=partial, coverage=coverage, warnings=warnings)
