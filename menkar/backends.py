"""Every outbound call the Search tools make. Tools receive a Backends instance, so tests
substitute a subclass instead of patching module globals."""
import asyncio
import gzip
import json
import math
import random
import re
from typing import Any
import urllib.parse
import xml.etree.ElementTree as ET

import httpx
from ddgs.exceptions import DDGSException
from pypdf.errors import PyPdfError

from .config import KeyPool, Settings
from .guard import BlockedURL, guarded_get
from .scrapedo_costs import request_ceiling
from .quota import QuotaExhausted, QuotaState, private_request_log, quota_error, usage_fields
from .quality import (
    extract_html,
    page_quality,
    classify_fetch_exception,
    github_blob_to_raw_url,
    is_json_content_type,
    looks_like_anti_bot,
    looks_like_raw_html,
    should_retry_github_raw,
)
from .util import ToolError, clean_plaintext, safe_int

TAVILY_ROTATE_STATUSES = {401, 402, 403, 429, 432}
TAVILY_MAX_QUERY = 400
SITEMAP_MAX_FILES = 20
PDF_MAX_BYTES = 20 * 1024 * 1024
PDF_MAX_PAGES = 500
SITEMAP_MAX_BYTES = 20 * 1024 * 1024
WOLFRAM_SHORT = "https://api.wolframalpha.com/v1/result"
WOLFRAM_LLM = "https://www.wolframalpha.com/api/v1/llm-api"
WOLFRAM_FULL = "https://api.wolframalpha.com/v2/query"

# (content, error, final_url, content_type, title)
DirectResult = tuple[str, str | None, str | None, str | None, str | None]


def _ddg_error_class(exc: BaseException) -> str:
    name, text = type(exc).__name__.lower(), str(exc).lower()
    if "no results found" in text or text.strip() == "no results":
        return "no_results"
    if "ratelimit" in name or "rate_limit" in name or "rate limit" in text or "429" in text:
        return "rate_limited"
    if "timeout" in name or "timeout" in text or "timed out" in text:
        return "timeout"
    return "provider_error"


def _ddg_sync(query: str, max_results: int, timeout_s: float, timelimit: str | None = None, region: str | None = None) -> list[dict[str, Any]]:
    from ddgs import DDGS

    sources = []
    for item in DDGS(timeout=timeout_s).text(query, max_results=max_results, backend="auto", timelimit=timelimit, **({"region": region} if region else {})) or []:
        if not isinstance(item, dict):
            continue
        url = (item.get("href") or item.get("url") or "").strip()
        if url.startswith(("https://", "http://")):
            sources.append({
                "title": item.get("title") or "",
                "url": url,
                "snippet": item.get("body") or item.get("content") or "",
                "source": "ddgs",
                "reason": f"ddgs.text[{query}]",
            })
    return sources


def _extract_pdf(data: bytes) -> tuple[str | None, str]:
    import io

    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    pages = []
    for number, page in enumerate(reader.pages[:PDF_MAX_PAGES], start=1):
        text = (page.extract_text() or "").strip()
        if text:
            pages.append(f"[page {number}]\n{text}")
    title = (reader.metadata or {}).get("/Title") if reader.metadata else None
    return (str(title).strip() or None) if title else None, "\n\n".join(pages)


def _wolfram_plaintext(value: Any) -> str:
    # Wolfram's four-digit escapes may be followed immediately by numeric output.
    return re.sub(r"\\:([0-9a-fA-F]{4})", lambda match: chr(int(match[1], 16)), clean_plaintext(value))


def wolfram_extract_pods(payload: dict[str, Any], max_pods: int) -> tuple[list[dict[str, Any]], str]:
    queryresult = payload.get("queryresult") if isinstance(payload.get("queryresult"), dict) else {}
    raw_pods = queryresult.get("pods") if isinstance(queryresult.get("pods"), list) else []
    pods: list[dict[str, Any]] = []
    result_text = ""
    for pod in raw_pods[: max(1, max_pods)]:
        if not isinstance(pod, dict):
            continue
        texts: list[str] = []
        images: list[dict[str, Any]] = []
        for subpod in pod.get("subpods") if isinstance(pod.get("subpods"), list) else []:
            if not isinstance(subpod, dict):
                continue
            text = _wolfram_plaintext(subpod.get("plaintext"))
            if text:
                texts.append(text)
            img = subpod.get("img")
            if isinstance(img, dict) and img.get("src"):
                images.append({"src": img.get("src"), "alt": img.get("alt"), "title": img.get("title")})
        item = {"id": pod.get("id"), "title": pod.get("title"), "primary": bool(pod.get("primary", False)),
                "plaintext": texts, "images": images}
        pods.append(item)
        if not result_text and (item["primary"] or item["id"] == "Result") and texts:
            result_text = "\n".join(texts)
    if not result_text:
        result_text = next(("\n".join(p["plaintext"]) for p in pods if p.get("plaintext")), "")
    return pods, result_text[:3000]


