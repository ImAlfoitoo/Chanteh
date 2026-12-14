"""Smart auto-selection & self-ranking for movie providers (pure logic, injectable lookup).

Users never pick site names. For a title + censorship mode we race the eligible
provider slots concurrently, then rank responders by:
  1. net user rating (👍 − 👎 from SQLite `movie_provider_votes`, passed in as stats),
  2. measured lookup latency (fastest wins ties),
  3. base priority order below.
Studio dubs require an explicit choice and a confirmed matching release.
"""
from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass, field

from . import providers, service

UNCENSORED_BASE = tuple(key for key, slot in providers.SLOTS.items() if slot.mode == service.CENSORSHIP_UNCENSORED)
CENSORED_STREAMERS = ("filmnet", "filimo") + tuple(
    key for key, slot in providers.SLOTS.items() if slot.mode == service.CENSORSHIP_CENSORED and key not in ("filmnet", "filimo")
)
DUB_BASE: tuple[str, ...] = ("soren", "tehran_dubshow")
DUB_KEYS: frozenset[str] = frozenset(DUB_BASE)
PUBLIC_PORTALS = {row['key']: row['base_url'] for row in service.PORTAL_REGISTRY
                  if row['key'] in ('uptvs', 'doostihaa') and row['censorship'] == service.CENSORSHIP_CENSORED}


async def public_releases(key, item, season, episode):
    """Probe matching releases on explicit request, outside discovery and the background warmer."""
    base = PUBLIC_PORTALS[key]
    if not service.download_portal_enabled(base):
        return []
    if os.getenv("MOVIES_PERSIAN_MIRRORS") and service._host_key(base) not in {
        service._host_key(url) for url in service.get_persian_mirrors(censorship=service.CENSORSHIP_CENSORED)
    }:
        return []

    async def search(title):
        page = await service._fetch_html(service.build_mirror_search_url(base, title), timeout_s=3)
        if not page:
            return []
        hits = await service._parse_html(service.parse_persian_search_results_html, page, base)
        return [hit['url'] for hit in hits if service._host_key(hit.get('url', '')) == service._host_key(base)
                and service._matches_title(item, hit)]

    names = dict.fromkeys(name for name in (item.title_en, item.title_fa) if name)
    batches = await service._race_results({name: search(name) for name in names}, timeout=3.2)
    urls = list(dict.fromkeys(url for results in batches.values() for url in results))
    if not urls:
        return []
    page = await service._fetch_and_parse_mirror_page(urls[0], expected=item)
    sources = [s for s in (page or {}).get('sources', ()) if s.is_direct_media
               and (s.season, s.episode) == (season, episode) and s.effective_censorship == service.CENSORSHIP_CENSORED]
    unique = {s.url: s for s in sources[:6]}
    probes = await service._race_results({url: service.verify_media_source(s, timeout_s=4) for url, s in unique.items()}, timeout=4.1)
    return [row for row in probes.values() if row and row.size_bytes > 0]


@dataclass(frozen=True)
class AutoChoice:
    key: str
    rows: tuple = ()
    latencies: dict[str, float] = field(default_factory=dict)
    ranked: tuple[str, ...] = ()


def net_scores(stats: dict[str, tuple[int, int]] | None) -> dict[str, int]:
    """Convert `{key: (pos, neg)}` stats to `{key: net}` (ints pass through)."""
    out: dict[str, int] = {}
    for key, value in (stats or {}).items():
        if isinstance(value, tuple):
            out[key] = int(value[0] or 0) - int(value[1] or 0)
        else:
            out[key] = int(value or 0)
    return out


def _base_order(item, mode: str) -> tuple[str, ...]:
    if mode == service.CENSORSHIP_UNCENSORED:
        aniplus_first = getattr(item, "kind", "") == "انیمه" or "انیمه" in (getattr(item, "genres", "") or "")
        if aniplus_first:
            return ("aniplus",) + tuple(k for k in UNCENSORED_BASE if k != "aniplus")
        return UNCENSORED_BASE
    if mode == service.CENSORSHIP_CENSORED:
        return DUB_BASE + CENSORED_STREAMERS
    return UNCENSORED_BASE + CENSORED_STREAMERS


def candidate_keys(item, mode: str) -> list[str]:
    """Eligible slot keys for an auto race (anime-only `aniplus` honoured via `providers.eligible`)."""
    return [k for k in _base_order(item, mode) if providers.eligible(item, k) and providers.SLOTS[k].mode == mode
            and k not in DUB_KEYS and (k != 'animateart' or item.kind == 'انیمه' or 'انیمه' in item.genres)]


