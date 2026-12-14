"""
Связанные аккаунты: один человек с несколькими аккаунтами.

Что запоминаем (только HMAC-хэши, сами адреса и номера не хранятся):
• устройство — случайный номер, который Mini App один раз создаёт и хранит в памяти Telegram на телефоне.
  Два аккаунта Telegram на одном телефоне видят один и тот же номер. Это сильная связь.
• сеть — IP-адрес. Слабая связь: у мобильных операторов один адрес на тысячи людей, а дома
  в одной Wi-Fi сидит вся семья. Поэтому сеть сама по себе ничего не запрещает — только
  усиливает другие признаки сговора и видна админу в досье.

Что из этого следует:
• на деньги нельзя играть со своим вторым аккаунтом (тот же телефон) — сервер отказывает;
• выигрыш у аккаунта с того же телефона уходит на ручную проверку;
• читер, заблокированный навсегда, завёл новый аккаунт на том же телефоне — новый аккаунт
  не может играть на деньги, админ получает сообщение. Если это другой человек (общий телефон
  в семье), админ разрешает кнопкой в досье (users.links_cleared).
"""
import hashlib
import hmac
from typing import Dict, List, Optional

from app.core.config import RECONNECT_SECRET
from app.core.database import db_connect, db_release

IP_DAYS = 30
MAX_PER_USER = 30          # больше разных устройств/адресов у одного игрока не храним (старые вытесняются)


def _h(kind: str, value: str) -> str:
    return hmac.new(RECONNECT_SECRET.encode(), f"{kind}:{value}".encode(), hashlib.sha256).hexdigest()[:40]


async def ensure_schema(conn):
    await conn.execute("""CREATE TABLE IF NOT EXISTS device_seen (
        tg_id TEXT NOT NULL, kind TEXT NOT NULL, hash TEXT NOT NULL,
        first_seen TIMESTAMPTZ NOT NULL DEFAULT NOW(), last_seen TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (tg_id, kind, hash))""")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_device_seen_hash ON device_seen(kind, hash)")
    await conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS links_cleared BOOLEAN NOT NULL DEFAULT FALSE")


async def record(uid: str, device_id: Optional[str], ip: Optional[str]) -> None:
    """Игрок открыл приложение: запоминаем устройство и сеть. Новая связь с заблокированным
    за читы аккаунтом — сообщение админу."""
    items = []
    dev = (device_id or "").strip()
    if 16 <= len(dev) <= 64 and all(c.isalnum() or c == "-" for c in dev):
        items.append(("dev", _h("dev", dev)))
    if ip and ip != "unknown":
        items.append(("ip", _h("ip", ip.strip())))
    if not items:
        return
    conn = await db_connect()
    new_dev = False
    try:
        for kind, h in items:
            r = await conn.fetchrow(
                """INSERT INTO device_seen (tg_id, kind, hash) VALUES ($1, $2, $3)
                   ON CONFLICT (tg_id, kind, hash) DO UPDATE SET last_seen = NOW()
                   RETURNING (xmax = 0) AS inserted""", str(uid), kind, h)
            if kind == "dev" and r and r["inserted"]:
                new_dev = True
        await conn.execute(
            """DELETE FROM device_seen WHERE tg_id = $1 AND (kind, hash) IN (
                 SELECT kind, hash FROM device_seen WHERE tg_id = $1 ORDER BY last_seen DESC OFFSET $2)""",
            str(uid), MAX_PER_USER)
        banned = await banned_link(conn, uid) if new_dev else None
    finally:
        await db_release(conn)
    if banned:
        await _tell_admin(uid, banned)


