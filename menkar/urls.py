"""URL normalisation and cross-provider source de-duplication."""
import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit

_TRACKING_PARAMS = {"fbclid", "gclid", "dclid", "msclkid", "mc_cid", "mc_eid", "igshid", "yclid"}


def _strip_tracking(query: str) -> str:
    kept = [p for p in query.split("&") if p and not (
        p.split("=", 1)[0].lower().startswith(("utm_", "_x_tr_")) or p.split("=", 1)[0].lower() in _TRACKING_PARAMS)]
    return "&".join(kept)


def _unwrap_translate_proxy(netloc: str) -> str:
    """github-com.translate.goog -> github.com (Google encodes '.' as '-' and '-' as '--')."""
    if not netloc.endswith(".translate.goog"):
        return netloc
    encoded = netloc[: -len(".translate.goog")]
    return encoded.replace("--", "\0").replace("-", ".").replace("\0", "-")


def normalize_url(url: str) -> str:
    """De-duplication key: same resource, same key (www./m. prefixes, translate proxies, tracking params)."""
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw
    scheme = (parts.scheme or "https").lower()
    netloc = (parts.netloc or "").lower()
    if netloc.endswith(":80") and scheme == "http":
        netloc = netloc[:-3]
    if netloc.endswith(":443") and scheme == "https":
        netloc = netloc[:-4]
    netloc = _unwrap_translate_proxy(netloc)
    if netloc.startswith(("www.", "m.")):
        netloc = netloc.split(".", 1)[1]
    if scheme == "http":
        scheme = "https"
    path = parts.path or "/"
    if path != "/":
        path = path.rstrip("/") or "/"
    github = re.fullmatch(r"/repos/([^/]+/[^/]+)/(issues|pulls)/(\d+)", path) if netloc == "api.github.com" else None
    if github:
        netloc, path = "github.com", f"/{github[1]}/{'pull' if github[2] == 'pulls' else 'issues'}/{github[3]}"
    return urlunsplit((scheme, netloc, path, _strip_tracking(parts.query), ""))


def hostname(url: str) -> str:
    """Lower-case host without a leading www., or '' when unparsable."""
    try:
        host = (urlsplit(url).hostname or "").lower().strip(".")
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def merge_reason(base: str, extra: str) -> str:
    return "; ".join(dict.fromkeys(value.strip() for value in (base or "", extra or "") if value.strip()))


def parse_query_from_reason(reason: str) -> str:
    match = re.match(r"^\s*(?:tavily\.search|firecrawl\.search|ddgs\.text)\[(.*)\]\s*$", reason or "")
    return match.group(1).strip() if match else ""


def dedupe_sources(sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge sources by normalised URL, keeping the richest title/snippet and every provider seen."""
    merged: list[dict[str, Any]] = []
    by_url: dict[str, int] = {}

    for item in sources:
        if not isinstance(item, dict):
            continue
        url = (item.get("url") or "").strip()
        if not url:
            continue
        key = normalize_url(url) or url
        source_name = (item.get("source") or "").strip() or "unknown"
        reason = (item.get("reason") or "").strip()
        providers = set(s.strip() for s in source_name.split(";") if s.strip()) or {"unknown"}
        if isinstance(item.get("providers_seen"), list):
            providers.update(str(s).strip() for s in item["providers_seen"] if str(s).strip())
        queries_hit = [parse_query_from_reason(part) for part in reason.split(";") if part.strip()] or [""]
        extra_queries = item.get("queries_hit") if isinstance(item.get("queries_hit"), list) else []
        for query in extra_queries:
            query = str(query).strip()
            if query not in queries_hit:
                queries_hit.append(query)

        normalized = {
            "title": (item.get("title") or "").strip(),
            "url": url,
            "snippet": (item.get("snippet") or item.get("content") or "").replace(r"\n", " ").replace(r"\t", " ").strip(),
            "source": source_name,
            "reason": reason,
            "providers_seen": sorted(providers),
            "providers_count": len(providers),
            "queries_hit": queries_hit,
        }
        for extra in ("published_date", "score", "rrf"):
            if item.get(extra) is not None:
                normalized[extra] = item[extra]

        if key not in by_url:
            by_url[key] = len(merged)
            merged.append(normalized)
            continue

        old = merged[by_url[key]]
        for field in ("title", "snippet"):
            if len(normalized[field]) > len(old.get(field, "")):
                old[field] = normalized[field]
        for field in ("reason", "source"):
            old[field] = merge_reason(old.get(field, ""), normalized[field])
        providers_all = set(old.get("providers_seen", [])) | set(normalized["providers_seen"])
        old["providers_seen"] = sorted(providers_all)
        old["providers_count"] = len(providers_all)
        for query in normalized["queries_hit"]:
            if query not in old["queries_hit"]:
                old["queries_hit"].append(query)
        if normalized.get("published_date") and not old.get("published_date"):
            old["published_date"] = normalized["published_date"]
        for extra in ("score", "rrf"):  # keep the best retriever score / fused rank
            if normalized.get(extra) is not None and normalized[extra] > old.get(extra, -1):
                old[extra] = normalized[extra]

    return merged


_MODRINTH = re.compile(
    r"^https?://(?:www\.)?modrinth\.com/(mod|plugin|datapack|shader|resourcepack|modpack|project)/([^/?#]+)([^?#]*)",
    re.IGNORECASE)


async def canonicalize(ctx, sources: list[dict[str, Any]]) -> int:
    """Rewrite source URLs in place; returns how many changed."""
    pending: dict[str, list[tuple[dict[str, Any], str]]] = {}
    changed = 0
    for source in sources:
        url = str(source.get("url") or "")
        canonical = normalize_url(url)
        if hostname(url) == "api.github.com" and hostname(canonical) == "github.com":
            source["url"] = canonical
            changed += 1
        match = _MODRINTH.match(url)
        if match:
            pending.setdefault(match.group(2), []).append((source, match.group(3) or ""))
    if not pending:
        return changed
    projects = await ctx.backends.modrinth_projects(list(pending))
    for key, items in pending.items():
        project = projects.get(key) or projects.get(key.lower())
        if not project:
            continue
        for source, rest in items:
            canonical = f"https://modrinth.com/{project['project_type']}/{project['slug']}{rest.rstrip('/')}"
            if source["url"] != canonical:
                source["url"] = canonical
                changed += 1
    return changed
