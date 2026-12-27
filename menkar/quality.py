"""Content-quality heuristics and fetch error classification. Pure functions, no network."""
from html.parser import HTMLParser
import json
import re
from urllib.parse import urlparse

import httpx

_ANTI_BOT_MARKERS = [
    "verify you are human",
    "checking your browser",
    "请完成人机验证",
    "请验证您是人类",
    "complete the captcha",
    "cf-challenge",
    "请登录",
    "需要登录",
    "login required",
    "sign in to continue",
]

def github_blob_to_raw_url(url: str) -> str | None:
    """Rewrite https://github.com/owner/repo/blob/ref/path to raw.githubusercontent.com."""
    parsed = urlparse(str(url or "").strip())
    if parsed.scheme not in {"http", "https"} or parsed.netloc.lower() != "github.com":
        return None
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) < 5 or parts[2] != "blob":
        return None
    return f"https://raw.githubusercontent.com/{parts[0]}/{parts[1]}/{'/'.join(parts[3:])}"


def _mime_is_text_like(content_type: str | None) -> bool:
    ct = str(content_type or "").split(";", 1)[0].strip().lower()
    if not ct:
        return True
    return (
        ct.startswith("text/")
        or ct in {"application/json", "application/ld+json", "application/xml", "application/xhtml+xml"}
        or ct.endswith("+json")
        or ct.endswith("+xml")
    )


def content_looks_thin(content: str) -> bool:
    text = str(content or "").strip()
    if len(text) >= 500:
        return False
    if not text:
        return True
    has_html_structure = bool(re.search(r"</?(p|article|main|section|h[1-6]|pre|code|ul|ol|li)\b", text, re.I))
    has_markdown_structure = bool(re.search(r"(?m)^(#{1,6}\s+|[-*]\s+|\d+\.\s+|```)", text))
    return not (has_html_structure or has_markdown_structure or "\n\n" in text)


def looks_like_anti_bot(content: str, url: str, content_type: str | None = None) -> tuple[bool, str]:
    stripped = str(content or "").strip()
    if not _mime_is_text_like(content_type):
        return True, "non_html_response"
    if not stripped:
        return True, "empty_content"
    if github_blob_to_raw_url(url) and (
        "<html" in stripped[:2000].lower() or "github.githubassets.com" in stripped or 'id="client-env"' in stripped
    ):
        return True, "github_blob_page"
    head = stripped[:4000]
    if re.search(r"<title[^>]*>\s*Just a moment\.\.\.\s*</title>", head, re.I | re.S):
        return True, "anti_bot_detected"
    if re.search(r"<meta[^>]+property=[\"']og:title[\"'][^>]+content=[\"']Just a moment\.\.\.[\"']", head, re.I | re.S):
        return True, "anti_bot_detected"
    if len(stripped) < 2000 and any(marker in stripped.lower() for marker in _ANTI_BOT_MARKERS):
        return True, "anti_bot_detected"
    if content_looks_thin(stripped):
        return True, "empty_content"
    return False, ""


def looks_like_raw_html(content: str, content_type: str | None = None) -> bool:
    text = str(content or "").lstrip().lower()
    if is_json_content_type(content_type):
        try:
            json.loads(str(content or ""))
        except ValueError:
            pass  # A mislabeled HTML response still needs the usual quality checks.
        else:
            return False
    if "text/html" in str(content_type or "").lower():
        return True
    return text.startswith(("<!doctype", "<html", "<head", "<body")) or bool(
        re.search(r"<(script|meta|link|div|span|main|article|section)\b", text[:1200])
    )


def is_json_content_type(content_type: str | None) -> bool:
    mime = str(content_type or "").split(";", 1)[0].strip().lower()
    return mime == "application/json" or mime.endswith("+json")


def classify_status_code(status_code: int) -> str:
    if status_code == 404:
        return "http_404"
    if status_code == 403:
        return "http_403"
    if status_code == 429:
        return "http_429"
    if 500 <= status_code <= 599:
        return "http_5xx"
    return "unknown"


