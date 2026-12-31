"""Bounded live checks for the private administration dashboard."""
import asyncio
import html
import sys
import time

import aiohttp
import psutil

from core import config
from core.middlewares import clear_maintenance_cache
from database import db
from utils.bot_ui import bidi_safe, step_card
from utils.proc import run_cmd
from utils.temp_cleaner import clean_once


async def refresh_settings() -> str:
    await db.bump_channels_version()
    clear_maintenance_cache()
    (_, targets), _, expired, removed = await asyncio.gather(
        db.membership_snapshot(), db.is_maintenance_mode(), db.prune_file_cache(),
        asyncio.to_thread(clean_once, config.TEMP_DIR, config.settings.temp_max_age_seconds),
    )
    return (f'✅ تنظیمات به‌روز شد. {len(targets)} مورد فعال، بررسی عضویت از نو در استفادهٔ بعدی. '
            f'{expired} رکورد کش و {removed} مورد موقت پاک شد.')


async def _database() -> str:
    if db.is_turso_enabled():
        if await db._scalar('SELECT 1') != 1:
            raise RuntimeError
        return 'اتصال راه دور، فقط خواندن'
    async with db._connect() as conn:
        # The uncommitted probe tests this database's write path and leaves no record.
        try:
            await conn.execute("INSERT OR REPLACE INTO bot_settings(key,value) VALUES('diagnostic_probe','ok')")
            async with conn.execute("SELECT value FROM bot_settings WHERE key='diagnostic_probe'") as cur:
                if await cur.fetchone() != ('ok',):
                    raise RuntimeError
        finally:
            await conn.rollback()
    return 'خواندن و نوشتن'


async def _ping(bot) -> str:
    start = time.monotonic()
    await bot.get_me()
    return f'{round((time.monotonic() - start) * 1000)} میلی‌ثانیه'


async def _engine(name: str) -> str:
    args = [sys.executable, '-m', 'yt_dlp'] if name == 'yt-dlp' else [config.tool(name)]
    await run_cmd([*args, '-version' if name == 'ffmpeg' else '--version'], timeout=5)
    return 'آماده'


async def _endpoint(session, url, validate) -> str:
    async with session.get(url, allow_redirects=False) as response:
        if response.status != 200:
            raise aiohttp.ClientResponseError(response.request_info, response.history, status=response.status)
        if not validate(await response.json(content_type=None)):
            raise ValueError
        return 'HTTP 200'


async def _permission(bot, target) -> str:
    member = await bot.get_chat_member(chat_id=target['chat_id'], user_id=bot.id)
    if member.status not in ('administrator', 'creator'):
        raise ValueError
    return 'مدیر است'


async def _check(label, operation):
    try:
        async with asyncio.timeout(7):
            return f'✅ {label} · {await operation}'
    except TimeoutError:
        return f'❌ {label} · پایان مهلت'
    except aiohttp.ClientResponseError as error:
        return f'❌ {label} · HTTP {error.status}'
    except Exception:
        return f'❌ {label} · تأیید نشد'


async def _channels(bot) -> list[str]:
    try:
        async with asyncio.timeout(5):
            _, targets = await db.membership_snapshot()
    except Exception:
        return ['❌ خواندن فهرست عضویت ممکن نشد']
    if not targets:
        return ['⚪ عضویت اجباری خاموش است']
    return await asyncio.gather(*(_check(html.escape(t['title'][:32]), _permission(bot, t)) for t in targets))


async def diagnostic_report(bot) -> str:
    port = config.settings.port or 7860
    endpoints = [
        ('سلامت محلی', f'http://127.0.0.1:{port}/health',
         lambda j: j.get('service') == 'chanteh-hub' and j.get('status') == 'ok'),
        ('بازار نوبیتکس', 'https://apiv2.nobitex.ir/v3/orderbook/USDTIRT', lambda j: j.get('bids')),
        ('بازار والکس', 'https://api.wallex.ir/v1/markets', lambda j: j['result']['symbols']),
        ('سریال TVMaze', 'https://api.tvmaze.com/shows/1', lambda j: j.get('name')),
        ('انیمه Jikan', 'https://api.jikan.moe/v4/anime/1', lambda j: j['data']['title']),
        ('فیلم Cinemeta', 'https://v3-cinemeta.strem.io/meta/movie/tt0111161.json', lambda j: j['meta']['name']),
    ]
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6)) as session:
        channels, *results = await asyncio.gather(
            _channels(bot), _check('تلگرام', _ping(bot)), _check('پایگاه داده', _database()),
            _check('تعداد فایل‌های کش', db.count_cache()),
            *(_check(name, _engine(name)) for name in ('ffmpeg', 'yt-dlp', 'tesseract')),
            *(_check(label, _endpoint(session, url, validate)) for label, url, validate in endpoints),
        )
    proc = psutil.Process()
    minutes = int((time.time() - proc.create_time()) / 60)
    memory = proc.memory_info().rss // 2**20
    return bidi_safe(step_card('🧪', 'تست ربات (سلامت کامل)', [
        f'روشن از {minutes} دقیقه پیش · حافظه {memory} مگابایت', *results,
        '<b>دسترسی به کانال‌ها و گروه‌ها</b>', *channels,
    ]))
