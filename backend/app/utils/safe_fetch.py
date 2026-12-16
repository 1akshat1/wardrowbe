"""Fetch a URL the user pasted, without letting it reach the server's own network.

The API runs in Docker next to postgres, redis and the AI bridges, and the Pi sits on a
home LAN and a tailnet. A pasted link (or an image URL found on a page) must never become a
request to any of those, so every hop of a redirect chain is resolved and checked: only
http/https on the default ports, and only addresses that are globally routable.

Known gap: the name is resolved again by httpx when it connects, so a DNS server that
answers differently the second time (rebinding) could slip past. Acceptable for a
single-user app; the bridges also require a bearer token.
"""

import asyncio
import ipaddress
import socket
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import httpx

MAX_REDIRECTS = 5
BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


class UnsafeURLError(ValueError):
    """The URL is not one the server may fetch."""


class FetchError(Exception):
    """The fetch itself failed (network, status, size, type)."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


@dataclass
class Fetched:
    url: str
    status: int
    content_type: str
    body: bytes


def require_http_url(value: str | None) -> str | None:
    """Pydantic validator: only http(s) links may be stored (they render as <a href>)."""
    if value is None:
        return None
    value = value.strip()
    if urlsplit(value).scheme not in ("http", "https"):
        raise ValueError("Only http and https links are allowed")
    return value


def _check_url(url: str) -> tuple[str, int]:
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https"):
        raise UnsafeURLError("Only http and https links are supported")
    if parts.username or parts.password:
        raise UnsafeURLError("Links with a username or password are not supported")
    host = parts.hostname
    if not host:
        raise UnsafeURLError("The link has no host")
    default_port = 443 if parts.scheme == "https" else 80
    try:
        port = parts.port or default_port
    except ValueError:
        raise UnsafeURLError("The link has an invalid port") from None
    if port != default_port:
        raise UnsafeURLError("Links on non-standard ports are not supported")
    return host, port


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    # is_global is False for loopback, RFC 1918, link-local, the 100.64/10 range
    # Tailscale uses, and other reserved blocks.
    return ip.is_global and not ip.is_multicast


async def _resolve(host: str, port: int) -> set[str]:
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise UnsafeURLError("The link's host could not be found") from None
    return {info[4][0] for info in infos}


async def check_public_url(url: str) -> None:
    """Raise UnsafeURLError unless every address the host resolves to is public."""
    host, port = _check_url(url)
    addresses = await _resolve(host, port)
    if not addresses or not all(_is_public(a) for a in addresses):
        raise UnsafeURLError("That address is not on the public internet")


async def safe_get(
    url: str,
    *,
    max_bytes: int,
    timeout: float = 15.0,
    accept: str = "*/*",
    client: httpx.AsyncClient | None = None,
) -> Fetched:
    """GET a public URL, following up to MAX_REDIRECTS redirects, each one re-checked."""
    headers = {**BROWSER_HEADERS, "Accept": accept}
    own_client = client is None
    client = client or httpx.AsyncClient(timeout=timeout, follow_redirects=False)
    try:
        current = url.strip()
        for _ in range(MAX_REDIRECTS + 1):
            await check_public_url(current)
            try:
                async with client.stream("GET", current, headers=headers) as response:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location:
                            raise FetchError("Redirect without a location", response.status_code)
                        current = urljoin(current, location)
                        continue
                    if response.status_code >= 400:
                        raise FetchError(
                            f"The site answered {response.status_code}", response.status_code
                        )
                    declared = response.headers.get("content-length")
                    if declared and declared.isdigit() and int(declared) > max_bytes:
                        raise FetchError("The file is too large")
                    chunks: list[bytes] = []
                    size = 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > max_bytes:
                            raise FetchError("The file is too large")
                        chunks.append(chunk)
                    return Fetched(
                        url=current,
                        status=response.status_code,
                        content_type=response.headers.get("content-type", "").lower(),
                        body=b"".join(chunks),
                    )
            except httpx.TimeoutException as e:
                raise FetchError("The site took too long to answer") from e
            except httpx.HTTPError as e:
                raise FetchError("The site could not be reached") from e
        raise FetchError("Too many redirects")
    finally:
        if own_client:
            await client.aclose()
