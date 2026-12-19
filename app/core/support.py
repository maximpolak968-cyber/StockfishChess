"""
Поддержка: обращения игроков с перепиской.

Игрок пишет из приложения (меню → «Поддержка») или командой /support в чате — всё попадает в одно место.
Админу приходит сообщение в чат с ботом, отвечает он там же или в приложении («Админ» → «Вопросы»).
Ответ игрок видит в приложении и получает сообщением от бота. Жалобы на соперника — отдельно, reports.py.

Статусы: open — ждёт ответа админа, answered — админ ответил, closed — закрыто.
"""
from html import escape
from typing import Optional

from app.core.config import ADMIN_TG_ID
from app.core.database import db_connect, db_release

TOPICS = {"money": "Деньги и выплаты", "game": "Вопрос по партии", "account": "Блокировка или аккаунт", "bug": "Ошибка в приложении", "other": "Другое"}
MAX_TEXT = 1500
NEW_PER_DAY = 5
MESSAGES_PER_DAY = 30


async def ensure_schema(conn):
    await conn.execute("""CREATE TABLE IF NOT EXISTS support_tickets (
        id SERIAL PRIMARY KEY, tg_id TEXT NOT NULL, topic TEXT NOT NULL, match_id TEXT, status TEXT NOT NULL DEFAULT 'open',
        unread BOOLEAN NOT NULL DEFAULT FALSE, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
    await conn.execute("""CREATE TABLE IF NOT EXISTS support_messages (
        id SERIAL PRIMARY KEY, ticket_id INTEGER NOT NULL REFERENCES support_tickets(id) ON DELETE CASCADE,
        from_admin BOOLEAN NOT NULL, text TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_support_tickets_user ON support_tickets(tg_id, updated_at)")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_support_tickets_open ON support_tickets(updated_at) WHERE status = 'open'")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_support_messages_ticket ON support_messages(ticket_id, id)")


def _clean(text) -> str:
    return (text or "").replace("\x00", "").strip()[:MAX_TEXT]


async def _limit(conn, uid: str) -> bool:
    """True — за сутки написано слишком много. Блокировка: параллельные запросы не обойдут счётчик."""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"support:{uid}")
    return await conn.fetchval(
        """SELECT COUNT(*) FROM support_messages m JOIN support_tickets t ON t.id = m.ticket_id
           WHERE t.tg_id = $1 AND NOT m.from_admin AND m.created_at > NOW() - INTERVAL '24 hours'""", uid) >= MESSAGES_PER_DAY


async def create(uid: str, topic: str, text: str, match_id: str = "") -> dict:
    text, match_id = _clean(text), (match_id or "").strip()
    if topic not in TOPICS:
        return {"ok": False, "error": "bad_topic"}
    if len(text) < 3:
        return {"ok": False, "error": "need_text"}
    conn = await db_connect()
    try:
        async with conn.transaction():
            if await _limit(conn, uid) or await conn.fetchval(
                    "SELECT COUNT(*) FROM support_tickets WHERE tg_id = $1 AND created_at > NOW() - INTERVAL '24 hours'", uid) >= NEW_PER_DAY:
                return {"ok": False, "error": "support_limit"}
            if match_id and not await conn.fetchval("SELECT 1 FROM games WHERE match_id = $1 AND $2 IN (white_tg_id, black_tg_id)", match_id, uid):
                return {"ok": False, "error": "not_your_game"}
            tid = await conn.fetchval("INSERT INTO support_tickets (tg_id, topic, match_id) VALUES ($1, $2, $3) RETURNING id", uid, topic, match_id or None)
            await conn.execute("INSERT INTO support_messages (ticket_id, from_admin, text) VALUES ($1, FALSE, $2)", tid, text)
    finally:
        await db_release(conn)
    await _tell_admin(tid, text, True)
    return {"ok": True, "id": tid}


async def write(uid: str, tid: int, text: str) -> dict:
    """Игрок дописывает в своё обращение. Закрытое открывается снова."""
    text = _clean(text)
    if not text:
        return {"ok": False, "error": "need_text"}
    conn = await db_connect()
    try:
        async with conn.transaction():
            if not await conn.fetchval("SELECT 1 FROM support_tickets WHERE id = $1 AND tg_id = $2", tid, uid):
                return {"ok": False, "error": "not_found"}
            if await _limit(conn, uid):
                return {"ok": False, "error": "support_limit"}
            await conn.execute("INSERT INTO support_messages (ticket_id, from_admin, text) VALUES ($1, FALSE, $2)", tid, text)
            await conn.execute("UPDATE support_tickets SET status = 'open', unread = FALSE, updated_at = NOW() WHERE id = $1", tid)
    finally:
        await db_release(conn)
    await _tell_admin(tid, text, False)
    return {"ok": True}


async def reply(tid: int, text: str, close: bool = False) -> dict:
    """Ответ админа. Пустой текст вместе с close — просто закрыть."""
    text = _clean(text)
    if not text and not close:
        return {"ok": False, "error": "need_text"}
    conn = await db_connect()
    try:
        async with conn.transaction():
            t = await conn.fetchrow("SELECT tg_id, unread FROM support_tickets WHERE id = $1 FOR UPDATE", tid)
            if not t:
                return {"ok": False, "error": "not_found"}
            if text:
                await conn.execute("INSERT INTO support_messages (ticket_id, from_admin, text) VALUES ($1, TRUE, $2)", tid, text)
            await conn.execute("UPDATE support_tickets SET status = $2, unread = $3, updated_at = NOW() WHERE id = $1",
                               tid, "closed" if close else "answered", bool(text) or t["unread"])
    finally:
        await db_release(conn)
    sent = True
    if text:
        from aiogram.types import InlineKeyboardMarkup
        from app.core.keyboard_policy import app_url, open_button
        from app.instances import bot
        try:
            await bot.send_message(int(t["tg_id"]), f"💬 <b>Ответ поддержки</b> · обращение #{tid}\n\n{escape(text)}", parse_mode="HTML",
                                   reply_markup=InlineKeyboardMarkup(inline_keyboard=[[open_button("Открыть переписку", app_url(f"support-{tid}"))]]))
        except Exception as e:
            sent = False               # бот заблокирован: ответ всё равно ждёт игрока в приложении
            print(f"[Support] Ответ #{tid} не дошёл в чат: {e}")
    return {"ok": True, "sent": sent, "user_id": t["tg_id"]}