def _network_message_class(message: str) -> str:
    if "name or service not known" in message or "temporary failure in name resolution" in message:
        return "dns_error"
    return "connection_error"


def classify_fetch_exception(exc: BaseException) -> str:
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    if isinstance(exc, httpx.ConnectError):
        return _network_message_class(str(exc).lower())
    if isinstance(exc, httpx.HTTPStatusError):
        return classify_status_code(exc.response.status_code)
    if isinstance(exc, httpx.TransportError):
        message = str(exc).lower()
        if "ssl" in message or "certificate" in message:
            return "ssl_error"
        return _network_message_class(message)
    return "unknown"


def classify_fetch_error(error: str) -> str:
    text = str(error or "").lower()
    if "blocked_private_address" in text:
        return "blocked_private_address"
    if "anti_bot_detected" in text or "github_blob_page" in text:
        return "anti_bot_detected"
    for reason in ("content_too_short", "extraction_incomplete", "js_shell", "login_wall", "quota_exhausted", "budget_exceeded"):
        if reason in text:
            return reason
    if "raw_html_needs_cleaning" in text:
        return "raw_html_needs_cleaning"
    if "empty_content" in text or "empty" in text or "low_quality" in text or "script_heavy" in text:
        return "empty_content"
    if "non_html_response" in text:
        return "non_html_response"
    for status, cls in {":404": "http_404", ":403": "http_403", ":429": "http_429"}.items():
        if status in text or text.endswith(status[1:]):
            return cls
    if re.search(r":5\d\d\b", text):
        return "http_5xx"
    if "timeout" in text:
        return "timeout"
    if "ssl" in text or "certificate" in text:
        return "ssl_error"
    if "dns_error" in text or "name or service not known" in text:
        return "dns_error"
    if "connecterror" in text or "connection_error" in text or "network is unreachable" in text:
        return "connection_error"
    return "unknown"


def should_retry_github_raw(error: str | None) -> bool:
    return classify_fetch_error(error or "") in {"anti_bot_detected", "empty_content", "non_html_response", "content_too_short", "js_shell"}


_SKIP_TAGS = {"script", "style", "noscript", "svg", "template", "iframe", "head"}
_BLOCK_TAGS = {"p", "div", "br", "li", "tr", "section", "article", "header", "footer", "h1", "h2", "h3", "h4", "h5",
               "h6", "pre", "blockquote", "table", "ul", "ol", "main", "nav", "hr"}


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.title = ""
        self._skip = 0
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag == "title":
            self._in_title = True
        if tag in _SKIP_TAGS:
            self._skip += 1
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        if tag in _SKIP_TAGS and self._skip:
            self._skip -= 1
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        elif not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> tuple[str, str]:
    """(title, readable text) without third-party parsers; good enough for archived pages."""
    parser = _TextExtractor()
    parser.feed(html)
    parser.close()
    text = re.sub(r"[ \t\r\f\v]+", " ", "".join(parser.parts))
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return parser.title.strip(), text


def page_quality(content: str, content_type: str | None = None) -> tuple[bool, str]:
    """Detect interstitials using visible content, not keywords in scripts or article topics."""
    is_html = looks_like_raw_html(content, content_type)
    title, visible = html_to_text(content) if is_html else ("", content)
    text = visible.strip()
    low, heading = text.lower(), title.lower().strip()
    if not _mime_is_text_like(content_type):
        return True, "non_html_response"
    challenge = ("verify you are human", "checking your browser", "verify that you are human",
                 "please complete the security check", "performing security verification",
                 "请完成人机验证", "请验证您是人类", "complete the captcha")
    if (heading.startswith(("just a moment", "attention required", "access denied", "security verification"))
            or (len(text) < 2000 and any(m in low for m in challenge))):
        return True, "anti_bot_detected"
    if len(text) < 1500 and (any(m in low for m in ("sign in to continue", "log in to continue", "login required", "需要登录", "请登录后"))
                             or (heading in ("sign in", "log in", "login", "登录") and 'type="password"' in content.lower())):
        return True, "login_wall"
    if is_html and len(text) < 200 and ("<script" in content.lower()) and (
            len(text) < 80 or len(re.findall(r"<script\b", content, re.I)) >= 8
            or any(m in low for m in ("enable javascript", "javascript is required", "javascript disabled", "turn on javascript"))):
        return True, "js_shell"
    if is_html and "<script" in content.lower():
        # Some dashboards have substantial static instructions around empty data panels.
        # Those instructions alone must not masquerade as the requested content.
        articles = re.findall(r"<article\b[^>]*>(.*?)</article>", content, re.I | re.S)
        if len(articles) >= 2 and all(len(html_to_text(a)[1].strip()) < 40 for a in articles):
            return True, "js_shell"
    if len(text) < 80:
        return True, "empty_content" if not text else "content_too_short"
    return False, ""


