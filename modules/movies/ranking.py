"""Smart auto-selection & self-ranking for movie providers (pure logic, injectable lookup).

Users never pick site names. For a title + censorship mode we race the eligible
provider slots concurrently, then rank responders by:
  1. net user rating (👍 − 👎 from SQLite `movie_provider_votes`, passed in as stats),
  2. measured lookup latency (fastest wins ties),
  3. base priority order below.
Dub studios (سورن / تهران دابشو) are never auto-delivered for censored titles —
the handler shows explicit «دیدن با دوبله …» buttons when they are available;
they only participate in the race for «🔄 تغییر منبع» after a delivery.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field

from . import providers, service

UNCENSORED_BASE: tuple[str, ...] = ("zardfilm", "zarrinfilm", "aniplus")
CENSORED_STREAMERS: tuple[str, ...] = ("filmnet", "filimo")
DUB_BASE: tuple[str, ...] = ("soren", "tehran_dubshow")
DUB_KEYS: frozenset[str] = frozenset(DUB_BASE)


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
    return [k for k in _base_order(item, mode) if providers.eligible(item, k)]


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
    delegates to `providers.lookup` for slots whose adapter is actually configured.
    """
    keys = [k for k in candidate_keys(item, mode) if k not in set(exclude)]
    if lookup_fn is None:
        keys = [k for k in keys if providers.SLOTS[k].adapter.resolve is not None]
        lookup_fn = providers.lookup
    if not keys:
        return None

    async def timed(key: str):
        started = time.perf_counter()
        try:
            rows = await lookup_fn(key, item, season, episode)
        except Exception:
            return key, [], time.perf_counter() - started
        return key, list(rows or []), time.perf_counter() - started

    results = await asyncio.gather(*(timed(k) for k in keys))
    latencies = {key: lat for key, _rows, lat in results}
    responders = {key: rows for key, rows, _lat in results if rows}
    if not responders:
        return None
    ranked = rank_provider_keys(responders, stats=stats, latencies=latencies, item=item, mode=mode)
    winner = ranked[0]
    return AutoChoice(key=winner, rows=tuple(responders[winner]), latencies=latencies, ranked=tuple(ranked))