async def linked(conn, uid: str) -> List[Dict]:
    """Аккаунты, связанные с игроком: [{id, name, via: ['dev'|'ip'], banned, ban_reason}]."""
    rows = await conn.fetch(
        f"""SELECT o.tg_id, o.kind, MAX(o.last_seen) AS seen
            FROM device_seen me JOIN device_seen o ON o.kind = me.kind AND o.hash = me.hash AND o.tg_id <> me.tg_id
            WHERE me.tg_id = $1
              AND (me.kind = 'dev' OR (o.last_seen > NOW() - INTERVAL '{IP_DAYS} days' AND me.last_seen > NOW() - INTERVAL '{IP_DAYS} days'))
            GROUP BY o.tg_id, o.kind""", str(uid))
    if not rows:
        return []
    by = {}
    for r in rows:
        by.setdefault(r["tg_id"], set()).add(r["kind"])
    users = {r["tg_id"]: r for r in await conn.fetch(
        "SELECT tg_id, username, is_banned, ban_reason FROM users WHERE tg_id = ANY($1::text[])", list(by))}
    out = []
    for oid, kinds in by.items():
        u = users.get(oid)
        out.append({"id": oid, "name": (u["username"] if u else None) or oid, "via": sorted(kinds),
                    "banned": bool(u and int(u["is_banned"] or 0)), "ban_reason": u["ban_reason"] if u else None})
    out.sort(key=lambda x: ("dev" not in x["via"], not x["banned"], x["name"]))
    return out


async def same_device(conn, a: str, b: str) -> bool:
    return bool(await conn.fetchval(
        """SELECT 1 FROM device_seen x JOIN device_seen y ON y.kind = 'dev' AND y.hash = x.hash
           WHERE x.kind = 'dev' AND x.tg_id = $1 AND y.tg_id = $2 LIMIT 1""", str(a), str(b)))


async def same_network(conn, a: str, b: str) -> bool:
    return bool(await conn.fetchval(
        f"""SELECT 1 FROM device_seen x JOIN device_seen y ON y.kind = 'ip' AND y.hash = x.hash
            WHERE x.kind = 'ip' AND x.tg_id = $1 AND y.tg_id = $2
              AND x.last_seen > NOW() - INTERVAL '{IP_DAYS} days' AND y.last_seen > NOW() - INTERVAL '{IP_DAYS} days' LIMIT 1""",
        str(a), str(b)))


async def banned_link(conn, uid: str) -> Optional[Dict]:
    """Заблокированный за читы аккаунт на том же телефоне (если админ не разрешил этому игроку)."""
    if await conn.fetchval("SELECT links_cleared FROM users WHERE tg_id = $1", str(uid)):
        return None
    r = await conn.fetchrow(
        """SELECT u.tg_id, u.username FROM device_seen x
           JOIN device_seen y ON y.kind = 'dev' AND y.hash = x.hash AND y.tg_id <> x.tg_id
           JOIN users u ON u.tg_id = y.tg_id AND u.is_banned = 1 AND u.ban_reason = 'cheat'
           WHERE x.kind = 'dev' AND x.tg_id = $1 LIMIT 1""", str(uid))
    return {"id": r["tg_id"], "name": r["username"] or r["tg_id"]} if r else None


async def clear(uid: str, admin_id: str) -> Dict:
    conn = await db_connect()
    try:
        await conn.execute("UPDATE users SET links_cleared = TRUE WHERE tg_id = $1", str(uid))
    finally:
        await db_release(conn)
    print(f"[Links] Админ {admin_id} разрешил игру на деньги {uid} (общий телефон с другим человеком)")
    return {"ok": True}


async def _tell_admin(uid: str, banned: Dict):
    try:
        from html import escape
        from app.core.config import ADMIN_TG_ID
        from app.instances import bot
        if not ADMIN_TG_ID:
            return
        conn = await db_connect()
        try:
            name = await conn.fetchval("SELECT username FROM users WHERE tg_id = $1", str(uid))
        finally:
            await db_release(conn)
        await bot.send_message(int(ADMIN_TG_ID),
            f"🔗 <b>Второй аккаунт заблокированного читера?</b>\n\nИгрок {escape(str(name or uid))} (<code>{uid}</code>) "
            f"заходит с того же телефона, что и {escape(str(banned['name']))} (<code>{banned['id']}</code>), "
            f"заблокированный за читы.\n\nИгра на деньги для нового аккаунта закрыта. Если это другой человек "
            f"(общий телефон в семье) — разрешите в досье игрока.", parse_mode="HTML")
    except Exception as e:
        print(f"[Links] Уведомление админу: {e}")


async def money_block(uid: str, conn=None) -> Optional[str]:
    """Почему игроку нельзя играть на деньги из-за связей: 'linked_banned' — или None."""
    own = conn is None
    if own:
        conn = await db_connect()
    try:
        return "linked_banned" if await banned_link(conn, uid) else None
    finally:
        if own:
            await db_release(conn)