async def _tell_admin(tid: int, text: str, new: bool) -> None:
    if not ADMIN_TG_ID:
        return
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    from app.core.keyboard_policy import app_url, open_button
    from app.instances import bot
    conn = await db_connect()
    try:
        t = await conn.fetchrow("SELECT t.*, u.username, u.elo FROM support_tickets t LEFT JOIN users u ON u.tg_id = t.tg_id WHERE t.id = $1", tid)
    finally:
        await db_release(conn)
    msg = (f"💬 <b>{'Новое обращение' if new else 'Дополнение к обращению'} #{tid}</b>\n{TOPICS.get(t['topic'], '')}\n\n"
           f"От: {escape(str(t['username'] or t['tg_id']))} ({t['elo'] or '—'} ELO)\nID: <code>{escape(t['tg_id'])}</code>"
           + (f"\nПартия: <code>{escape(t['match_id'])}</code>" if t["match_id"] else "") + f"\n\n{escape(text)}")
    try:
        await bot.send_message(int(ADMIN_TG_ID), msg, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✍️ Ответить здесь", callback_data=f"support_reply_t{tid}")],
            [open_button("👑 Открыть в приложении", app_url("admin-support"))]]))
    except Exception as e:
        print(f"[Support] Не удалось уведомить админа об обращении #{tid}: {e}")


# ---------------------------------------------------------------- списки

def _row(r) -> dict:
    return {"id": r["id"], "topic": TOPICS.get(r["topic"], r["topic"]), "match_id": r["match_id"], "status": r["status"], "unread": r["unread"],
            "last": (r["last"] or "")[:120], "at": r["updated_at"].isoformat()}


_LAST = "(SELECT text FROM support_messages m WHERE m.ticket_id = t.id ORDER BY m.id DESC LIMIT 1) AS last"


async def mine(uid: str) -> dict:
    """Свои обращения и свои жалобы с итогом — всё на одном экране."""
    from app.core.reports import REASONS
    conn = await db_connect()
    try:
        ts = await conn.fetch(f"SELECT t.*, {_LAST} FROM support_tickets t WHERE t.tg_id = $1 ORDER BY t.updated_at DESC LIMIT 20", uid)
        rs = await conn.fetch(
            """SELECT r.id, r.match_id, r.reason, r.status, r.resolution, r.created_at, u.username FROM reports r
               LEFT JOIN users u ON u.tg_id = r.accused_tg_id WHERE r.reporter_tg_id = $1 ORDER BY r.created_at DESC LIMIT 10""", uid)
    finally:
        await db_release(conn)
    return {"ok": True, "topics": TOPICS, "tickets": [_row(t) for t in ts],
            "reports": [{"id": r["id"], "match_id": r["match_id"], "reason": REASONS.get(r["reason"], r["reason"]), "status": r["status"],
                         "resolution": r["resolution"], "opponent": r["username"] or "Игрок", "at": r["created_at"].isoformat()} for r in rs]}


async def thread(tid: int, uid: Optional[str] = None) -> dict:
    """Переписка. uid — смотрит игрок (только своё, новое отмечается прочитанным), None — админ."""
    conn = await db_connect()
    try:
        t = await conn.fetchrow(
            f"SELECT t.*, {_LAST}, u.username FROM support_tickets t LEFT JOIN users u ON u.tg_id = t.tg_id WHERE t.id = $1 AND ($2::text IS NULL OR t.tg_id = $2)", tid, uid)
        if not t:
            return {"ok": False, "error": "not_found"}
        ms = await conn.fetch("SELECT from_admin, text, created_at FROM (SELECT * FROM support_messages WHERE ticket_id = $1 ORDER BY id DESC LIMIT 100) x ORDER BY id", tid)
        if uid and t["unread"]:
            await conn.execute("UPDATE support_tickets SET unread = FALSE WHERE id = $1", tid)
    finally:
        await db_release(conn)
    out = {"ok": True, **_row(t), "messages": [{"admin": m["from_admin"], "text": m["text"], "at": m["created_at"].isoformat()} for m in ms]}
    if uid is None:
        out.update(user_id=t["tg_id"], user=t["username"] or f"ID {t['tg_id']}")
    return out


async def admin_list(status: str = "open") -> dict:
    conn = await db_connect()
    try:
        rows = await conn.fetch(
            f"""SELECT t.*, {_LAST}, u.username, u.is_banned FROM support_tickets t LEFT JOIN users u ON u.tg_id = t.tg_id
                WHERE ($1 = 'all' OR t.status = $1) ORDER BY (t.status = 'open') DESC, t.updated_at DESC LIMIT 50""", status)
    finally:
        await db_release(conn)
    return {"ok": True, "items": [{**_row(r), "user_id": r["tg_id"], "user": r["username"] or f"ID {r['tg_id']}", "banned": r["is_banned"] == 1} for r in rows]}


async def unread(uid: str) -> int:
    conn = await db_connect()
    try:
        return int(await conn.fetchval("SELECT COUNT(*) FROM support_tickets WHERE tg_id = $1 AND unread", uid) or 0)
    finally:
        await db_release(conn)
