"""Proxy-aware aiohttp helpers, consolidated SSRF/public URL validation, and OpenGraph image extraction."""
from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from contextlib import asynccontextmanager
from typing import AsyncIterator
from urllib.parse import urljoin, urlparse

import aiohttp
from bs4 import BeautifulSoup

LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
_BARE_DOMAIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z]{2,})+(?:/.*)?$")
_PRIVATE_HOST_SUFFIXES = (".local", ".internal", ".localhost", ".lan", ".home.arpa")


def is_local_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in LOCAL_HOSTS


def _is_non_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


def is_public_http_url(url: str, *, require_tld: bool = False, resolve_dns: bool = False) -> bool:
    """Shared SSRF guard: allow only public HTTP(S) URLs without embedded credentials or private/loopback targets."""
    raw = (url or "").strip()
    if not raw or any(ch.isspace() for ch in raw):
        return False
    try:
        p = urlparse(raw)
    except Exception:
        return False
    if p.scheme.lower() not in ("http", "https"):
        return False
    if p.username or p.password:
        return False
    host = (p.hostname or "").strip().lower().rstrip(".")
    if not host or host in ("localhost", "localhost.localdomain", "0.0.0.0", "::", "::1"):
        return False
    if host.endswith(_PRIVATE_HOST_SUFFIXES):
        return False
    try:
        ip = ipaddress.ip_address(host)
        return not _is_non_public_ip(ip)
    except ValueError:
        if require_tld:
            if "." not in host:
                return False
            tld = host.rsplit(".", 1)[-1]
            if len(tld) < 2 or not tld.isalpha():
                return False
    if resolve_dns:
        try:
            infos = socket.getaddrinfo(host, None)
            if not infos:
                return False
            for info in infos:
                ip = ipaddress.ip_address(info[4][0])
                if _is_non_public_ip(ip):
                    return False
        except Exception:
            return False
    return True


def normalize_public_url(raw: str, *, max_len: int = 2048, resolve_dns: bool = False) -> str | None:
    """Normalize a public HTTP(S) URL (accepting bare domains like `t.me/bot`) and enforce SSRF validation."""
    candidate = (raw or "").strip().strip("<>")
    if not candidate or len(candidate) > max_len or any(ch.isspace() for ch in candidate):
        return None
    if "://" not in candidate:
        if _BARE_DOMAIN_RE.match(candidate):
            candidate = "https://" + candidate
        else:
            return None
    if not is_public_http_url(candidate, require_tld=True, resolve_dns=resolve_dns):
        return None
    return candidate


def extract_og_images(page_html: str, base_url: str) -> list[str]:
    """Extract unique OpenGraph / Twitter card image URLs from an HTML page (pure HTML parser)."""
    soup = BeautifulSoup(page_html, "html.parser")
    seen: set[str] = set()
    out: list[str] = []
    for attr_name, prop_vals in (
        ("property", ("og:image", "og:image:secure_url")),
        ("name", ("twitter:image", "twitter:image:src")),
    ):
        for tag in soup.find_all("meta", attrs={attr_name: lambda v: v and v.lower() in prop_vals}):
            raw = (tag.get("content") or "").strip()
            if not raw:
                continue
            full = urljoin(base_url, raw)
            if full.startswith(("http://", "https://")) and full not in seen:
                seen.add(full)
                out.append(full)
    return out


def is_socks_proxy(proxy_url: str | None) -> bool:
    if not proxy_url:
        return False
    return proxy_url.strip().lower().startswith(("socks4://", "socks4a://", "socks5://", "socks5h://"))


def build_connector(proxy_url: str | None) -> aiohttp.BaseConnector | None:
    """Return a SOCKS ProxyConnector when proxy_url uses socks*, else None."""
    if not is_socks_proxy(proxy_url):
        return None
    from aiohttp_socks import ProxyConnector

    return ProxyConnector.from_url(proxy_url.strip())


@asynccontextmanager
async def http_session(
    url: str,
    proxy_url: str | None = None,
    *,
    headers: dict[str, str] | None = None,
    timeout: aiohttp.ClientTimeout | None = None,
) -> AsyncIterator[tuple[aiohttp.ClientSession, str | None]]:
    """Yield `(ClientSession, request_proxy)` safely supporting HTTP & SOCKS proxies.

    Bypasses proxy automatically for localhost/127.0.0.1 targets.
    """
    eff_proxy = None if (not proxy_url or is_local_url(url)) else proxy_url.strip()
    connector = build_connector(eff_proxy)
    request_proxy = None if connector is not None else eff_proxy
    async with aiohttp.ClientSession(headers=headers, timeout=timeout, connector=connector) as session:
        yield session, request_proxy


async def google_translate_via_aiohttp(text: str, target: str, proxy_url: str | None) -> str:
    """Fallback Google Translate request via aiohttp (+ aiohttp-socks when using SOCKS)."""
    endpoint = "https://translate.googleapis.com/translate_a/single"
    params = {"client": "gtx", "sl": "auto", "tl": target, "dt": "t", "q": text}
    timeout = aiohttp.ClientTimeout(total=20, connect=10)
    async with http_session(endpoint, proxy_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=timeout) as (s, req_proxy):
        async with s.get(endpoint, params=params, proxy=req_proxy) as r:
            r.raise_for_status()
            data = await r.json(content_type=None)
    if not isinstance(data, list) or not data or not isinstance(data[0], list):
        raise RuntimeError("unexpected translate response")
    parts = [seg[0] for seg in data[0] if isinstance(seg, list) and seg and seg[0]]
    return "".join(parts).strip()


def google_translate_via_socks_sync(text: str, target: str, proxy_url: str | None) -> str:
    """Synchronous bridge (for worker threads) calling google_translate_via_aiohttp."""
    return asyncio.run(google_translate_via_aiohttp(text, target, proxy_url))
