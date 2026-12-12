"""
Доверие к игроку: галочки, лимиты денег, отыгрыш, предохранитель кассы.

Галочки
• ✔ «Подтверждён» (verified) — выдаётся сама, когда: номер телефона подтверждён через Telegram
  (один номер — один аккаунт), 10+ партий с людьми, аккаунту 3+ дня, счёт подозрений < 25, нет бана.
  Снимается сама при бане или подозрениях.
• ⭐ «Проверен администрацией» (admin) — выдаёт админ вручную.

Лимиты (TIERS) — всё автоматически, без участия админа:
сверх суточного лимита сервер просто отказывает до следующего дня.

Отыгрыш x1: пополнение добавляет сумму в wager_left; каждая сыгранная ставка и турнирный взнос её
уменьшают. Вывести можно balance − wager_left: выигрыши — сразу, внесённое — после отыгрыша.

На ручную проверку админу уходят только выводы: при подозрениях античита, связанных аккаунтов
(больше половины ставочных партий — с одним соперником), выключенных автовыводах (рубильник)
и при срабатывании предохранителя кассы (за сутки больше 30% кассы или касса пуста).
"""
import hashlib
import hmac
import json
from typing import Dict, Optional

from app.core.database import db_connect, db_release

TIERS = {
    "new": {"name": "Новичок", "deposit_day": 30_000, "stake_max": 2_500, "withdraw_tx": 10_000, "withdraw_day": 15_000},
    "verified": {"name": "Подтверждён", "deposit_day": 200_000, "stake_max": 50_000, "withdraw_tx": 100_000, "withdraw_day": 200_000},
    "admin": {"name": "Золотой уровень", "deposit_day": None, "stake_max": 100_000, "withdraw_tx": 500_000, "withdraw_day": 1_000_000},
}
VERIFY_GAMES = 10
VERIFY_DAYS = 3
SUSPICION_LIMIT = 25
LINKED_MIN_GAMES = 4
LINKED_SHARE = 0.5
KASSA_DAY_SHARE = 0.30
SELF_LIMIT_DELAY_H = 24

GOLD_TOP = 10           # золото автоматически: топ-10 рейтинга…
GOLD_ELO = 2001         # …или 10-й уровень (ELO 2001+)
GOLD_MIN_GAMES = 30     # и не меньше 30 партий (плюс все условия синей галочки)
GOLD_TOP_MIN_ELO = 1531 # в топ-10 золото — только с 8-го уровня (пока игроков мало)


def _admin_ids_sql() -> str:
    from app.core.config import ADMIN_IDS
    ids = ",".join(f"'{x}'" for x in sorted(ADMIN_IDS) if x.isdigit())
    return f"u.tg_id IN ({ids})" if ids else "FALSE"


GAMES_SQL = """(SELECT COUNT(*) FROM games g WHERE (g.white_tg_id = u.tg_id OR g.black_tg_id = u.tg_id)
                 AND g.result IN ('white','black','draw') AND COALESCE(g.is_bot_game, FALSE) = FALSE)"""
_VERIFIED_SQL = f"""u.phone_verified_at IS NOT NULL AND u.created_at < NOW() - INTERVAL '{VERIFY_DAYS} days'
            AND COALESCE(u.suspicion_score, 0) < {SUSPICION_LIMIT} AND {GAMES_SQL} >= {VERIFY_GAMES}"""
_TOP_SQL = f"""(((SELECT COUNT(*) FROM users x WHERE x.elo > u.elo AND COALESCE(x.is_banned, 0) = 0) < {GOLD_TOP}
               AND u.elo >= {GOLD_TOP_MIN_ELO}) OR u.elo >= {GOLD_ELO}) AND (COALESCE(u.placement_left, 0) = 0 OR u.calibrated_once)"""


