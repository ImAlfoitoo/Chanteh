"""Replace resolve in one adapter with async def resolve(item, season, episode).

Return fresh MediaSource rows for that title. (0, 0) requests the movie or a
series availability overview with actual episode coordinates. Dub adapters
must confirm the studio and set audio_tag=AUDIO_DUB. Never cache signed URLs.
"""
import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from types import ModuleType

from .. import service as svc

Resolver = Callable[[svc.TitleItem, int, int], Awaitable[Sequence[svc.MediaSource]]]

from . import animateart, aniplus, filimo, filmnet, sheida, soren, tehran_dubshow, zardfilm, zarfilm, zarrinfilm


@dataclass(frozen=True)
class Slot:
    adapter: ModuleType
    label: str
    mode: str
    timeout: float


SLOTS = {
    'zardfilm': Slot(zardfilm, 'زردفیلم', 'uncensored', 5),
    'zarrinfilm': Slot(zarrinfilm, 'زرین‌فیلم', 'uncensored', 6),
    'zarfilm': Slot(zarfilm, 'زرفیلم', 'uncensored', 6),
    'aniplus': Slot(aniplus, 'انی‌پلاس', 'uncensored', 7),
    'animateart': Slot(animateart, 'انیمیشن آرت', 'uncensored', 6),
    'filimo': Slot(filimo, 'فیلیمو', 'censored', 3),
    'filmnet': Slot(filmnet, 'فیلم‌نت', 'censored', 4),
    'sheida': Slot(sheida, 'شیدا', 'censored', 5),
    'soren': Slot(soren, 'دوبله سورن', '', 4.5),
    'tehran_dubshow': Slot(tehran_dubshow, 'تهران دابشو', '', 5.5),
}


def eligible(item, key):
    return key in SLOTS and (
        key not in ('aniplus', 'animateart')
        or item.kind == 'انیمه'
        or 'انیمه' in (item.genres or '')
    )


async def lookup(key, item, season=0, episode=0):
    if not eligible(item, key):
        return []
    slot = SLOTS[key]
    resolve = slot.adapter.resolve
    if resolve is None:
        return []
    async with asyncio.timeout(slot.timeout):
        rows = await resolve(item, season, episode)
    result = []
    for row in rows:
        if not row.is_direct_media or not svc._source_matches_title(row, item):
            continue
        if not svc.valid_selection(item, row.season, row.episode):
            continue
        if (season or episode) and (row.season, row.episode) != (season, episode):
            continue
        if not slot.mode and row.audio_tag != svc.AUDIO_DUB:
            continue
        if slot.mode and row.censorship and row.censorship != slot.mode:
            continue
        result.append(replace(row, mirror=key, censorship=slot.mode or row.censorship))
    return result


async def overview(item, season=0, episode=0):
    keys = [k for k in SLOTS if eligible(item, k) and SLOTS[k].adapter.resolve]
    batches = await asyncio.gather(*(lookup(k, item, season, episode) for k in keys), return_exceptions=True)
    return {k: rows for k, rows in zip(keys, batches) if isinstance(rows, list) and rows}


async def verified(key, item, season, episode):
    """Refresh expired URLs once and compare actual sizes within one source."""
    async def check(row):
        return await svc.verify_media_source(row, timeout_s=SLOTS[key].timeout, fresh=True)

    for attempt in range(2):
        rows = await lookup(key, item, season, episode)
        if not rows:
            break
        results = await asyncio.gather(*(check(row) for row in rows), return_exceptions=True)
        files = [r for r in results if isinstance(r, svc.MediaSource)]
        if files and (len(files) == len(rows) or attempt):
            return sorted(files, key=lambda r: r.size_bytes)
    return []
