"""
Жалобы игроков на партию.

Игрок выбирает свою недавнюю партию, причину и пишет пару слов; админ получает уведомление
и разбирает жалобу в Mini App (раздел «Админ» → «Жалобы»). Перенесено из /report старой версии,
но жалобы теперь хранятся в базе, а не только уходят сообщением админу.

Функции возвращают {"ok": True, ...} или {"ok": False, "error": код}.
"""
from typing import Optional

from app.core.database import db_connect, db_release
from app.core.config import ADMIN_TG_ID

REASONS = {
    "engine": "Подсказки движка",
    "stalling": "Затягивание или уход из партии",
    "abuse": "Оскорбления",
    "bug": "Ошибка игры",
    "other": "Другое",
}
MAX_DETAILS = 500
MAX_PER_DAY = 5
RECENT_GAMES = 10


def _iso(ts) -> Optional[str]:
    return ts.isoformat() if ts else None


async def recent_games(uid: str, limit: int = RECENT_GAMES) -> dict:
    """Последние завершённые партии игрока с живым соперником — для выбора в жалобе."""
    conn = await db_connect()
    try:
        rows = await conn.fetch(
            """SELECT g.match_id, g.white_tg_id, g.black_tg_id, g.result, g.base_sec, g.inc_sec, g.stake_cents,
                      COALESCE(g.ts_end, g.ts_start) AS at,
                      CASE WHEN g.white_tg_id = $1 THEN ub.username ELSE uw.username END AS opp_name,
                      CASE WHEN g.white_tg_id = $1 THEN g.black_tg_id ELSE g.white_tg_id END AS opp_id,
                      EXISTS(SELECT 1 FROM reports r WHERE r.reporter_tg_id = $1 AND r.match_id = g.match_id) AS reported,
                      (CASE WHEN g.white_tg_id = $1 THEN ub.ban_reason ELSE uw.ban_reason END) = 'cheat' AS opp_cheat
               FROM games g
               LEFT JOIN users uw ON uw.tg_id = g.white_tg_id
               LEFT JOIN users ub ON ub.tg_id = g.black_tg_id
               WHERE (g.white_tg_id = $1 OR g.black_tg_id = $1)
                 AND g.result IS NOT NULL AND COALESCE(g.is_bot_game, FALSE) = FALSE
                 AND g.white_tg_id IS NOT NULL AND g.black_tg_id IS NOT NULL
               ORDER BY COALESCE(g.ts_end, g.ts_start) DESC LIMIT $2""",
            uid, limit)
    finally:
        await db_release(conn)
    items = []
    for r in rows:
        white = r["white_tg_id"] == uid
        res = r["result"]
        outcome = ("win" if (res == "white") == white else "loss") if res in ("white", "black") else (
            "draw" if res == "draw" else "aborted")
        items.append({
            "match_id": r["match_id"], "opponent": r["opp_name"] or f"ID {r['opp_id']}", "opponent_id": r["opp_id"],
            "outcome": outcome, "tc": f"{(r['base_sec'] or 0) // 60}+{r['inc_sec'] or 0}",
            "stake_cents": int(r["stake_cents"] or 0), "at": _iso(r["at"]), "reported": bool(r["reported"]),
            "opponent_cheat": bool(r.get("opp_cheat")),   # соперник наказан за читы
        })
    return {"ok": True, "items": items, "reasons": REASONS}


async def create_report(uid: str, match_id: str, reason: str, details: str = "") -> dict:
    match_id = (match_id or "").strip()
    details = (details or "").strip()[:MAX_DETAILS]
    if reason not in REASONS:
        return {"ok": False, "error": "bad_reason"}
    if reason == "other" and not details:
        return {"ok": False, "error": "need_details"}
    conn = await db_connect()
    try:
        g = await conn.fetchrow(
            "SELECT white_tg_id, black_tg_id, result, COALESCE(is_bot_game, FALSE) AS bot FROM games WHERE match_id = $1",
            match_id)
        if not g:
            return {"ok": False, "error": "not_found"}
        if uid not in (g["white_tg_id"], g["black_tg_id"]):
            return {"ok": False, "error": "not_your_game"}
        if g["bot"]:
            return {"ok": False, "error": "bot_game"}
        today = await conn.fetchval(
            "SELECT COUNT(*) FROM reports WHERE reporter_tg_id = $1 AND created_at > NOW() - INTERVAL '24 hours'", uid)
        if today >= MAX_PER_DAY:
            return {"ok": False, "error": "too_many_reports"}
        accused = g["black_tg_id"] if g["white_tg_id"] == uid else g["white_tg_id"]
        rid = await conn.fetchval(
            """INSERT INTO reports (reporter_tg_id, accused_tg_id, match_id, reason, details)
               VALUES ($1, $2, $3, $4, $5) ON CONFLICT (reporter_tg_id, match_id) DO NOTHING RETURNING id""",
            uid, accused, match_id, reason, details or None)
        if rid is None:
            return {"ok": False, "error": "already_reported"}
        names = await conn.fetch("SELECT tg_id, username FROM users WHERE tg_id = ANY($1::text[])", [uid, accused])
    finally:
        await db_release(conn)
    nm = {r["tg_id"]: r["username"] for r in names}
    await _notify_admin(rid, nm.get(uid) or uid, nm.get(accused) or accused, match_id, reason, details)
    return {"ok": True, "id": rid}


