"""map: list the page URLs of a site so the agent can pick what to read.

auto: Firecrawl /v2/map, Tavily /map without instructions, then the site's sitemaps.
No crawling: choosing and reading pages stays with the agent (`fetch`).
"""
from typing import Any

import httpx

from . import results
from .context import Context
from .guard import BlockedURL, check_url
from .util import error_text

async def run_map(ctx: Context, arguments: dict[str, Any]) -> dict[str, Any]:
    url = arguments["url"]
    limit = arguments.get("limit", 200)
    include_subdomains = False
    try:
        await check_url(url, ctx.settings)
    except BlockedURL as exc:
        return results.problem("map", "BLOCKED", "内网护栏拒绝访问：" + str(exc))

    attempts: list[dict[str, Any]] = []
    links: list[dict[str, str]] = []
    for provider in ("firecrawl", "tavily"):
        if links:
            continue
        if ctx.backends.provider_exhausted(provider):
            attempts.append({"method": provider, "status": "quota_exhausted"})
            continue
        try:
            if provider == "firecrawl":
                links = await ctx.backends.map_firecrawl(url, None, limit, include_subdomains)
            else:
                raw = await ctx.backends.map_tavily(url, limit, include_subdomains)
                links = raw[:limit]
            attempts.append({"method": provider, "status": "ok" if links else "empty", "count": len(links)})
        except (httpx.HTTPError, ValueError, TimeoutError) as exc:
            attempts.append({"method": provider,
                             "status": "quota_exhausted" if ctx.backends.provider_exhausted(provider) else "failed",
                             "error": error_text(exc)[:200]})
    if not links:
        raw, notes = await ctx.backends.sitemap_links(url, limit, include_subdomains)
        links = raw[:limit]
        attempts.append({"method": "sitemap", "status": "ok" if links else "empty", "count": len(links),
                         "notes": notes[:10]})

    ctx.details["map"] = {"attempts": attempts, "links": links}
    coverage = results.coverage(attempts, ("firecrawl", "tavily", "sitemap"))
    if not links:
        code = "QUOTA" if all(ctx.backends.provider_exhausted(p) for p in ("firecrawl", "tavily")) else "UPSTREAM"
        return results.problem("map", code, "没有找到网站页面网址", coverage=coverage)
    # grep only affects the screen items; the links file always contains every URL.
    if ctx.sink:
        ctx.sink({"kind": "links", "url": url}, "\n".join(link["url"] for link in links) + "\n")
    keyword = arguments.get("grep", "").casefold()
    visible = [link for link in links if not keyword or keyword in (link["url"] + " " + link.get("title", "")).casefold()]
    return results.make("map", visible, partial=any(a["status"] == "failed" for a in attempts), coverage=coverage)
