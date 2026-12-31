"""Local zero-key Chanteh Research MCP Server (stdio): Public Web Fetch, GitHub Repo Info, YouTube Transcripts & Live Market Check.

Zero paid API keys. Strictly contained inside the dynamically resolved Chanteh project root.
"""
from __future__ import annotations

import ipaddress
import json
import re
import socket
import sys
from pathlib import Path
from urllib.parse import urlparse

import aiohttp
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

try:
    from mcp.server.fastmcp import FastMCP
except ImportError:  # mcp 2.x fallback
    from mcp.server.mcpserver import MCPServer as FastMCP  # type: ignore

mcp = FastMCP("chanteh-research")
_HEADERS = {"User-Agent": "ChantehResearchMCP/1.0 (+https://github.com/aiogram/aiogram)"}


def _is_public_url(url: str) -> bool:
    from utils.http import is_public_http_url

    return is_public_http_url(url, require_tld=True, resolve_dns=True)


@mcp.tool()
async def fetch_webpage_text(url: str, max_chars: int = 6000) -> str:
    """Fetch a public HTTP(S) documentation or article page (SSRF-guarded) and return clean readable text."""
    if not _is_public_url(url):
        return json.dumps({"error": "Blocked non-public or invalid URL"})
    timeout = aiohttp.ClientTimeout(total=12, connect=5)
    async with aiohttp.ClientSession(headers=_HEADERS, timeout=timeout) as session:
        async with session.get(url) as resp:
            status = resp.status
            body = await resp.text(errors="replace")
    soup = BeautifulSoup(body, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    title = soup.title.string.strip() if soup.title and soup.title.string else ""
    text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
    return json.dumps(
        {"url": url, "status": status, "title": title, "text": text[:max_chars]},
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
async def github_repo_info(owner_repo: str) -> str:
    """Fetch public GitHub repository metadata (stars, license, description, topics, latest release) without an API key."""
    clean = owner_repo.strip().strip("/")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", clean):
        return json.dumps({"error": "Use 'owner/repo' format"})
    url = f"https://api.github.com/repos/{clean}"
    timeout = aiohttp.ClientTimeout(total=10, connect=5)
    async with aiohttp.ClientSession(headers={**_HEADERS, "Accept": "application/vnd.github+json"}, timeout=timeout) as s:
        async with s.get(url) as r:
            if r.status != 200:
                return json.dumps({"repo": clean, "status": r.status, "error": "GitHub API unavailable or rate-limited"})
            d = await r.json(content_type=None)
    return json.dumps(
        {
            "full_name": d.get("full_name"),
            "description": d.get("description"),
            "stars": d.get("stargazers_count"),
            "language": d.get("language"),
            "license": (d.get("license") or {}).get("spdx_id"),
            "topics": d.get("topics") or [],
            "default_branch": d.get("default_branch"),
            "updated_at": d.get("updated_at"),
            "html_url": d.get("html_url"),
        },
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
def youtube_transcript(url_or_id: str, langs: str = "en,fa", max_chars: int = 8000) -> str:
    """Fetch real manual or auto-generated YouTube video transcript (zero API key, via youtube-transcript-api)."""
    sys.path.insert(0, str(ROOT / ".agent" / "skills" / "youtube-browser-research" / "scripts"))
    import yt_inspect

    lang_list = [x.strip() for x in langs.split(",") if x.strip()] or ["en", "fa"]
    res = yt_inspect.fetch_transcript(url_or_id, lang_list, max_chars=max_chars)
    return json.dumps(res, ensure_ascii=False, indent=2)


@mcp.tool()
def youtube_video_info(url_or_id: str) -> str:
    """Fetch real YouTube video title, channel, duration, chapters, and description via yt-dlp without downloading."""
    sys.path.insert(0, str(ROOT / ".agent" / "skills" / "youtube-browser-research" / "scripts"))
    import yt_inspect

    return json.dumps(yt_inspect.fetch_info(url_or_id), ensure_ascii=False, indent=2)


@mcp.tool()
async def live_market_snapshot(symbol: str = "BTC") -> str:
    """Fetch 100% live crypto quote + Iranian/global metals summary via Chanteh's keyless crypto service."""
    from modules.crypto import service as cr_s

    q = await cr_s.get_quote(symbol, force=True)
    snap = await cr_s.get_metals_and_gold(force=True)
    return json.dumps(
        {
            "coin": (
                {
                    "symbol": q.symbol,
                    "price_usd": q.price_usd,
                    "toman_per_usd": q.toman_per_usd,
                    "change_24h": q.change_24h,
                    "source": q.source,
                }
                if q
                else None
            ),
            "dollar_toman": snap.dollar_toman,
            "usdt_toman": snap.usdt_toman,
            "metals_count": len(snap.items),
            "gold18_toman": snap.items["GOLD18"].price if "GOLD18" in snap.items else None,
            "copper_usd_lb": snap.items["COPPER"].price if "COPPER" in snap.items else None,
        },
        ensure_ascii=False,
        indent=2,
    )


if __name__ == "__main__":
    mcp.run()