def matching_releases(key, item, season: int, episode: int, mode: str, rows) -> list[service.MediaSource]:
    """Revalidate the exact selection after each lookup, including refreshed signed links."""
    if (not providers.eligible(item, key) or not service.valid_selection(item, season, episode)
            or mode not in (service.CENSORSHIP_CENSORED, service.CENSORSHIP_UNCENSORED)):
        return []
    slot = providers.SLOTS[key]
    if slot.mode and slot.mode != mode:
        return []
    return [row for row in rows or () if isinstance(row, service.MediaSource)
            and (row.season, row.episode) == (season, episode) and row.is_direct_media
            and service._source_matches_title(row, item)
            and (row.effective_censorship or slot.mode) == mode
            and (key not in DUB_KEYS or row.audio_tag == service.AUDIO_DUB)]


async def matching_dubs(item, season: int, episode: int, mode: str) -> dict:
    """Skip full portal discovery while browsing. Only the two studio buttons need a probe."""
    if not mode or not service.valid_selection(item, season, episode):
        return {}
    jobs = {key: providers.lookup(key, item, season, episode) for key in DUB_BASE
            if providers.eligible(item, key) and providers.SLOTS[key].adapter.resolve is not None}
    results = await service._race_results(jobs, timeout=1.5)
    return {key: matches for key, rows in results.items()
            if (matches := matching_releases(key, item, season, episode, mode, rows))}


def rank_provider_keys(
    keys,
    *,
    stats: dict | None = None,
    latencies: dict[str, float] | None = None,
    item=None,
    mode: str = "",
) -> list[str]:
    """Order keys by (−net rating, latency, base priority). Missing latency = ∞ when timing runs."""
    nets = net_scores(stats)
    base = {k: i for i, k in enumerate(_base_order(item, mode))}
    timed = latencies is not None

    def sort_key(key: str):
        latency = (latencies or {}).get(key, float("inf")) if timed else 0.0
        return (-nets.get(key, 0), latency, base.get(key, 99))

    return sorted(keys, key=sort_key)


async def race_auto_provider(
    item,
    season: int,
    episode: int,
    mode: str,
    *,
    stats: dict | None = None,
    exclude: tuple[str, ...] = (),
    lookup_fn=None,
) -> AutoChoice | None:
    """Race eligible providers concurrently and return the highest-ranked responder.

    `lookup_fn(key, item, season, episode)` is injectable for tests; by default it
    verifies media from configured adapters and the enabled public portals.
    """
    if not service.valid_selection(item, season, episode):
        return None
    keys = [k for k in candidate_keys(item, mode) if k not in exclude]
    live = lookup_fn is None
    if live:
        keys = [k for k in keys if providers.SLOTS[k].adapter.resolve is not None]
        lookup_fn = providers.verified
        if mode == service.CENSORSHIP_CENSORED:
            keys.extend(k for k in PUBLIC_PORTALS if k not in exclude)
    if not keys:
        return None

    async def timed(key: str):
        started = time.perf_counter()
        try:
            if live and key in PUBLIC_PORTALS:
                async with asyncio.timeout(10):
                    rows = await public_releases(key, item, season, episode)
                return key, rows, time.perf_counter() - started
            async with asyncio.timeout(providers.SLOTS[key].timeout):
                rows = await lookup_fn(key, item, season, episode)
                rows = matching_releases(key, item, season, episode, mode, rows)
        except Exception:
            return key, [], time.perf_counter() - started
        return key, rows, time.perf_counter() - started

    # A later response can only beat an existing winner on votes. Allow a short
    # grace period for alternatives, without stalling on every slow mirror.
    tasks = {asyncio.create_task(timed(key)): key for key in keys}
    pending = set(tasks)
    results = []
    scores = net_scores(stats)
    try:
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            results.extend(task.result() for task in done)
            best = max((scores.get(key, 0) for key, rows, _ in results if rows), default=None)
            if pending and best is not None and all(scores.get(tasks[task], 0) <= best for task in pending):
                done, pending = await asyncio.wait(pending, timeout=0.1)
                results.extend(task.result() for task in done)
                break
    finally:
        for task in pending:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    latencies = {key: lat for key, _rows, lat in results}
    responders = {key: rows for key, rows, _lat in results if rows}
    if not responders:
        return None
    ranked = rank_provider_keys(responders, stats=stats, latencies=latencies, item=item, mode=mode)
    winner = ranked[0]
    return AutoChoice(key=winner, rows=tuple(responders[winner]), latencies=latencies, ranked=tuple(ranked))