def badge_sql() -> str:
    """Золотая (admin): владелец и админы, выданная вручную, или лучшие по рейтингу. Синяя (verified) — подтверждённые."""
    return f"""CASE WHEN COALESCE(u.is_banned, 0) = 1 THEN NULL
       WHEN {_admin_ids_sql()} OR u.admin_verified THEN 'admin'
       WHEN {_VERIFIED_SQL} AND {GAMES_SQL} >= {GOLD_MIN_GAMES} AND {_TOP_SQL} THEN 'admin'
       WHEN {_VERIFIED_SQL} THEN 'verified'
  END"""


def phone_hash(phone: str, pepper: str) -> str:
    digits = "".join(ch for ch in str(phone) if ch.isdigit())
    return hmac.new(pepper.encode(), digits.encode(), hashlib.sha256).hexdigest()


async def badges(uids) -> Dict[str, Optional[str]]:
    """Галочки для списка игроков (лобби, рейтинг, турнир, доска)."""
    ids = [str(u) for u in uids if u and str(u) != "BOT"]
    if not ids:
        return {}
    conn = await db_connect()
    try:
        rows = await conn.fetch(f"SELECT u.tg_id, {badge_sql()} AS badge FROM users u WHERE u.tg_id = ANY($1::text[])", ids)
    finally:
        await db_release(conn)
    return {r["tg_id"]: r["badge"] for r in rows}


async def status(uid: str, conn=None) -> dict:
    """Уровень, галочка, чек-лист верификации, лимиты и сколько можно вывести."""
    own = conn is None
    conn = conn or await db_connect()
    try:
        u = await conn.fetchrow(
            f"""SELECT u.*, {GAMES_SQL} AS games, {badge_sql()} AS badge,
                       EXTRACT(EPOCH FROM (NOW() - u.created_at)) / 86400 AS age_days
                FROM users u WHERE u.tg_id = $1""", uid)
        if not u:
            return {"tier": "new", "badge": None}
        dep_today = await conn.fetchval(
            """SELECT COALESCE(SUM(amount_cents), 0) FROM wallet_tx WHERE tg_id = $1 AND kind = 'deposit'
               AND status IN ('pending', 'completed', 'approved') AND created_at > NOW() - INTERVAL '24 hours'""", uid)
        wd_today = await conn.fetchval(
            """SELECT COALESCE(SUM(amount_cents), 0) FROM wallet_tx WHERE tg_id = $1 AND kind = 'withdraw'
               AND status IN ('pending', 'processing', 'completed', 'approved') AND created_at > NOW() - INTERVAL '24 hours'""", uid)
        await _apply_pending_self_limit(conn, u)
        self_limit = await conn.fetchval("SELECT self_deposit_limit_cents FROM users WHERE tg_id = $1", uid)
    finally:
        if own:
            await db_release(conn)
    badge = u["badge"]
    tier = badge if badge in ("verified", "admin") else "new"
    lim = TIERS[tier]
    balance = int(u["balance_cents"] or 0)
    wager_left = int(u["wager_left_cents"] or 0)
    dep_cap = lim["deposit_day"]
    if self_limit is not None:
        dep_cap = int(self_limit) if dep_cap is None else min(dep_cap, int(self_limit))
    return {
        "tier": tier, "tier_name": lim["name"], "badge": badge,
        "checklist": [
            {"key": "phone", "text": "Номер телефона подтверждён", "done": u["phone_verified_at"] is not None},
            {"key": "games", "text": f"Сыграно {VERIFY_GAMES} партий с людьми", "done": int(u["games"]) >= VERIFY_GAMES,
             "progress": f"{min(int(u['games']), VERIFY_GAMES)}/{VERIFY_GAMES}"},
            {"key": "age", "text": f"Аккаунту {VERIFY_DAYS} дня", "done": float(u["age_days"] or 0) >= VERIFY_DAYS},
            {"key": "fair", "text": "Честная игра без подозрений", "done": int(u["suspicion_score"] or 0) < SUSPICION_LIMIT},
            {"key": "gold", "text": f"Для золотой: 10-й уровень или топ-{GOLD_TOP} рейтинга с 8-го уровня, от {GOLD_MIN_GAMES} партий; подтверждается каждый сезон",
             "done": badge == "admin", "optional": True},
        ],
        "limits": {**{k: v for k, v in lim.items() if k != "name"}, "deposit_day_effective": dep_cap},
        "deposit_left_cents": None if dep_cap is None else max(0, dep_cap - int(dep_today)),
        "withdraw_left_cents": max(0, lim["withdraw_day"] - int(wd_today)),
        "withdrawable_cents": max(0, balance - wager_left), "wager_left_cents": wager_left,
        "self_limit_cents": self_limit, "self_limit_next_cents": u["self_limit_next_cents"],
        "self_limit_next_at": u["self_limit_next_at"].isoformat() if u["self_limit_next_at"] else None,
        "phone_verified": u["phone_verified_at"] is not None,
    }


