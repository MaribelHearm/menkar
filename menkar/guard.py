"""Block server-side fetches of loopback, private, link-local and other non-global addresses.

URLs reach this tool from search results and from pages an agent has read, so they are
untrusted. Every hop is checked (redirects are followed manually). Resolution happens just
before the request; a DNS answer that changes between check and connect is not covered.
MENKAR_FETCH_ALLOW_PRIVATE=1 or MENKAR_FETCH_ALLOW_HOSTS=host1,host2 opt out for local testing.

Fake-IP DNS (e.g. OpenClash, default 198.18.0.0/15) answers every name with a placeholder
address and resolves the real target inside the proxy. Such answers are allowed for host
names because the real address cannot be known locally; literal IPs in that range, literal
private IPs and names resolving to private addresses stay blocked.
"""
import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit

import httpx

from .config import Settings
from .util import ToolError

MAX_REDIRECTS = 5


class BlockedURL(ToolError):
    def __init__(self, url: str, reason: str) -> None:
        super().__init__(f"blocked_private_address: {reason}", "BLOCKED")
        self.url = url
        self.reason = reason


def _is_public(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None:
        address = mapped
    return address.is_global and not address.is_multicast


async def check_url(url: str, settings: Settings) -> None:
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().strip(".")
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError as exc:
        raise BlockedURL(url, f"unparsable URL ({exc})") from exc
    if parts.scheme not in {"http", "https"}:
        raise BlockedURL(url, f"scheme {parts.scheme or '(none)'} is not http/https")
    if not host:
        raise BlockedURL(url, "missing host")
    if settings.allow_private_fetch or host in settings.allow_fetch_hosts:
        return
    resolved_by_dns = False
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        resolved_by_dns = True
        try:
            infos = await asyncio.to_thread(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM)
        except (socket.gaierror, UnicodeError):
            return  # unresolvable here; the request itself will fail with a DNS error
        addresses = [ipaddress.ip_address(info[4][0].split("%", 1)[0]) for info in infos]
    fake_ip = [ipaddress.ip_network(net, strict=False) for net in settings.fake_ip_networks]
    for address in addresses:
        if resolved_by_dns and any(address in net for net in fake_ip):
            continue
        if not _is_public(address):
            raise BlockedURL(url, "target resolves to a non-public address; server-side access is blocked")


async def guarded_get(
    client: httpx.AsyncClient, url: str, settings: Settings, headers: dict[str, str] | None = None
) -> httpx.Response:
    """GET with manual redirect handling so every hop passes check_url."""
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        await check_url(current, settings)
        response = await client.get(current, headers=headers, follow_redirects=False)
        location = response.headers.get("location")
        if response.is_redirect and location:
            current = str(response.url.join(location))
            continue
        return response
    raise httpx.TooManyRedirects(f"Exceeded {MAX_REDIRECTS} redirects", request=response.request)