def _wolfram_xml_plaintexts(raw: str) -> list[str]:
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return []
    return [text for node in root.iter()
            if node.tag.lower().endswith("plaintext") and node.text and (text := _wolfram_plaintext(node.text))]


class Backends:
    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None, quota_path=None) -> None:
        self.settings = settings
        self.transport = transport  # tests pass httpx.MockTransport; None means real network
        self.responses = []
        self.quota = QuotaState(settings, quota_path)
        for provider in ("tavily", "firecrawl", "scrapedo"):
            keys = getattr(settings, provider + "_keys")
            setattr(self, provider + "_pool", KeyPool(keys, random.randrange(len(keys)) if keys else 0,
                                                     lambda key, p=provider: self.quota.exhausted(p, key)))

    def client(self, **kwargs: Any) -> httpx.AsyncClient:
        async def record(response):
            await response.aread()
            content_type = response.headers.get("content-type", "")
            if "pdf" in content_type or "gzip" in content_type:
                body = {"bytes": len(response.content), "content_type": content_type}
            else:
                try:
                    body = response.json()
                except ValueError:
                    body = response.text
            raw = json.dumps(body, ensure_ascii=False)
            secrets = [*self.settings.tavily_keys, *self.settings.firecrawl_keys, *self.settings.scrapedo_keys,
                       self.settings.wolfram_appid, self.settings.github_token, self.settings.twitterapi_key]
            for secret in secrets:
                if secret:
                    raw = raw.replace(json.dumps(secret, ensure_ascii=False)[1:-1], "[密钥已隐藏]")
            self.responses.append({"endpoint": str(response.url.copy_with(query=None)),
                                   "status": response.status_code, "body": json.loads(raw)})
        kwargs.setdefault("event_hooks", {"response": [record]})
        return httpx.AsyncClient(transport=self.transport, **kwargs)

    def provider_exhausted(self, provider: str) -> bool:
        return self.quota.provider_exhausted(provider)

    def _check_quota(self, provider: str, key: str, response: httpx.Response) -> None:
        if quota_error(provider, response):
            self.quota.mark_exhausted(provider, key)

    def _next_key(self, provider: str, pool: KeyPool) -> str:
        key = pool.next()
        if key is None:
            raise QuotaExhausted(provider)
        return key

    async def twitter_search(self, query: str, sort: str, cursor: str) -> dict:
        if not self.settings.twitterapi_key:
            raise ToolError("未配置 TWITTERAPI_API_KEY 或 TWITTERAPI_KEY_FILE。TwitterAPI.io 已停服，无法申请新密钥", "CONFIG")
        params = {"query": query, "queryType": {"latest": "Latest", "top": "Top"}[sort]}
        if cursor:
            params["cursor"] = cursor
        async with self.client(timeout=45, follow_redirects=False) as client:
            response = await client.get("https://api.twitterapi.io/twitter/tweet/advanced_search",
                                        params=params, headers={"x-api-key": self.settings.twitterapi_key})
        if response.status_code == 410:
            raise ToolError("TwitterAPI.io 已于 2026-12-19 永久停服（HTTP 410），无法搜索 X，重试或更换密钥无效", "UPSTREAM")
        if response.status_code in (401, 403):
            raise ToolError("TwitterAPI.io 认证失败，请检查密钥或账号权限", "AUTH")
        if response.status_code == 402:
            raise ToolError("TwitterAPI.io 额度不足，已停止请求", "QUOTA")
        if response.status_code == 429:
            raise ToolError("TwitterAPI.io 请求限速，请稍后手动重试", "RATE_LIMIT")
        if not response.is_success:
            raise ToolError(f"TwitterAPI.io 返回 HTTP {response.status_code}，未自动重试", "UPSTREAM")
        try:
            data = response.json()
        except ValueError:
            raise ToolError("TwitterAPI.io 未返回有效 JSON", "UPSTREAM") from None
        if (not isinstance(data, dict) or data.get("status") == "error" or data.get("error")
                or not isinstance(data.get("tweets"), list)
                or not all(isinstance(t, dict) for t in data["tweets"])
                or type(data.get("has_next_page")) is not bool
                or not isinstance(data.get("next_cursor"), str)):
            raise ToolError("TwitterAPI.io 返回错误或无效的搜索结果", "UPSTREAM")
        return data

    # --- search providers -------------------------------------------------------------

    async def _tavily_post(self, endpoint: str, body: dict[str, Any], timeout: float, info: dict | None = None) -> Any:
        pool = self.tavily_pool
        if not pool.configured:
            raise ToolError("Tavily 未配置（TAVILY_API_KEYS 或 TAVILY_API_KEY）", "CONFIG")
        last_exc: Exception | None = None
        async with self.client(follow_redirects=True, timeout=timeout) as client:
            for _ in range(pool.size):
                key = self._next_key("tavily", pool)
                try:
                    response = await client.post(f"https://api.tavily.com/{endpoint}", json=body,
                                                 headers={"Authorization": f"Bearer {key}",
                                                          "Content-Type": "application/json"})
                    self._check_quota("tavily", key, response)
                    if info is not None:
                        try:
                            usage = usage_fields(response.json())
                        except ValueError:
                            usage = {}
                        info.setdefault("attempts", []).append({"method": "tavily_extract" if endpoint == "extract" else "tavily",
                            "http_status": response.status_code, "status": "ok" if response.is_success else "failed", **usage})
                    response.raise_for_status()
                    return response.json()
                except httpx.HTTPStatusError as exc:
                    last_exc = exc
                    if exc.response.status_code in TAVILY_ROTATE_STATUSES and pool.size > 1:
                        continue
                    raise
        raise last_exc or ToolError("No Tavily API key available")

    async def tavily_search(self, query: str, max_results: int, timeout: float = 30.0,
                            options: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """`options` are validated Tavily search parameters (see enhanced.search_options)."""
        body = {"query": query[:TAVILY_MAX_QUERY], "max_results": max_results, "include_published_date": True,
                **(options or {})}
        data = await self._tavily_post("search", body, timeout)
        results = data.get("results", []) if isinstance(data, dict) else []
        out = []
        for i in results if isinstance(results, list) else []:
            if not isinstance(i, dict):
                continue
            item = {"title": i.get("title") or "", "url": i.get("url") or "", "snippet": i.get("content") or "",
                    "source": "tavily", "reason": f"tavily.search[{query}]"}
            if i.get("published_date"):
                item["published_date"] = i["published_date"]
            if isinstance(i.get("score"), (int, float)):
                item["score"] = round(float(i["score"]), 4)
            out.append(item)
        return out

    async def tavily_extract(self, urls: list[str], timeout: float = 30.0, *, query: str | None = None,
                             depth: str = "basic", format: str = "markdown", info: dict | None = None) -> list[dict[str, Any]]:
        body = {"urls": urls, "extract_depth": depth, "format": format, "include_usage": True}
        if query is not None:
            body["query"] = query
        data = await self._tavily_post("extract", body, timeout, info=info)
        if info is not None:
            info.update(usage_fields(data))
            info["failed_results"] = data.get("failed_results") or []
        return [{"url": i.get("url"), "raw_content": i.get("raw_content", ""),
                 **({"title": i["title"]} if i.get("title") else {})}
                for i in data.get("results", []) if isinstance(i, dict)]

    async def map_tavily(self, url: str, limit: int, include_subdomains: bool) -> list[dict[str, str]]:
        # Natural-language instructions intentionally omitted (double the credit cost).
        data = await self._tavily_post("map", {"url": url, "limit": limit,
                                              "allow_external": False}, 60.0)
        host = urllib.parse.urlsplit(url).hostname
        out = []
        for item in data.get("results") or []:
            link = item if isinstance(item, str) else item.get("url", "")
            other = urllib.parse.urlsplit(link).hostname or ""
            if other == host or (include_subdomains and other.endswith("." + (host or ""))):
                out.append({"url": link})
        return out[:limit]

    async def firecrawl_search(self, query: str, limit: int, options: dict[str, Any] | None = None,
                               timeout: float = 30.0) -> list[dict[str, Any]]:
        """Firecrawl v2 /search: an index independent of Tavily. `options` may carry includeDomains,
        excludeDomains, tbs and sources (web|news)."""
        pool = self.firecrawl_pool
        if not pool.configured:
            raise ToolError("Firecrawl 未配置（FIRECRAWL_API_KEYS 或 FIRECRAWL_API_KEY）", "CONFIG")
        body = {"query": query[:TAVILY_MAX_QUERY], "limit": limit, "sources": ["web"], **(options or {})}
        last: Exception | None = None
        async with self.client(timeout=timeout) as client:
            for _ in range(pool.size):
                key = self._next_key("firecrawl", pool)
                try:
                    resp = await client.post(f"{self.settings.firecrawl_url}/v2/search", json=body,
                                             headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
                    self._check_quota("firecrawl", key, resp)
                    resp.raise_for_status()
                    data = resp.json().get("data") or {}
                    break
                except httpx.HTTPStatusError as exc:
                    last = exc
                    if exc.response.status_code in {401, 402, 403, 429} and pool.size > 1:
                        continue
                    raise
            else:
                raise last or ToolError("No Firecrawl API key available")
        out = []
        for kind in ("web", "news"):
            for item in data.get(kind) or []:
                if isinstance(item, dict) and item.get("url"):
                    source = {"title": item.get("title") or "", "url": item["url"],
                              "snippet": item.get("description") or item.get("snippet") or "",
                              "source": "firecrawl", "reason": f"firecrawl.search[{query}]"}
                    if item.get("date"):
                        source["published_date"] = item["date"]
                    out.append(source)
        return out

    async def ddg_search(self, query: str, max_results: int = 5, timeout_s: float = 8.0,
                         timelimit: str | None = None, region: str | None = None) -> tuple[list[dict[str, Any]], str | None]:
        query = (query or "").strip()
        if not query:
            return [], "provider_error"
        limit = max(1, min(int(max_results or 5), 10))
        timeout = float(timeout_s or 8.0)
        try:
            sources = await asyncio.wait_for(asyncio.to_thread(_ddg_sync, query, limit, timeout, timelimit, region), timeout=timeout)
            return sources, None
        except (TimeoutError, DDGSException) as exc:
            error_class = _ddg_error_class(exc)
            # "no_results" is returned (not swallowed): from datacenter IPs every engine behind
            # ddgs can come back empty, which looks the same as a genuinely empty query.
            return [], error_class

    async def fetch_direct(self, url: str, info: dict | None = None, prefer: str = "markdown") -> DirectResult:
        async def one(client: httpx.AsyncClient, target: str) -> DirectResult:
            try:
                resp = await guarded_get(client, target, self.settings, headers={"User-Agent": "Mozilla/5.0"})
            except BlockedURL as exc:
                return "", f"direct:blocked_private_address:{exc.reason}", None, None, None
            except httpx.HTTPError as exc:
                return "", f"direct:{classify_fetch_exception(exc)}:{type(exc).__name__}", None, None, None
            if info is not None:
                info["http_status"] = resp.status_code
            if resp.status_code >= 400:
                if info is not None:
                    info["rejected_content"] = resp.text
                _, reason = page_quality(resp.text, resp.headers.get("content-type"))
                return "", f"direct:{resp.status_code}" + (f":{reason}" if reason else ""), str(resp.url), resp.headers.get("content-type"), None
            if "application/pdf" in resp.headers.get("content-type", "").lower() or resp.content[:5] == b"%PDF-":
                return await self._pdf_text(resp)
            raw = resp.text
            content_type = resp.headers.get("content-type", "")
            title = None
            if is_json_content_type(content_type):
                try:
                    json.loads(raw)
                except ValueError:
                    pass  # Preserve existing handling of invalid/non-JSON responses.
                else:
                    return raw, None, str(resp.url), content_type, title
            if looks_like_raw_html(raw, content_type):
                bad, reason = page_quality(raw, content_type)
                if not bad and prefer != "html":
                    title, content, reason = await asyncio.to_thread(extract_html, raw, str(resp.url), prefer, info=info)
                    if not reason:
                        if info is not None:
                            info["extractor"] = "trafilatura"
                        return content, None, str(resp.url), "text/plain" if prefer == "text" else "text/markdown", title
                elif not bad:
                    from .quality import html_to_text
                    title, _ = html_to_text(raw)
                    return raw, None, str(resp.url), content_type, title
            else:
                bad, reason = looks_like_anti_bot(raw, target, content_type)
                if not bad:
                    return raw, None, str(resp.url), content_type, title
            if info is not None:
                info["rejected_content"] = raw
            return "", f"direct:{reason}", str(resp.url), content_type, title

        raw_url = github_blob_to_raw_url(url)
        async with self.client(timeout=15.0) as client:
            result = await one(client, url)
            if result[1] is None or not raw_url or not should_retry_github_raw(result[1]):
                return result
            return await one(client, raw_url)

    async def _pdf_text(self, resp: httpx.Response) -> DirectResult:
        """Local PDF text extraction; image-only PDFs fall through to extractors that can OCR."""
        data = resp.content
        if len(data) > PDF_MAX_BYTES:
            return "", "direct:pdf_too_large", None, None, None
        try:
            title, text = await asyncio.to_thread(_extract_pdf, data)
        except (PyPdfError, ValueError) as exc:
            return "", f"direct:pdf_unreadable:{type(exc).__name__}", None, None, None
        if len(text.strip()) < 50:
            return "", "direct:empty_content:pdf_without_text_layer", None, None, None
        return text, None, str(resp.url), "application/pdf", title

    async def fetch_firecrawl(self, url: str, info: dict[str, Any] | None = None, *,
                              country: str | None = None, actions: list | None = None) -> tuple[str, list[str], str | None]:
        """Firecrawl v2 /scrape. Returns (markdown, errors, title); markdown is empty on failure.
        `info`, when given, receives Firecrawl's cache state (cacheState, cachedAt, proxyUsed)."""
        pool, errors = self.firecrawl_pool, []
        if not pool.configured:
            return "", errors, None
        base = self.settings.firecrawl_url
        if not base.startswith(("http://", "https://")):
            return "", [f"firecrawl:invalid_api_url:{base[:30]}"], None
        tried: set[str] = set()
        for _ in range(8):
            key = pool.next()
            if not key or key in tried:
                break
            tried.add(key)
            label = "firecrawl:key"
            headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
            try:
                async with self.client(follow_redirects=True, timeout=30.0) as client:
                    async def scrape(target: str) -> tuple[str, str | None]:
                        body = {"url": target, "formats": ["markdown"], "onlyMainContent": True, "proxy": "auto"}
                        if country:
                            body["location"] = {"country": country}
                        if actions is not None:
                            body["actions"] = actions
                        resp = await client.post(f"{base}/v2/scrape", headers=headers, json=body)
                        self._check_quota("firecrawl", key, resp)
                        payload = resp.json() if "json" in resp.headers.get("content-type", "") else {}
                        if info is not None:
                            info.setdefault("attempts", []).append({"method": "firecrawl", "http_status": resp.status_code,
                                                                  "status": "ok" if resp.is_success else "failed",
                                                                  **usage_fields(payload)})
                        if resp.status_code == 429:
                            raise _RateLimited()
                        resp.raise_for_status()
                        inner = payload.get("data") or {}
                        meta = inner.get("metadata") or {}
                        if info is not None and inner.get("markdown"):
                            info.setdefault("rejected_contents", []).append(inner["markdown"])
                        status = meta.get("statusCode")
                        if isinstance(status, int) and status >= 400:
                            # The target page itself failed (e.g. 404); Firecrawl still renders its error page.
                            raise _TargetStatus(status)
                        if info is not None:
                            info.update({k: meta[k] for k in ("cacheState", "cachedAt", "proxyUsed") if meta.get(k)})
                        return inner.get("markdown", ""), (str(meta.get("title") or "").strip() or None)

                    markdown, title = await scrape(url)
                    raw_url = github_blob_to_raw_url(url)
                    if markdown:
                        bad, reason = page_quality(markdown, "text/markdown")
                        if bad and raw_url and should_retry_github_raw(reason):
                            markdown, title = await scrape(raw_url)
                            if markdown:
                                bad, reason = page_quality(markdown, "text/markdown")
                        if not bad:
                            if info is not None:
                                info["rejected_contents"].pop()
                            return markdown, errors, title
                        errors.append(f"{label}:{reason}")
                        if info is not None:
                            info["attempts"][-1].update(status="failed", error=reason)
                        return "", errors, None  # changing a key does not change a page-quality rejection
                    if raw_url:
                        markdown, title = await scrape(raw_url)
                        if markdown:
                            bad, reason = page_quality(markdown, "text/markdown")
                            if not bad:
                                if info is not None:
                                    info["rejected_contents"].pop()
                                return markdown, errors, title
                            errors.append(f"{label}:{reason}")
                            if info is not None:
                                info["attempts"][-1].update(status="failed", error=reason)
                            return "", errors, None
                    errors.append(f"{label}:empty_content")
                    if info is not None and info.get("attempts"):
                        info["attempts"][-1].update(status="failed", error="empty_content")
                    return "", errors, None
            except _RateLimited:
                errors.append(f"{label}:429")
            except _TargetStatus as exc:
                errors.append(f"firecrawl:target:{exc.status}")
                if info is not None and info.get("attempts"):
                    info["attempts"][-1].update(status="failed", error=f"target_http_{exc.status}")
                return "", errors, None  # a page error is not a key problem; other keys would get the same
            except httpx.HTTPStatusError as exc:
                errors.append(f"{label}:{exc.response.status_code}:{classify_fetch_exception(exc)}")
            except (httpx.HTTPError, ValueError) as exc:
                errors.append(f"{label}:{classify_fetch_exception(exc)}:{type(exc).__name__}")
        return "", errors, None

    async def fetch_scrapedo(self, url: str, *, country: str | None = None, render: bool = False,
                            capture_network: bool = False, max_credits: float = 10,
                            info: dict | None = None) -> tuple[str, list[str]]:
        pool, errors = self.scrapedo_pool, []
        if not pool.configured:
            return "", errors
        details = info if info is not None else {}
        attempts = details.setdefault("attempts", [])
        spent = 0.0
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
        tiers = [False] if capture_network else [False, True]
        while tiers:
            premium = tiers.pop(0)
            estimated = request_ceiling(host, premium, render)
            if spent + estimated > max_credits:
                attempts.append({"method": "scrapedo", "status": "budget_exceeded", "super": premium,
                                 "reserved_credits": spent, "next_request_credits": estimated,
                                 "max_credits": max_credits, "reason": "本次 Scrape.do 预算已用完"})
                errors.append("scrapedo:budget_exceeded")
                break
            key = pool.next()
            if key is None:
                attempts.append({"method": "scrapedo", "status": "quota_exhausted"})
                break
            params = {"token": key, "url": url, "output": "markdown"}
            if country:
                params["geoCode"] = country
            if premium:
                params["super"] = "true"
            if render:
                params["render"] = "true"
            if capture_network:
                params["returnJSON"] = "true"
                params.pop("output", None)
            attempt = {"method": "scrapedo", "super": premium, "render": render, "status": "failed"}
            attempts.append(attempt)
            try:
                with private_request_log():
                    async with self.client(timeout=60.0 if render else 30.0) as client:
                        resp = await client.get("https://api.scrape.do", params=params,
                                                headers={"User-Agent": "Mozilla/5.0"})
                self._check_quota("scrapedo", key, resp)
                attempt["http_status"] = resp.status_code
                raw_cost = resp.headers.get("Scrape.do-Request-Cost")
                try:
                    cost = float(raw_cost) if raw_cost is not None else None
                    if cost is not None and (cost < 0 or not math.isfinite(cost)):
                        cost = None
                except ValueError:
                    cost = None
                if cost is not None:
                    attempt["cost"] = cost
                # Failed requests are free. A successful response with unknown cost reserves
                # its published price; never assume that a rejected 200 page was free.
                reserved = cost if cost is not None else (estimated if resp.status_code < 300 or resp.status_code in (400, 404, 410) else 0)
                spent += reserved
                attempt["reserved_credits"] = reserved
                if cost is not None and cost > max_credits:
                    attempt["budget_overrun"] = True
                if resp.status_code >= 400:
                    attempt["error"] = f"http_{resp.status_code}"
                    errors.append(f"scrapedo:{resp.status_code}")
                    if quota_error("scrapedo", resp):
                        if not self.provider_exhausted("scrapedo"):
                            tiers.insert(0, premium)  # same tier, next eligible key
                            continue
                        attempt["status"] = "quota_exhausted"
                        break
                    if resp.status_code not in (403, 429):
                        break
                    continue
                if capture_network:
                    payload = resp.json()
                    if not isinstance(payload, dict):
                        raise ValueError("Expected Scrape.do returnJSON object")
                    details["network_payload"] = payload
                    attempt["status"] = "ok"
                    return "", errors
                bad, reason = page_quality(resp.text, resp.headers.get("content-type", ""))
                if bad:
                    details.setdefault("rejected_contents", []).append(resp.text)
                    attempt["error"] = reason
                    errors.append(f"scrapedo:{reason}")
                    if reason not in ("anti_bot_detected", "login_wall", "js_shell"):
                        break
                    continue
                attempt["status"] = "ok"
                return resp.text, errors
            except (httpx.HTTPError, ValueError) as exc:
                # A transport failure has an unknown billing outcome: reserve the ceiling.
                if "reserved_credits" not in attempt:
                    spent += estimated
                    attempt["reserved_credits"] = estimated
                attempt["error"] = classify_fetch_exception(exc)
                errors.append(f"scrapedo:{classify_fetch_exception(exc)}:{type(exc).__name__}")
                break
            finally:
                details["reserved_credits"] = spent
        return "", errors

    # --- alias lookups ------------------------------------------------------------------

    async def modrinth_projects(self, keys: list[str]) -> dict[str, dict[str, str]]:
        """Bulk-resolve Modrinth project ids/slugs to {key: {slug, project_type}}; {} on any failure."""
        import json as _json

        try:
            async with self.client(timeout=5.0) as client:
                resp = await client.get("https://api.modrinth.com/v2/projects",
                                        params={"ids": _json.dumps(keys[:100])}, headers={"User-Agent": "menkar"})
            resp.raise_for_status()
            out: dict[str, dict[str, str]] = {}
            for project in resp.json():
                info = {"slug": project["slug"], "project_type": project.get("project_type") or "project"}
                out[project["id"]] = info
                out[project["slug"]] = info
                out[project["slug"].lower()] = info
            return out
        except (httpx.HTTPError, ValueError, KeyError):
            return {}

    # --- Wayback Machine ----------------------------------------------------------------

    async def wayback_snapshot(self, url: str) -> dict[str, str] | None:
        """Closest archived snapshot; raw_url uses the id_ form (original bytes, no Wayback toolbar)."""
        async with self.client(timeout=15.0) as client:
            resp = await client.get("https://archive.org/wayback/available", params={"url": url})
        resp.raise_for_status()
        closest = ((resp.json().get("archived_snapshots") or {}).get("closest") or {})
        if not closest.get("available") or not closest.get("url") or str(closest.get("status", "200")) != "200":
            return None
        ts = str(closest.get("timestamp") or "")
        snapshot = str(closest["url"]).replace("http://", "https://", 1)
        raw = snapshot.replace(f"/web/{ts}/", f"/web/{ts}id_/", 1) if ts else snapshot
        return {"timestamp": ts, "url": snapshot, "raw_url": raw}

    async def fetch_archived(self, raw_url: str) -> tuple[str, str]:
        async with self.client(timeout=30.0) as client:
            resp = await guarded_get(client, raw_url, self.settings, headers={"User-Agent": "Mozilla/5.0"})
        resp.raise_for_status()
        return resp.text, resp.headers.get("content-type", "")

    # --- GitHub -------------------------------------------------------------------------

    async def github_search(self, kind: str, query: str, max_results: int, sort: str | None = None
                            ) -> tuple[int, list[dict[str, Any]]]:
        if kind == "code" and not self.settings.github_token:
            raise ToolError("GitHub 代码搜索需要 GITHUB_TOKEN", "CONFIG")
        headers = {"Accept": "application/vnd.github.text-match+json", "X-GitHub-Api-Version": "2022-11-28",
                   "User-Agent": "menkar"}
        if self.settings.github_token:
            headers["Authorization"] = f"Bearer {self.settings.github_token}"
        params: dict[str, Any] = {"q": query, "per_page": max_results}
        if sort:
            params.update(sort=sort, order="desc")
        async with self.client(timeout=20.0) as client:
            resp = await client.get(f"https://api.github.com/search/{kind}", params=params, headers=headers)
        if resp.status_code in (403, 429) and resp.headers.get("x-ratelimit-remaining") == "0":
            reset = resp.headers.get("x-ratelimit-reset", "?")
            raise ToolError(f"GitHub 搜索限流，重置时间戳 {reset}；配置 GITHUB_TOKEN 可提高限制", "QUOTA")
        if resp.status_code == 422:
            raise ToolError("GitHub 拒绝查询：" + str(resp.json().get("message", ""))[:200])
        resp.raise_for_status()
        data = resp.json()
        items = []
        for it in data.get("items") or []:
            fragments = " … ".join(m.get("fragment", "") for m in it.get("text_matches") or [])[:500]
            if kind == "issues":
                repo = "/".join(str(it.get("repository_url", "")).split("/")[-2:])
                items.append({"title": it.get("title") or "", "url": it.get("html_url") or "", "repo": repo,
                              "snippet": fragments or (it.get("body") or "")[:500], "state": it.get("state"),
                              "is_pull_request": "pull_request" in it, "comments": it.get("comments"),
                              "labels": [l.get("name") for l in it.get("labels") or [] if isinstance(l, dict)],
                              "created_at": it.get("created_at"), "updated_at": it.get("updated_at")})
            elif kind == "repositories":
                items.append({"title": it.get("full_name") or "", "url": it.get("html_url") or "",
                              "snippet": it.get("description") or "", "stars": it.get("stargazers_count"),
                              "language": it.get("language"), "topics": it.get("topics") or [],
                              "archived": it.get("archived"), "pushed_at": it.get("pushed_at")})
            else:
                repo = (it.get("repository") or {}).get("full_name", "")
                items.append({"title": f"{repo}/{it.get('path', '')}", "url": it.get("html_url") or "", "repo": repo,
                              "snippet": fragments})
        return int(data.get("total_count") or 0), items

    # --- site maps ----------------------------------------------------------------------

    async def map_firecrawl(self, url: str, search: str | None, limit: int, include_subdomains: bool
                            ) -> list[dict[str, str]]:
        """Firecrawl v2 /map; accepts both string links and {url,title} objects."""
        pool = self.firecrawl_pool
        if not pool.configured:
            raise ToolError("Firecrawl 未配置（FIRECRAWL_API_KEYS 或 FIRECRAWL_API_KEY）", "CONFIG")
        body: dict[str, Any] = {"url": url, "limit": limit, "includeSubdomains": include_subdomains, "sitemap": "include"}
        if search:
            body["search"] = search
        last: Exception | None = None
        async with self.client(timeout=60.0) as client:
            for _ in range(pool.size):
                key = self._next_key("firecrawl", pool)
                try:
                    resp = await client.post(f"{self.settings.firecrawl_url}/v2/map", json=body,
                                             headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
                    self._check_quota("firecrawl", key, resp)
                    resp.raise_for_status()
                    data = resp.json()
                    break
                except httpx.HTTPStatusError as exc:
                    last = exc
                    if exc.response.status_code in {401, 402, 403, 429} and pool.size > 1:
                        continue
                    raise
            else:
                raise last or ToolError("No Firecrawl API key available")
        links = []
        for item in data.get("links") or []:
            if isinstance(item, str):
                links.append({"url": item})
            elif isinstance(item, dict) and item.get("url"):
                links.append({"url": item["url"], "title": item.get("title") or ""})
        return links[:limit]

    async def sitemap_links(self, url: str, limit: int, include_subdomains: bool) -> tuple[list[dict[str, str]], list[str]]:
        """robots.txt Sitemap: lines (or /sitemap.xml), sitemap indexes expanded, same site only."""
        parts = urllib.parse.urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        host = (parts.hostname or "").lower()
        site = host[4:] if host.startswith("www.") else host
        notes: list[str] = []

        def same_site(link: str) -> bool:
            other = (urllib.parse.urlsplit(link).hostname or "").lower()
            other = other[4:] if other.startswith("www.") else other
            return other == site or (include_subdomains and other.endswith("." + site))

        async with self.client(timeout=20.0) as client:
            async def get_text(target: str) -> str | None:
                try:
                    resp = await guarded_get(client, target, self.settings, headers={"User-Agent": "menkar"})
                except (httpx.HTTPError, ValueError) as exc:
                    notes.append(f"{target}: {type(exc).__name__}")
                    return None
                if resp.status_code >= 400:
                    notes.append(f"{target}: HTTP {resp.status_code}")
                    return None
                raw = resp.content[:SITEMAP_MAX_BYTES]
                if raw[:2] == b"\x1f\x8b":
                    try:
                        raw = gzip.decompress(raw)[:SITEMAP_MAX_BYTES]
                    except OSError:
                        notes.append(f"{target}: bad gzip")
                        return None
                return raw.decode("utf-8", "replace")

            queue: list[str] = []
            robots = await get_text(origin + "/robots.txt")
            for line in (robots or "").splitlines():
                if line.lower().startswith("sitemap:"):
                    queue.append(line.split(":", 1)[1].strip())
            if not queue:
                queue.append(origin + "/sitemap.xml")
            seen_maps: set[str] = set()
            links: list[dict[str, str]] = []
            seen_links: set[str] = set()
            while queue and len(seen_maps) < SITEMAP_MAX_FILES and len(links) < limit:
                target = queue.pop(0)
                if target in seen_maps:
                    continue
                seen_maps.add(target)
                text = await get_text(target)
                if not text:
                    continue
                try:
                    root = ET.fromstring(text)
                except ET.ParseError:
                    notes.append(f"{target}: not XML")
                    continue
                is_index = root.tag.lower().endswith("sitemapindex")
                for node in root.iter():
                    if not node.tag.lower().endswith("loc") or not (node.text or "").strip():
                        continue
                    loc = node.text.strip()
                    if is_index:
                        queue.append(loc)
                    elif same_site(loc) and loc not in seen_links:
                        seen_links.add(loc)
                        links.append({"url": loc})
                        if len(links) >= limit:
                            break
        if queue and len(seen_maps) >= SITEMAP_MAX_FILES:
            notes.append(f"stopped after {SITEMAP_MAX_FILES} sitemap files")
        return links, notes

    # --- wolfram ----------------------------------------------------------------------

    def wolfram_appid(self) -> str:
        if not self.settings.wolfram_appid:
            raise ToolError("Wolfram 未配置（WOLFRAM_ALPHA_APPID）", "CONFIG")
        return self.settings.wolfram_appid

    async def wolfram_short(self, client: httpx.AsyncClient, query: str) -> dict[str, Any]:
        response = await client.get(WOLFRAM_SHORT, params={"appid": self.wolfram_appid(), "i": query})
        response.raise_for_status()
        result = _wolfram_plaintext(response.text)[:3000]
        return {"mode": "short", "endpoint": WOLFRAM_SHORT, "query": query, "result": result, "raw_text": result}

    async def wolfram_llm(self, client: httpx.AsyncClient, query: str, maxchars: int = 6800) -> dict[str, Any]:
        maxchars = safe_int(maxchars, 6800, 200, 20000)
        response = await client.get(WOLFRAM_LLM, params={"appid": self.wolfram_appid(), "input": query,
                                                        "maxchars": str(maxchars)})
        response.raise_for_status()
        result = _wolfram_plaintext(response.text)
        return {"mode": "llm", "endpoint": WOLFRAM_LLM, "query": query, "maxchars": maxchars,
                "result": result[:3000], "raw_text": result}

    async def wolfram_full(self, client: httpx.AsyncClient, query: str, pod_ids: list[str] | None = None,
                           max_pods: int = 8) -> dict[str, Any]:
        max_pods = safe_int(max_pods, 8, 1, 50)
        params = [("appid", self.wolfram_appid()), ("input", query), ("output", "json"), ("format", "plaintext,image")]
        params += [("includepodid", p.strip()) for p in pod_ids or [] if p.strip()]
        response = await client.get(WOLFRAM_FULL, params=params)
        response.raise_for_status()
        try:
            payload = response.json()
        except ValueError:
            texts = _wolfram_xml_plaintexts(response.text)
            result = "\n".join(texts[:3])[:3000]
            return {"mode": "full", "endpoint": WOLFRAM_FULL, "query": query, "success": bool(result),
                    "result": result, "pods": [{"plaintext": texts[:max_pods]}] if texts else [],
                    "raw_text": response.text[:6000]}
        queryresult = payload.get("queryresult") if isinstance(payload.get("queryresult"), dict) else {}
        pods, result = wolfram_extract_pods(payload, max_pods)
        return {"mode": "full", "endpoint": WOLFRAM_FULL, "query": query,
                "success": bool(queryresult.get("success")) and bool(result or pods), "result": result or "",
                "pods": pods, "datatypes": queryresult.get("datatypes"), "timedout": queryresult.get("timedout"),
                "didyoumeans": queryresult.get("didyoumeans"), "assumptions": queryresult.get("assumptions")}


class _RateLimited(Exception):
    pass


class _TargetStatus(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(status)
        self.status = status