async def _apply_pending_self_limit(conn, u):
    if u["self_limit_next_at"] is not None and await conn.fetchval("SELECT $1 <= NOW()", u["self_limit_next_at"]):
        await conn.execute(
            "UPDATE users SET self_deposit_limit_cents = self_limit_next_cents, self_limit_next_cents = NULL, self_limit_next_at = NULL "
            "WHERE tg_id = $1", u["tg_id"])


async def set_self_limit(uid: str, cents: Optional[int]) -> dict:
    """Самоограничение пополнений в сутки. Ужесточить — сразу, ослабить или снять — через сутки."""
    if cents is not None and int(cents) < 0:
        return {"ok": False, "error": "bad_amount"}
    conn = await db_connect()
    try:
        cur = await conn.fetchval("SELECT self_deposit_limit_cents FROM users WHERE tg_id = $1", uid)
        stricter = cents is not None and (cur is None or int(cents) <= int(cur))
        if stricter:
            await conn.execute("UPDATE users SET self_deposit_limit_cents = $1, self_limit_next_cents = NULL, self_limit_next_at = NULL "
                               "WHERE tg_id = $2", int(cents), uid)
            return {"ok": True, "applied": "now"}
        await conn.execute(f"UPDATE users SET self_limit_next_cents = $1, self_limit_next_at = NOW() + INTERVAL '{SELF_LIMIT_DELAY_H} hours' "
                           "WHERE tg_id = $2", cents, uid)
        return {"ok": True, "applied": "later"}
    finally:
        await db_release(conn)


# ---------------------------------------------------------------- проверки денег

async def check_deposit(uid: str, cents: int) -> Optional[dict]:
    s = await status(uid)
    left = s["deposit_left_cents"]
    if left is not None and cents > left:
        self_cap = s["self_limit_cents"] is not None and s["limits"]["deposit_day_effective"] == s["self_limit_cents"]
        return {"ok": False, "error": "self_limit" if self_cap else "deposit_day_limit", "left_cents": left}
    return None


async def max_stake(uid: str) -> int:
    return TIERS[(await status(uid))["tier"]]["stake_max"]


async def check_withdraw(uid: str, cents: int) -> Optional[dict]:
    s = await status(uid)
    if cents > s["withdrawable_cents"]:
        return {"ok": False, "error": "wager_required", "withdrawable_cents": s["withdrawable_cents"],
                "wager_left_cents": s["wager_left_cents"]}
    if cents > s["limits"]["withdraw_tx"]:
        return {"ok": False, "error": "withdraw_tx_limit", "max_cents": s["limits"]["withdraw_tx"]}
    if cents > s["withdraw_left_cents"]:
        return {"ok": False, "error": "daily_limit", "left_cents": s["withdraw_left_cents"]}
    return None


async def add_deposit(conn, uid: str, cents: int):
    """Пополнение нужно отыграть (x1)."""
    await conn.execute("UPDATE users SET wager_left_cents = COALESCE(wager_left_cents, 0) + $1 WHERE tg_id = $2", int(cents), uid)