async def _notify_admin(rid, reporter, accused, match_id, reason, details):
    if not ADMIN_TG_ID:
        return
    from html import escape
    from aiogram.types import InlineKeyboardMarkup
    from app.core.keyboard_policy import open_button, app_url
    from app.instances import bot
    text = (f"🚨 <b>Жалоба #{rid}</b>\n\n"
            f"От: {escape(str(reporter))}\nНа: {escape(str(accused))}\n"
            f"Партия: <code>{escape(match_id)}</code>\nПричина: {REASONS[reason]}"
            + (f"\n\n{escape(details)}" if details else ""))
    try:
        await bot.send_message(int(ADMIN_TG_ID), text, reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[open_button("👑 Разобрать в приложении", app_url("admin-reports"))]]))
    except Exception as e:
        print(f"[Reports] Не удалось уведомить админа о жалобе #{rid}: {e}")


# ---------------------------------------------------------------- админ

async def list_reports(status: str = "open", limit: int = 50) -> dict:
    conn = await db_connect()
    try:
        rows = await conn.fetch(
            """SELECT r.*, ur.username AS reporter_name, ua.username AS accused_name,
                      ua.suspicion_score AS accused_suspicion, ua.is_banned AS accused_banned,
                      (SELECT COUNT(*) FROM reports r2 WHERE r2.accused_tg_id = r.accused_tg_id) AS accused_reports,
                      q.status AS analysis, q.white_cpl, q.black_cpl, g.white_tg_id
               FROM reports r
               LEFT JOIN users ur ON ur.tg_id = r.reporter_tg_id
               LEFT JOIN users ua ON ua.tg_id = r.accused_tg_id
               LEFT JOIN games g ON g.match_id = r.match_id
               LEFT JOIN analysis_queue q ON q.match_id = r.match_id
               WHERE ($1 = 'all' OR r.status = $1)
               ORDER BY r.created_at DESC LIMIT $2""",
            status, limit)
    finally:
        await db_release(conn)
    items = []
    for r in rows:
        cpl = r["white_cpl"] if r["white_tg_id"] == r["accused_tg_id"] else r["black_cpl"]
        items.append({
            "id": r["id"], "status": r["status"], "match_id": r["match_id"],
            "reason": r["reason"], "reason_text": REASONS.get(r["reason"], r["reason"]), "details": r["details"],
            "reporter_id": r["reporter_tg_id"], "reporter": r["reporter_name"] or f"ID {r['reporter_tg_id']}",
            "accused_id": r["accused_tg_id"], "accused": r["accused_name"] or f"ID {r['accused_tg_id']}",
            "accused_suspicion": int(r["accused_suspicion"] or 0), "accused_banned": int(r["accused_banned"] or 0) == 1,
            "accused_reports": int(r["accused_reports"] or 0),
            "analysis": r["analysis"], "accused_cpl": round(float(cpl), 1) if cpl is not None else None,
            "resolution": r["resolution"], "at": _iso(r["created_at"]), "resolved_at": _iso(r["resolved_at"]),
        })
    return {"ok": True, "items": items}


async def resolve_report(rid: int, action: str, admin_id: str, note: str = "") -> dict:
    """action: 'confirmed' — нарушение подтверждено, 'dismissed' — жалоба отклонена."""
    if action not in ("confirmed", "dismissed"):
        return {"ok": False, "error": "bad_action"}
    note = (note or "").strip()[:MAX_DETAILS]
    conn = await db_connect()
    try:
        r = await conn.fetchrow(
            """UPDATE reports SET status = $1, resolution = $2, resolved_by = $3, resolved_at = NOW()
               WHERE id = $4 AND status = 'open' RETURNING reporter_tg_id, match_id""",
            action, note or None, str(admin_id), rid)
        if not r:
            exists = await conn.fetchval("SELECT status FROM reports WHERE id = $1", rid)
            return {"ok": False, "error": "not_pending" if exists else "not_found"}
    finally:
        await db_release(conn)
    from app.core.admin_ops import _notify
    verdict = "нарушение подтверждено, приняты меры" if action == "confirmed" else "нарушений не найдено"
    await _notify(r["reporter_tg_id"], f"📋 Ваша жалоба на партию {r['match_id']} рассмотрена: {verdict}."
                  + (f"\n{note}" if note else "") + "\nСпасибо, что помогаете держать игру честной.")
    return {"ok": True}


async def open_count() -> int:
    conn = await db_connect()
    try:
        return int(await conn.fetchval("SELECT COUNT(*) FROM reports WHERE status = 'open'") or 0)
    finally:
        await db_release(conn)
