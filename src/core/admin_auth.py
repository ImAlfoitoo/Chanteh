"""Owner and sub-admin access with persistent per-user overrides."""
from core import config
from core.config import parse_user_id, valid_user_id
from database import db

_PREFIX = "sub_admin:"


def is_owner(uid: int) -> bool:
    return valid_user_id(uid) and valid_user_id(config.settings.admin_id) and uid == config.settings.admin_id


def _configured() -> tuple[int, ...]:
    return getattr(config.settings, "admin_ids", ())


async def admin_ids() -> tuple[int, ...]:
    owner = config.settings.admin_id
    if not valid_user_id(owner):
        return ()
    active = dict.fromkeys((owner, *(uid for uid in _configured() if valid_user_id(uid))))
    async with db._connect() as conn:
        async with conn.execute(
            "SELECT key, value FROM bot_settings WHERE key GLOB ? ORDER BY key", (_PREFIX + "*",)
        ) as cur:
            rows = await cur.fetchall()
    for key, value in rows:
        uid = parse_user_id(key.removeprefix(_PREFIX))
        if uid is None or uid == owner or key != f"{_PREFIX}{uid}":
            continue
        if value == "1":
            active[uid] = None
        else:
            active.pop(uid, None)
    return tuple(active)


async def is_admin(uid: int) -> bool:
    if not valid_user_id(uid) or not valid_user_id(config.settings.admin_id):
        return False
    if is_owner(uid):
        return True
    async with db._connect() as conn:
        async with conn.execute("SELECT value FROM bot_settings WHERE key=?", (f"{_PREFIX}{uid}",)) as cur:
            row = await cur.fetchone()
    return row[0] == "1" if row else uid in _configured()


async def set_sub_admin(uid: int, enabled: bool) -> bool:
    """Change effective membership atomically. The caller must authorize the actor."""
    if not valid_user_id(config.settings.admin_id) or not valid_user_id(uid) or is_owner(uid):
        return False
    if not isinstance(enabled, bool):
        return False
    key = f"{_PREFIX}{uid}"
    value = "1" if enabled else "0"
    default = "1" if uid in _configured() else "0"
    async with db._connect() as conn:
        cur = await conn.execute(
            """INSERT INTO bot_settings (key, value)
               SELECT ?, ? WHERE COALESCE((SELECT value FROM bot_settings WHERE key=?), ?) <> ?
               ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP""",
            (key, value, key, default, value),
        )
        await conn.commit()
        return cur.rowcount == 1