async def add_wagered(conn, uids, cents: int):
    """Сыгранная ставка или турнирный взнос уменьшают остаток отыгрыша."""
    await conn.execute("UPDATE users SET wager_left_cents = GREATEST(0, COALESCE(wager_left_cents, 0) - $1) WHERE tg_id = ANY($2::text[])",
                       int(cents), [str(u) for u in uids if u and str(u) != "BOT"])


async def get_setting(conn, key: str, default=None):
    v = await conn.fetchval("SELECT value FROM app_settings WHERE key = $1", key)
    if v is None:
        return default
    return json.loads(v) if isinstance(v, str) else v


async def set_setting(key: str, value) -> None:
    conn = await db_connect()
    try:
        await conn.execute("""INSERT INTO app_settings (key, value) VALUES ($1, $2::jsonb)
                              ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""", key, json.dumps(value))
    finally:
        await db_release(conn)


async def review_reason(uid: str, cents: int, kassa_cents: Optional[int] = None) -> Optional[str]:
    """Почему вывод нельзя провести автоматически (None — можно)."""
    conn = await db_connect()
    try:
        if await get_setting(conn, "payouts_paused", False):
            return "автовыводы остановлены в админке"
        u = await conn.fetchrow("SELECT is_banned, suspicion_score FROM users WHERE tg_id = $1", uid)
        if not u or int(u["is_banned"] or 0):
            return "аккаунт заблокирован"
        if int(u["suspicion_score"] or 0) >= SUSPICION_LIMIT:
            return f"античит подозревает игрока (счёт {u['suspicion_score']})"
        opps = await conn.fetch(
            """SELECT CASE WHEN white_tg_id = $1 THEN black_tg_id ELSE white_tg_id END AS opp, COUNT(*) AS n
               FROM games WHERE (white_tg_id = $1 OR black_tg_id = $1) AND stake_cents > 0
                 AND result IN ('white','black','draw') AND COALESCE(ts_end, ts_start) > NOW() - INTERVAL '30 days'
               GROUP BY 1""", uid)
        total = sum(int(r["n"]) for r in opps)
        if total >= LINKED_MIN_GAMES and max(int(r["n"]) for r in opps) / total > LINKED_SHARE:
            return "больше половины ставочных партий — с одним и тем же соперником"
        if kassa_cents is not None:
            paid = int(await conn.fetchval(
                """SELECT COALESCE(SUM(amount_cents), 0) FROM wallet_tx WHERE kind = 'withdraw' AND provider IS NOT NULL
                   AND status = 'completed' AND created_at > NOW() - INTERVAL '24 hours'""") or 0)
            if cents > kassa_cents:
                return "в кассе не хватает на выплату"
            if paid + cents > KASSA_DAY_SHARE * (kassa_cents + paid):
                return "за сутки выплачено больше 30% кассы — предохранитель"
    finally:
        await db_release(conn)
    return None


# ---------------------------------------------------------------- верификация

async def verify_phone(uid: str, phone: str) -> dict:
    """Номер пришёл от Telegram (контакт самого игрока). Один номер — один аккаунт."""
    from app.core.config import RECONNECT_SECRET
    h = phone_hash(phone, RECONNECT_SECRET)
    conn = await db_connect()
    try:
        owner = await conn.fetchval("SELECT tg_id FROM users WHERE phone_hash = $1", h)
        if owner and owner != uid:
            return {"ok": False, "error": "phone_taken"}
        await conn.execute("UPDATE users SET phone_hash = $1, phone_verified_at = COALESCE(phone_verified_at, NOW()) WHERE tg_id = $2", h, uid)
    finally:
        await db_release(conn)
    return {"ok": True, "status": await status(uid)}


async def set_admin_verified(uid: str, on: bool) -> dict:
    conn = await db_connect()
    try:
        res = await conn.execute("UPDATE users SET admin_verified = $1 WHERE tg_id = $2", bool(on), uid)
    finally:
        await db_release(conn)
    return {"ok": True} if res.endswith(" 1") else {"ok": False, "error": "user_not_found"}
