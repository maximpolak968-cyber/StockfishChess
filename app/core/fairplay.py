"""
Публичная статистика честной игры: сколько аккаунтов заблокировано за читы и сколько денег
возвращено игрокам. Видна всем в профиле; раз в неделю — пост в канал (если задан FAIRPLAY_CHANNEL).

Имена наказанных в статистике не публикуются — только числа. Отметка «наказан за читы»
видна соперникам этого игрока в их собственном списке партий.
"""
import asyncio
import datetime
import os
from typing import Dict

from app.core.database import db_connect, db_release
from app.core.config import COMMISSION_BPS
from app.core import terms

CHANNEL = os.getenv("FAIRPLAY_CHANNEL", "").strip()     # @имя_канала или -100…; бот должен быть админом канала
POST_WEEKDAY = int(os.getenv("FAIRPLAY_POST_WEEKDAY", "0"))   # 0 — понедельник
POST_HOUR_UTC = int(os.getenv("FAIRPLAY_POST_HOUR_UTC", "9"))


async def stats(days: int = 7) -> Dict:
    conn = await db_connect()
    try:
        def q(window):
            return conn.fetchrow(
                f"""SELECT
                      (SELECT COUNT(*) FROM users WHERE ban_reason = 'cheat' {"AND banned_at > NOW() - make_interval(days => $1)" if window else ""}) AS banned,
                      (SELECT COALESCE(SUM(amount_cents), 0) FROM wallet_tx WHERE kind = 'stake_refund' AND status = 'completed'
                         {"AND created_at > NOW() - make_interval(days => $1)" if window else ""}) AS refunded,
                      (SELECT COUNT(DISTINCT tg_id) FROM wallet_tx WHERE kind = 'stake_refund' AND status = 'completed'
                         {"AND created_at > NOW() - make_interval(days => $1)" if window else ""}) AS players""",
                *((days,) if window else ()))
        w, a = await q(True), await q(False)
        checked = await conn.fetchval(
            """SELECT COUNT(*) FROM games WHERE stake_cents > 0 AND result IN ('white','black','draw')
               AND COALESCE(ts_end, ts_start) > NOW() - make_interval(days => $1)""", days)
    finally:
        await db_release(conn)
    pack = lambda r: {"banned": int(r["banned"] or 0), "refunded_cents": int(r["refunded"] or 0), "players": int(r["players"] or 0)}
    return {"ok": True, "days": days, "week": pack(w), "all": pack(a), "money_games": int(checked or 0)}


def _plural(n: int, one: str, few: str, many: str) -> str:
    n10, n100 = n % 10, n % 100
    return one if n10 == 1 and n100 != 11 else few if 2 <= n10 <= 4 and not 12 <= n100 <= 14 else many


def post_text(s: Dict) -> str:
    w, a = s["week"], s["all"]
    if w["banned"] or w["refunded_cents"]:
        head = (f"🛡 <b>Честная игра за неделю</b>\n\n"
                f"🚫 Заблокировано за читы: <b>{w['banned']}</b> {_plural(w['banned'], 'аккаунт', 'аккаунта', 'аккаунтов')}\n"
                f"↩️ Возвращено игрокам: <b>${w['refunded_cents'] / 100:.2f}</b>"
                + (f" ({w['players']} {_plural(w['players'], 'игроку', 'игрокам', 'игрокам')})" if w["players"] else ""))
    else:
        head = "🛡 <b>Честная игра за неделю</b>\n\n✅ Нарушителей не найдено — все партии на деньги прошли проверку."
    tail = (f"\n\n♟ Проверено партий на деньги: {s['money_games']}"
            f"\nВсего с запуска: заблокировано {a['banned']}, возвращено ${a['refunded_cents'] / 100:.2f}."
            "\n\nКаждую партию на деньги проверяет движок. Читер теряет баланс и аккаунт навсегда, "
            "а его соперники получают свои ставки назад.")
    return head + tail


async def post_now() -> Dict:
    if not CHANNEL:
        return {"ok": False, "error": "no_channel"}
    from app.instances import bot
    text = post_text(await stats(7))
    try:
        await bot.send_message(CHANNEL, text, parse_mode="HTML", disable_web_page_preview=True)
    except Exception as e:
        print(f"[FairPlay] Пост в {CHANNEL} не отправлен: {e}")
        return {"ok": False, "error": "send_failed", "detail": str(e)[:200]}
    return {"ok": True}


async def loop():
    """Раз в неделю (по умолчанию понедельник 9:00 UTC) — пост в канал. Неделя отмечается, чтобы не повторять."""
    from app.core import trust
    await asyncio.sleep(30)
    while True:
        try:
            now = datetime.datetime.now(datetime.timezone.utc)
            week = now.strftime("%G-W%V")
            if CHANNEL and now.weekday() == POST_WEEKDAY and now.hour >= POST_HOUR_UTC:
                conn = await db_connect()
                try:
                    last = await trust.get_setting(conn, "fairplay_last_post")
                finally:
                    await db_release(conn)
                if last != week:
                    await trust.set_setting("fairplay_last_post", week)   # сначала отметка: лучше пропустить, чем отправить дважды
                    await post_now()
        except Exception as e:
            print(f"[FairPlay] Ошибка недельного поста: {e}")
        await asyncio.sleep(600)


# ---------------------------------------------------------------- согласие с правилами перед первой игрой на деньги
# Игрок подтверждает, что ему есть 18, что принимает условия (app/core/terms.py) и будет играть честно.
# Без этого сервер не пускает ни к каким деньгам: пополнение, поиск, вызов другу и его приём, реванш
# со ставкой, турнир со взносом. Вывод не закрываем никогда. Новая версия условий — подтверждение заново.

ACK_ERROR = "fairplay_ack_required"

RULES_BOT = (
    "🛡 <b>Перед первой игрой на деньги</b>\n\n"
    "Играйте только сами. Запрещено:\n"
    "• шахматные движки и подсказки в любом виде;\n"
    "• помощь другого человека во время партии;\n"
    "• второй аккаунт и договорные партии.\n\n"
    "Каждую партию на деньги проверяют движок и античит. Выигрыш может задержаться на проверку.\n\n"
    "Если поймаем: <b>бан навсегда</b>, выигрыши вернутся соперникам, баланс изымается.\n"
    f"Комиссия приложения — {COMMISSION_BPS / 100:g}% банка партии.\n\n"
    f"Нажимая кнопку, вы подтверждаете, что вам есть {terms.MIN_AGE} лет, и принимаете "
    f"<a href=\"{terms.url()}\">условия игры</a>.")


async def acked(uid: str, conn=None) -> bool:
    own = conn is None
    if own:
        conn = await db_connect()
    try:
        return bool(await conn.fetchval(
            "SELECT fairplay_ack_at IS NOT NULL AND terms_version >= $2 FROM users WHERE tg_id = $1", str(uid), terms.VERSION))
    finally:
        if own:
            await db_release(conn)


async def ack(uid: str) -> dict:
    conn = await db_connect()
    try:
        await conn.execute(
            "UPDATE users SET fairplay_ack_at = COALESCE(fairplay_ack_at, NOW()), terms_version = $2, terms_ack_at = NOW() "
            "WHERE tg_id = $1 AND (terms_version < $2 OR fairplay_ack_at IS NULL)", str(uid), terms.VERSION)
    finally:
        await db_release(conn)
    return {"ok": True}


def ack_keyboard(callback: str = "fp_ack"):
    from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=f"✅ Мне есть {terms.MIN_AGE}, принимаю условия", callback_data=callback)]])
