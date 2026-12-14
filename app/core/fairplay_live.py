"""
Проверка прямо во время партии: «ушёл из игры — вернулся — сразу сходил».

Так выглядит самый простой чит с одного телефона: игрок сворачивает партию, вбивает позицию
в шахматную программу и возвращается с готовым ходом. Доска сообщает серверу, когда игрок
уходит и возвращается (событие visibilitychange), а сервер сам знает, когда начался ход.

Ход считается «с переключением», если во время своего хода игрок был вне игры не меньше
AWAY_MS и сходил не позже чем через BACK_MS после возвращения.

В партии на деньги (или в турнире):
• после первого такого хода игрок видит предупреждение — честный игрок перестанет отвлекаться,
  а читер знает, что его видят;
• после ADMIN_AFTER таких ходов админ получает сообщение со ссылкой, чтобы посмотреть партию вживую.

После партии разбор Stockfish проверяет, были ли эти ходы лучшими ходами движка
(anticheat_rules.switch_metrics) — это уже признак для очков подозрения и проверки выплаты.

Ограничение: второй телефон или компьютер рядом так не поймать — игра при этом не сворачивается.
"""
import json
import time
from typing import Optional

AWAY_MS = 3000
BACK_MS = 3000
ADMIN_AFTER = 3

NOTICE = ("Вы выходили из игры во время своего хода. В партиях на деньги такие ходы "
          "отдельно проверяются Stockfish — если это была подсказка, выигрыш не будет выплачен.")


def init(match) -> None:
    if not hasattr(match, "away_turn_ms"):
        match.away_turn_ms = {"w": 0.0, "b": 0.0}
        match.back_at = {"w": 0.0, "b": 0.0}
        match.switch_moves = {"w": 0, "b": 0}
        match.fp_warned = set()
        match.fp_admin_told = False
        match.fp_money = None


def on_focus(match, color: str, blur_ts: float, now: Optional[float] = None) -> None:
    """Игрок вернулся. Время вне игры засчитываем, только если сейчас его ход (и только с начала хода)."""
    init(match)
    now = now or time.time()
    if match.turn != color or not blur_ts:
        return
    start = max(blur_ts, match.turn_started_at or blur_ts)
    if now > start:
        match.away_turn_ms[color] += (now - start) * 1000
        match.back_at[color] = now


def on_move(match, color: str, now: Optional[float] = None):
    """Ход сделан: (away_ms, back_ms, switch). back_ms — сколько прошло от возвращения до хода."""
    init(match)
    now = now or time.time()
    away = int(match.away_turn_ms[color])
    back = int((now - match.back_at[color]) * 1000) if away and match.back_at[color] else None
    match.away_turn_ms[color], match.back_at[color] = 0.0, 0.0
    switch = away >= AWAY_MS and back is not None and back <= BACK_MS
    if switch:
        match.switch_moves[color] += 1
    return away or None, back, switch


async def _money(match) -> bool:
    if match.fp_money is None:
        from app.core.database import db_connect, db_release
        conn = await db_connect()
        try:
            r = await conn.fetchrow("SELECT stake_cents, tournament_id FROM games WHERE match_id = $1", match.id)
        finally:
            await db_release(conn)
        match.fp_money = bool(r and (int(r["stake_cents"] or 0) > 0 or r["tournament_id"]))
    return match.fp_money


async def on_switch(match, color: str, uid: str, ws) -> None:
    """Ход с переключением в партии на деньги: предупреждение игроку, после нескольких — админу."""
    try:
        if getattr(match, "is_bot_game", False) or not await _money(match):
            return
        if color not in match.fp_warned:
            match.fp_warned.add(color)
            try:
                await ws.send_text(json.dumps({"type": "fairplay_notice", "text": NOTICE}))
            except Exception:
                pass
        n = match.switch_moves[color]
        if n >= ADMIN_AFTER and not match.fp_admin_told:
            match.fp_admin_told = True
            await _tell_admin(match, uid, n)
    except Exception as e:
        print(f"[FairplayLive] {match.id}: {e}")


async def _tell_admin(match, uid: str, n: int) -> None:
    from html import escape
    from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
    from app.core.config import ADMIN_TG_ID
    from app.core.database import db_connect, db_release
    from app.handlers.bot_handlers import game_link
    from app.instances import bot
    if not ADMIN_TG_ID:
        return
    conn = await db_connect()
    try:
        name = await conn.fetchval("SELECT username FROM users WHERE tg_id = $1", str(uid))
        g = await conn.fetchrow("SELECT stake_cents, tournament_id FROM games WHERE match_id = $1", match.id)
    finally:
        await db_release(conn)
    what = f"на ${int(g['stake_cents'] or 0) / 100:.2f}" if g and int(g["stake_cents"] or 0) else "турнирная"
    await bot.send_message(
        int(ADMIN_TG_ID),
        f"👁 <b>Сейчас идёт партия {what}</b>\n\nИгрок {escape(str(name or uid))} (<code>{uid}</code>) уже {n} раза "
        f"выходил из игры во время своего хода и делал ход сразу после возвращения — так выглядит подсказка "
        f"из шахматной программы на том же телефоне.\n\nВыигрыш в любом случае не будет выплачен без разбора "
        f"Stockfish. Можно посмотреть партию вживую:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="👁 Смотреть партию", url=game_link(match.id))]]))