MIN_READABLE_CHARS = 500
MIN_EXTRACTION_RATIO = 0.6
MIN_STRUCTURED_CHARS = 200
MIN_STRUCTURED_RECALL = 0.8


def _comparison_text(text: str) -> str:
    # Do not count URL length or Markdown decoration as recovered page text. Stop at
    # link delimiters so Chinese prose immediately after a link is not swallowed.
    return re.sub(r"\W", "", re.sub(r"https?://[^\s<>\])]+", "", text)).lower()


def _text_shingles(text: str) -> set[str]:
    return {text[i:i + 5] for i in range(len(text) - 4)}


def extraction_quality(raw: str, body: str, info: dict | None = None) -> str | None:
    """Conservatively reject loss against this response, without a historical oracle."""
    from lxml import etree, html

    visible = _comparison_text(html_to_text(raw)[1])
    extracted = _comparison_text(body)
    ratio = len(extracted) / len(visible) if visible else 0.0
    metrics = {"readable_chars": len(visible), "extracted_chars": len(extracted),
               "extracted_ratio": round(ratio, 3)}
    if info is not None:
        info.update(metrics)
    if len(visible) >= MIN_READABLE_CHARS and ratio < MIN_EXTRACTION_RATIO:
        if info is not None:
            info["incomplete_reason"] = "readable_text_ratio"
        return "extraction_incomplete"

    # A long article can hide the loss of a whole table or code sample in its total
    # character count. Check substantial structured blocks independently, including
    # nested tables as one block. Shingles tolerate whitespace/Markdown changes.
    tree = html.fromstring(raw)
    body_shingles = _text_shingles(extracted)
    blocks = tree.xpath("//table[not(ancestor::table)] | //dl[not(ancestor::table or ancestor::dl)]"
                        " | //pre[not(ancestor::table or ancestor::pre)]")
    for block in blocks:
        source = _comparison_text(html_to_text(etree.tostring(block, encoding="unicode", with_tail=False))[1])
        if len(source) < MIN_STRUCTURED_CHARS:
            continue
        shingles = _text_shingles(source)
        recall = len(shingles & body_shingles) / len(shingles)
        if recall < MIN_STRUCTURED_RECALL:
            if info is not None:
                info.update(incomplete_reason="structured_text_loss", incomplete_tag=block.tag,
                            structured_chars=len(source), structured_recall=round(recall, 3))
            return "extraction_incomplete"
    return None


def extract_html(raw: str, url: str, output_format: str = "markdown", *,
                 info: dict | None = None) -> tuple[str, str, str | None]:
    """Local extraction only. Returns title, body and a quality rejection (if any)."""
    import trafilatura

    title, _ = html_to_text(raw)
    bad, reason = page_quality(raw, "text/html")
    if bad:
        return title, "", reason
    body = trafilatura.extract(raw, url=url, output_format="txt" if output_format == "text" else "markdown",
                               include_links=True, include_tables=True, include_comments=False,
                               include_images=True, favor_recall=True, fast=True) or ""
    bad, reason = page_quality(body, "text/plain")
    incomplete = extraction_quality(raw, body, info)
    return title, body, incomplete or (reason if bad else None)
