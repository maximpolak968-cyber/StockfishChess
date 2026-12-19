"""
API для Telegram Mini App («Полночь»).

Каждый запрос подписан Telegram: клиент шлёт строку initData в заголовке
X-Telegram-Init-Data, сервер проверяет её HMAC по BOT_TOKEN. Никаких токенов
в ссылках — пользователь определяется только по подписи Telegram.

Вся игровая логика (поиск, подтверждение, вызов другу, кошелёк) переиспользует
те же функции, что и бот, поэтому бот и приложение ведут себя одинаково.
"""
import datetime
import time
from typing import Optional

from aiogram.utils.web_app import safe_parse_webapp_init_data
from fastapi import Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from app.instances import app, bot
from app.core.config import (
    BOT_TOKEN, TIME_CONTROLS, MIN_DEPOSIT_CENTS, MIN_WITHDRAW_CENTS, COMMISSION_BPS,
)
from app.core.database import db_connect, db_release, ensure_user, get_rating
from app.core.wallet import get_balance
from app.core.game_store import load_waiting_pool, save_waiting_pool
from app.game.state import get_rating_pool
from app.handlers import bot_handlers as bh
from app.core import admin_ops, game_file, reports, support, tournaments
from app.core.ml_anticheat import detector as ml_detector

INIT_DATA_MAX_AGE_SEC = 24 * 3600
MIN_STAKE_CENTS = 50
READY_WINDOW_MIN = 30  # сколько минут после создания партия считается «только что найденной»


# ---------------------------------------------------------------- auth

class TgUser:
    def __init__(self, uid: str, name: str, username: Optional[str]):
        self.id = uid
        self.name = name
        self.username = username


def parse_init_data(init_data: str, now: Optional[float] = None) -> dict:
    """Проверяет подпись initData. Возвращает {id, name, username} или бросает ValueError."""
    if not init_data:
        raise ValueError("no_init_data")
    parsed = safe_parse_webapp_init_data(BOT_TOKEN, init_data)
    if not parsed.user:
        raise ValueError("no_user")
    auth_ts = parsed.auth_date.timestamp() if parsed.auth_date else 0
    if (now or time.time()) - auth_ts > INIT_DATA_MAX_AGE_SEC:
        raise ValueError("expired")
    u = parsed.user
    name = " ".join(p for p in (u.first_name, u.last_name) if p) or (u.username or "Игрок")
    return {"id": str(u.id), "name": name, "username": u.username}


async def current_user(request: Request) -> TgUser:
    try:
        info = parse_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    except ValueError as e:
        raise HTTPException(status_code=401, detail=f"auth:{e}")
    await ensure_user(info["id"], info["name"])
    from app.core import presence
    await presence.mark(info["id"])
    return TgUser(info["id"], info["name"], info["username"])


async def ban_reason(uid: str) -> Optional[str]:
    conn = await db_connect()
    try:
        row = await conn.fetchrow("SELECT is_banned, temp_banned_until FROM users WHERE tg_id=$1", uid)
    finally:
        await db_release(conn)
    if not row:
        return None
    if row["is_banned"] == 1:
        return "banned"
    until = row["temp_banned_until"]
    if until and datetime.datetime.now(until.tzinfo) < until:
        return f"temp_banned:{until.isoformat()}"
    return None


def fail(code: str, status: int = 400, **extra):
    return JSONResponse({"ok": False, "error": code, **extra}, status_code=status)


# ---------------------------------------------------------------- shims for bot flows

class _ChatShim:
    """Ведёт себя как types.Message для start_matchmaking_with_stake: шлёт в личный чат с ботом.
    Так бот продолжает присылать уведомления, когда приложение свёрнуто."""
    def __init__(self, uid: str):
        self.uid = int(uid)

    async def answer(self, text, **kw):
        # Игрок в приложении и видит поиск на экране — в чат не пишем
        from app.core import presence
        if await presence.in_app(self.uid):
            import types as _t
            return _t.SimpleNamespace(chat=_t.SimpleNamespace(id=self.uid), message_id=None)
        return await bot.send_message(self.uid, text, **kw)


class _UserShim:
    def __init__(self, u: TgUser):
        self.id = int(u.id)
        self.full_name = u.name
        self.username = u.username


# ---------------------------------------------------------------- pages

@app.get("/app")
async def miniapp_page():
    return FileResponse("app/web/miniapp.html", headers={"Cache-Control": "no-cache"})


@app.get("/terms")
async def terms_page():
    from app.core import terms
    return HTMLResponse(terms.page(), headers={"Cache-Control": "no-cache"})


# ---------------------------------------------------------------- profile / top / wallet

@app.get("/api/app/me")
async def api_me(u: TgUser = Depends(current_user)):
    bal, locked = await get_balance(u.id)
    elo = await get_rating(u.id)
    conn = await db_connect()
    try:
        pos = await conn.fetchval("SELECT COUNT(*) FROM users WHERE elo > $1 AND is_banned = 0", elo)
        total = await conn.fetchval("SELECT COUNT(*) FROM users WHERE is_banned = 0")
        from app.core import rating as rating_mod
        seasonal = await rating_mod.profile(conn, u.id, elo)
        ban_kind = await conn.fetchval("SELECT ban_reason FROM users WHERE tg_id = $1 AND is_banned = 1", u.id)
        from app.core import fairplay
        fp_ack = await fairplay.acked(u.id, conn)
        rows = await conn.fetch(
            """SELECT result, white_tg_id FROM games
               WHERE (white_tg_id=$1 OR black_tg_id=$1) AND COALESCE(is_bot_game, FALSE) = FALSE
                 AND result IN ('white','black','draw')
               ORDER BY ts_end DESC NULLS LAST LIMIT 500""",
            u.id,
        )
    finally:
        await db_release(conn)
    wins = draws = streak = 0
    streak_open = True
    for r in rows:
        mine = "white" if r["white_tg_id"] == u.id else "black"
        if r["result"] == "draw":
            draws += 1
            streak_open = False
        elif r["result"] == mine:
            wins += 1
            if streak_open:
                streak += 1
        else:
            streak_open = False
    games = len(rows)
    return {
        "ok": True, "id": u.id, "name": u.name, "elo": elo,
        "position": int(pos or 0) + 1, "players": int(total or 0),
        "balance_cents": bal, "locked_cents": locked,
        "held_cents": await __import__("app.core.escrow", fromlist=["x"]).held_cents(u.id),
        "games": games, "wins": wins, "draws": draws, "losses": games - wins - draws,
        "win_streak": streak, "rating_pool": get_rating_pool(elo),
        **seasonal,   # level, calibration, season, awards, season_history
        "crypto": __import__("app.core.cryptopay", fromlist=["x"]).enabled(),
        "limits": {"min_deposit_cents": MIN_DEPOSIT_CENTS, "min_withdraw_cents": MIN_WITHDRAW_CENTS,
                   "min_stake_cents": MIN_STAKE_CENTS, "commission_bps": COMMISSION_BPS},
        "ban": await ban_reason(u.id),
        "ban_kind": ban_kind,   # "cheat" — заблокирован за читы
        "fairplay_ack": bool(fp_ack),   # есть 18, условия и правила честной игры приняты (иначе перед игрой на деньги — экран правил)
        "trust": await __import__("app.core.trust", fromlist=["x"]).status(u.id),
        "bot_username": bh.BOT_USERNAME or "",
        "is_admin": bh._is_admin(u.id),
        "support_unread": await support.unread(u.id),
    }


@app.get("/api/app/top")
async def api_top(scope: str = "all", u: TgUser = Depends(current_user)):
    from app.core import rating as rating_mod
    conn = await db_connect()
    try:
        if scope == "season":
            rows = await conn.fetch(
                """SELECT tg_id, username, elo FROM users WHERE is_banned = 0 AND COALESCE(season_games, 0) >= $1
                     AND COALESCE(placement_left, 0) = 0
                     ORDER BY elo DESC, COALESCE(season_wins, 0) DESC, COALESCE(season_peak, elo) DESC, tg_id LIMIT 20""",
                rating_mod.SEASON_MIN_GAMES)   # те же правила, что и в итогах сезона
        elif scope == "week":
            rows = await conn.fetch(
                """SELECT u.tg_id, u.username, u.elo FROM users u
                   WHERE u.is_banned = 0 AND EXISTS (
                     SELECT 1 FROM games g WHERE (g.white_tg_id = u.tg_id OR g.black_tg_id = u.tg_id)
                       AND g.result IN ('white','black','draw') AND g.ts_end > NOW() - INTERVAL '7 days')
                   ORDER BY u.elo DESC LIMIT 20""")
        else:
            rows = await conn.fetch(
                "SELECT tg_id, username, elo FROM users WHERE is_banned = 0 ORDER BY elo DESC LIMIT 20")
        elo = await get_rating(u.id)
        pos = await conn.fetchval("SELECT COUNT(*) FROM users WHERE elo > $1 AND is_banned = 0", elo)
    finally:
        await db_release(conn)
    from app.core import trust
    from app.core import rating as rating_mod
    b = await trust.badges([r["tg_id"] for r in rows])
    mk = await rating_mod.marks([r["tg_id"] for r in rows])
    return {"ok": True, "scope": scope, "season": await rating_mod.current_season(),
            "players": [{"name": r["username"] or "Игрок", "elo": r["elo"], "me": r["tg_id"] == u.id, "badge": b.get(r["tg_id"]),
                         "level": (mk.get(r["tg_id"]) or {}).get("level"), "cal": (mk.get(r["tg_id"]) or {}).get("cal")} for r in rows],
            "me": {"elo": elo, "position": int(pos or 0) + 1}}


@app.get("/api/app/tx")
async def api_tx(u: TgUser = Depends(current_user)):
    conn = await db_connect()
    try:
        rows = await conn.fetch(
            """SELECT id, kind, amount_cents, status, match_id, created_at FROM wallet_tx
               WHERE tg_id=$1 ORDER BY created_at DESC LIMIT 20""", u.id)
    finally:
        await db_release(conn)
    return {"ok": True, "items": [
        {"id": r["id"], "kind": r["kind"], "amount_cents": int(r["amount_cents"]), "status": r["status"],
         "match_id": r["match_id"], "at": r["created_at"].isoformat() if r["created_at"] else None}
        for r in rows]}


class AmountIn(BaseModel):
    cents: int


@app.post("/api/app/deposit")
async def api_deposit(body: AmountIn, u: TgUser = Depends(current_user)):
    res = await bh.create_deposit_request(u.id, body.cents)
    return res if res["ok"] else fail(res["error"], **{k: v for k, v in res.items() if k not in ("ok", "error")})


@app.get("/api/app/deposit/{txid}")
async def api_deposit_status(txid: str, u: TgUser = Depends(current_user)):
    from app.core import cryptopay
    return _out(await cryptopay.deposit_status(u.id, txid))


@app.post("/api/cryptopay/webhook")
async def cryptopay_webhook(request: Request):
    """Вебхук Crypto Pay: принимается только с верной подписью."""
    from app.core import cryptopay
    body = await request.body()
    if not await cryptopay.handle_webhook(body, request.headers.get("crypto-pay-api-signature")):
        return JSONResponse({"ok": False}, status_code=401)
    return {"ok": True}


class SelfLimitIn(BaseModel):
    cents: Optional[int] = None


@app.post("/api/app/limits/self")
async def api_self_limit(body: SelfLimitIn, u: TgUser = Depends(current_user)):
    from app.core import trust
    return _out(await trust.set_self_limit(u.id, body.cents))


@app.post("/api/app/withdraw")
async def api_withdraw(body: AmountIn, u: TgUser = Depends(current_user)):
    res = await bh.create_withdraw_request(u.id, body.cents)
    return res if res["ok"] else fail(res["error"], **{k: v for k, v in res.items() if k not in ("ok", "error")})


# ---------------------------------------------------------------- play

class PlayIn(BaseModel):
    tc: str
    stake_cents: int = 0
    verified_only: bool = False
    level: int = 3


async def _check_stake(uid: str, stake: int):
    if stake < 0 or 0 < stake < MIN_STAKE_CENTS:
        return fail("bad_stake", min_cents=MIN_STAKE_CENTS)
    if stake > 0:
        from app.core import trust
        from app.core.rating import calibration_left, PLACEMENT_GAMES
        left = await calibration_left(uid)
        if left:
            return fail("calibration_required", played=PLACEMENT_GAMES - left, of=PLACEMENT_GAMES)
        from app.core import fairplay
        if not await fairplay.acked(uid):
            return fail(fairplay.ACK_ERROR)
        from app.core import links
        if await links.money_block(uid):
            return fail("linked_banned", 403)
        top = await trust.max_stake(uid)
        if stake > top:
            return fail("stake_limit", max_cents=top)
        bal, _ = await get_balance(uid)
        if bal < stake:
            return fail("insufficient_funds", balance_cents=bal)
    return None


async def _find_in_pool(uid: str):
    pools = await load_waiting_pool()
    for key, data in pools.items():
        if data and str(data.get("user_id")) == uid:
            return pools, key, data
    return pools, None, None


@app.post("/api/app/bot")
async def api_bot(body: PlayIn, u: TgUser = Depends(current_user)):
    if await ban_reason(u.id):
        return fail("banned", 403)
    if body.tc not in TIME_CONTROLS:
        return fail("bad_time")
    base, inc = TIME_CONTROLS[body.tc]
    from app.game.bot import LEVELS
    if body.level not in LEVELS:
        return fail("bad_level")
    mid, token = await bh.create_bot_game(u.id, u.name, base, inc, body.level)
    return {"ok": True, "match_id": mid, "url": bh.game_link(mid, token=token)}


@app.post("/api/app/search")
async def api_search(body: PlayIn, u: TgUser = Depends(current_user)):
    if await ban_reason(u.id):
        return fail("banned", 403)
    if body.tc not in TIME_CONTROLS:
        return fail("bad_time")
    bad = await _check_stake(u.id, body.stake_cents)
    if bad:
        return bad
    _, key, _ = await _find_in_pool(u.id)
    if key:
        return {"ok": True, "state": "queued", "already": True}
    try:
        await bh.start_matchmaking_with_stake(_ChatShim(u.id), _UserShim(u), u.id, body.stake_cents, body.tc, verified_only=body.verified_only)
    except Exception as e:
        # Чаще всего: пользователь ни разу не писал боту, и бот не может прислать сообщение.
        print(f"[MiniApp] Ошибка поиска для {u.id}: {e}")
        return fail("bot_chat_unavailable", 409)
    return await _status(u)


@app.post("/api/app/search/cancel")
async def api_search_cancel(u: TgUser = Depends(current_user)):
    pools, key, data = await _find_in_pool(u.id)
    if not key:
        return {"ok": True, "state": "idle"}
    pools[key] = None
    await save_waiting_pool(pools)
    try:
        await bot.edit_message_text("❌ Поиск отменен.", chat_id=data["chat_id"], message_id=data["message_id"])
    except Exception:
        pass
    return {"ok": True, "state": "idle"}


async def _status(u: TgUser) -> dict:
    pools, key, data = await _find_in_pool(u.id)
    if key:
        waiting = sum(1 for v in pools.values() if v)
        import time as _time
        from app.core.rating import level_of
        lvl = level_of(int(data.get("elo") or 1000))
        wait = max(0, int(_time.time() - float(data.get("joined_at") or _time.time())))
        rng = bh.search_range(wait)
        if int(data.get("stake_cents") or 0) > 0:
            from app.core.rating import stake_elo_limit
            e, lim = int(data.get("elo") or 1000), stake_elo_limit(wait)
            return {"ok": True, "state": "queued", "pool": key, "waiting_total": waiting,
                    "stake_cents": data.get("stake_cents", 0), "tc": data.get("time_control_key"),
                    "search": {"level": lvl, "elo_from": e - lim, "elo_to": e + lim, "money": True, "wait": wait}}
        return {"ok": True, "state": "queued", "pool": key, "waiting_total": waiting,
                "stake_cents": data.get("stake_cents", 0), "tc": data.get("time_control_key"),
                "search": {"level": lvl, "from": max(1, lvl - rng), "to": min(10, lvl + rng), "any": rng >= 9, "wait": wait}}

    from app.instances import redis
    import json
    conn = await db_connect()
    try:
        row = await conn.fetchrow(
            """SELECT g.match_id, g.white_tg_id, g.black_tg_id, g.base_sec, g.inc_sec, g.stake_cents,
                      g.white_token, g.black_token, uw.username AS w_name, uw.elo AS w_elo,
                      ub.username AS b_name, ub.elo AS b_elo
               FROM games g
               LEFT JOIN users uw ON uw.tg_id = g.white_tg_id
               LEFT JOIN users ub ON ub.tg_id = g.black_tg_id
               WHERE (g.white_tg_id=$1 OR g.black_tg_id=$1) AND g.result IS NULL
                 AND g.white_tg_id IS NOT NULL AND g.black_tg_id IS NOT NULL
                 AND COALESCE(g.is_bot_game, FALSE) = FALSE
                 AND g.ts_start > NOW() - make_interval(mins => $2)
               ORDER BY g.ts_start DESC LIMIT 1""",
            u.id, READY_WINDOW_MIN)
    finally:
        await db_release(conn)
    if not row:
        return {"ok": True, "state": "idle"}

    color = "white" if row["white_tg_id"] == u.id else "black"
    from app.core import trust
    opp_id = row["black_tg_id"] if color == "white" else row["white_tg_id"]
    opp = {"name": (row["b_name"] if color == "white" else row["w_name"]) or "Игрок",
           "elo": row["b_elo"] if color == "white" else row["w_elo"], "badge": (await trust.badges([opp_id])).get(opp_id)}
    base = {"match_id": row["match_id"], "color": color, "opponent": opp,
            "base_sec": row["base_sec"], "inc_sec": row["inc_sec"], "stake_cents": row["stake_cents"]}

    raw = await redis.get(f"match_confirm:{row['match_id']}")
    if raw:
        cd = json.loads(raw)
        ttl = await redis.ttl(f"match_confirm:{row['match_id']}")
        return {"ok": True, "state": "found", **base,
                "confirmed": bool(cd.get(f"{color}_confirmed")),
                "opponent_confirmed": bool(cd.get(f"{'black' if color == 'white' else 'white'}_confirmed")),
                "expires_in": max(int(ttl or 0), 0)}
    if not await redis.exists(f"match_ready:{row['match_id']}"):
        # Подтверждение истекло, а партия так и не началась
        return {"ok": True, "state": "idle"}
    token = row["white_token"] if color == "white" else row["black_token"]
    return {"ok": True, "state": "ready", **base, "url": bh.game_link(row["match_id"], token=token)}


@app.get("/api/app/search/status")
async def api_search_status(u: TgUser = Depends(current_user)):
    return await _status(u)


class ConfirmIn(BaseModel):
    match_id: str
    accept: bool


@app.post("/api/app/confirm")
async def api_confirm(body: ConfirmIn, u: TgUser = Depends(current_user)):
    if body.accept:
        res = await bh.confirm_match(body.match_id, u.id)
    else:
        res = await bh.decline_match(body.match_id, u.id, u.name)
    if res["status"] in ("expired", "not_yours"):
        return fail(res["status"], 409)
    return {"ok": True, **res}


INVITE_CODES = {"blitz_3_0", "blitz_5_0", "rapid_10_0", "rapid_15_10", "classical_30_0"}


@app.post("/api/app/invite")
async def api_invite(body: PlayIn, u: TgUser = Depends(current_user)):
    if await ban_reason(u.id):
        return fail("banned", 403)
    if body.tc not in INVITE_CODES:
        return fail("bad_time")
    bad = await _check_stake(u.id, body.stake_cents)
    if bad:
        return bad
    res = await bh.create_invite(u.id, body.tc, body.stake_cents)
    if not res["ok"]:
        return fail(res["error"], **{k: v for k, v in res.items() if k not in ("ok", "error")})
    return {"ok": True, "match_id": res["match_id"], "link": res["link"],
            "time_name": res["time_name"], "creator_url": res["creator_link"]}


@app.post("/api/app/invite/cancel")
async def api_invite_cancel(u: TgUser = Depends(current_user)):
    """Отменяет свой ещё не принятый вызов (как /cancel в боте)."""
    from app.core.game_store import delete_game_state
    conn = await db_connect()
    try:
        mid = await conn.fetchval(
            "DELETE FROM games WHERE black_tg_id=$1 AND white_tg_id IS NULL AND result IS NULL RETURNING match_id",
            u.id)
    finally:
        await db_release(conn)
    if mid:
        await delete_game_state(mid)
    return {"ok": True, "cancelled": mid}


# ---------------------------------------------------------------- admin
# Те же операции, что в админ-панели бота (app/core/admin_ops.py).
# ---------------------------------------------------------------- жалобы игроков

class ReportIn(BaseModel):
    match_id: str
    reason: str
    details: str = ""


@app.get("/api/app/report/games")
async def api_report_games(u: TgUser = Depends(current_user)):
    return await reports.recent_games(u.id)


@app.post("/api/app/report")
async def api_report(body: ReportIn, u: TgUser = Depends(current_user)):
    res = await reports.create_report(u.id, body.match_id, body.reason, body.details)
    if res.get("ok"):
        print(f"[Reports] {u.id} пожаловался на партию {body.match_id} ({body.reason}), жалоба #{res['id']}")
    return _out(res, 409 if res.get("error") in ("already_reported", "too_many_reports") else 400)


# ---------------------------------------------------------------- поддержка и файл партии

class TicketIn(BaseModel):
    topic: str = Field(max_length=20)
    text: str = Field(max_length=4000)
    match_id: str = Field("", max_length=64)


class MessageIn(BaseModel):
    text: str = Field("", max_length=4000)
    close: bool = False          # только для админа


_SUPPORT_CODES = {"support_limit": 429, "rate_limited": 429}


def _sup(res: dict):
    return _out(res, _SUPPORT_CODES.get(res.get("error"), 400))


@app.get("/api/app/support")
async def api_support(u: TgUser = Depends(current_user)):
    return await support.mine(u.id)


@app.post("/api/app/support")
async def api_support_new(body: TicketIn, u: TgUser = Depends(current_user)):
    return _sup(await support.create(u.id, body.topic, body.text, body.match_id))


@app.get("/api/app/support/{tid}")
async def api_support_thread(tid: int, u: TgUser = Depends(current_user)):
    return _sup(await support.thread(tid, u.id))


@app.post("/api/app/support/{tid}")
async def api_support_write(tid: int, body: MessageIn, u: TgUser = Depends(current_user)):
    return _sup(await support.write(u.id, tid, body.text))


@app.post("/api/app/games/{match_id}/file")
async def api_game_file(match_id: str, u: TgUser = Depends(current_user)):
    return _sup(await game_file.send(u.id, match_id))


# ---------------------------------------------------------------- турниры

@app.get("/api/app/tournaments")
async def api_tournaments(u: TgUser = Depends(current_user)):
    return await tournaments.listing(u.id)


@app.get("/api/app/tournaments/{tid}")
async def api_tournament(tid: int, u: TgUser = Depends(current_user)):
    return _out(await tournaments.detail(tid, u.id))


@app.post("/api/app/tournaments/{tid}/join")
async def api_tournament_join(tid: int, u: TgUser = Depends(current_user)):
    if await ban_reason(u.id):
        return fail("banned", 403)
    res = await tournaments.register(tid, u.id)
    if res.get("ok"):
        print(f"[Tournament] {u.id} записался в турнир {tid}")
    return _out(res, 409)


@app.post("/api/app/tournaments/{tid}/leave")
async def api_tournament_leave(tid: int, u: TgUser = Depends(current_user)):
    return _out(await tournaments.unregister(tid, u.id), 409)


# Доступ только для ADMIN_TG_ID; проверяется на каждом запросе по подписи Telegram.

async def admin_user(u: TgUser = Depends(current_user)) -> TgUser:
    if not bh._is_admin(u.id):
        raise HTTPException(status_code=403, detail="not_admin")
    return u


def _out(res: dict, status: int = 400):
    if res.get("ok"):
        return res
    return fail(res.get("error", "error"), 404 if res.get("error") in ("not_found", "user_not_found") else status,
                **{k: v for k, v in res.items() if k not in ("ok", "error")})


class EloIn(BaseModel):
    elo: int


class BanIn(BaseModel):
    banned: bool


class AdjustIn(BaseModel):
    cents: int
    comment: str = ""


class MatchIn(BaseModel):
    match_id: str


class ResolveIn(BaseModel):
    approve: bool


@app.get("/api/app/admin/overview")
async def api_admin_overview(a: TgUser = Depends(admin_user)):
    return await admin_ops.overview()


@app.post("/api/app/admin/backup")
async def api_admin_backup(a: TgUser = Depends(admin_user)):
    """Снять копию базы сейчас: зашифрованный файл придёт владельцу в чат с ботом."""
    from app.core import backup
    print(f"[Admin] {a.id} запустил копию базы")
    return _out(await backup.run("manual"))


@app.get("/api/app/admin/players")
async def api_admin_players(q: str = "", a: TgUser = Depends(admin_user)):
    return await admin_ops.find_players(q)


@app.get("/api/app/admin/banned")
async def api_admin_banned(q: str = "", a: TgUser = Depends(admin_user)):
    return await admin_ops.banned_players(q)


@app.get("/api/app/admin/suspicious")
async def api_admin_suspicious(a: TgUser = Depends(admin_user)):
    return await admin_ops.suspicious_players()


@app.get("/api/app/admin/player/{tg_id}")
async def api_admin_player(tg_id: str, a: TgUser = Depends(admin_user)):
    return _out(await admin_ops.player_dossier(tg_id))


@app.post("/api/app/admin/player/{tg_id}/elo")
async def api_admin_elo(tg_id: str, body: EloIn, a: TgUser = Depends(admin_user)):
    res = await admin_ops.set_player_elo(tg_id, body.elo)
    if res.get("ok"):
        print(f"[Admin] {a.id} установил ELO {body.elo} игроку {tg_id} (Mini App)")
    return _out(res)


@app.post("/api/app/admin/player/{tg_id}/ban")
async def api_admin_ban(tg_id: str, body: BanIn, a: TgUser = Depends(admin_user)):
    if body.banned and tg_id == a.id:
        return fail("self_ban")
    res = await admin_ops.set_ban(tg_id, body.banned)
    if res.get("ok"):
        print(f"[Admin] {a.id} {'забанил' if body.banned else 'разбанил'} {tg_id} (Mini App)")
    return _out(res)


@app.post("/api/app/admin/player/{tg_id}/clear_suspicion")
async def api_admin_clear_suspicion(tg_id: str, a: TgUser = Depends(admin_user)):
    res = await admin_ops.clear_suspicion(tg_id)
    if res.get("ok"):
        print(f"[Admin] {a.id} обнулил подозрения игрока {tg_id} (Mini App)")
    return _out(res)


@app.post("/api/app/admin/player/{tg_id}/balance")
async def api_admin_balance(tg_id: str, body: AdjustIn, a: TgUser = Depends(admin_user)):
    res = await admin_ops.adjust_balance(tg_id, body.cents, body.comment, admin_id=a.id)
    if res.get("ok"):
        print(f"[Admin] {a.id} изменил баланс {tg_id} на {body.cents} центов (Mini App)")
    return _out(res)


@app.post("/api/app/admin/reanalyze")
async def api_admin_reanalyze(body: MatchIn, a: TgUser = Depends(admin_user)):
    return _out(await admin_ops.re_analyze(body.match_id), 404)


class ReportResolveIn(BaseModel):
    action: str
    note: str = ""


@app.get("/api/app/admin/reports")
async def api_admin_reports(status: str = "open", a: TgUser = Depends(admin_user)):
    if status not in ("open", "confirmed", "dismissed", "all"):
        return fail("bad_status")
    return await reports.list_reports(status)


@app.post("/api/app/admin/reports/{rid}")
async def api_admin_report_resolve(rid: int, body: ReportResolveIn, a: TgUser = Depends(admin_user)):
    res = await reports.resolve_report(rid, body.action, a.id, body.note)
    if res.get("ok"):
        print(f"[Admin] {a.id} закрыл жалобу #{rid}: {body.action} (Mini App)")
    return _out(res, 409)


@app.get("/api/app/admin/support")
async def api_admin_support(status: str = "all", a: TgUser = Depends(admin_user)):
    if status not in ("open", "answered", "closed", "all"):
        return fail("bad_status")
    return await support.admin_list(status)


@app.get("/api/app/admin/support/{tid}")
async def api_admin_support_thread(tid: int, a: TgUser = Depends(admin_user)):
    return _out(await support.thread(tid))


@app.post("/api/app/admin/support/{tid}")
async def api_admin_support_reply(tid: int, body: MessageIn, a: TgUser = Depends(admin_user)):
    return _out(await support.reply(tid, body.text, body.close))


@app.get("/api/app/admin/games/{match_id}")
async def api_admin_game(match_id: str, a: TgUser = Depends(admin_user)):
    return _out(await game_file.info(match_id))


@app.get("/api/app/admin/games/{match_id}/view")
async def api_admin_game_view(match_id: str, a: TgUser = Depends(admin_user)):
    from app.core import history
    return _out(await history.game("", match_id, admin=True))


@app.post("/api/app/admin/games/{match_id}/file")
async def api_admin_game_file(match_id: str, a: TgUser = Depends(admin_user)):
    return _out(await game_file.send(a.id, match_id, admin=True))


class HoldIn(BaseModel):
    action: str   # pay | refund


class DeviceIn(BaseModel):
    device_id: str = ""


@app.post("/api/app/device")
async def api_device(body: DeviceIn, request: Request, u: TgUser = Depends(current_user)):
    """Приложение открыто: запоминаем устройство и сеть (только хэши) — для поиска вторых аккаунтов."""
    from app.core import links
    from app.middleware.rate_limit import client_ip
    await links.record(u.id, body.device_id, client_ip(request))
    return {"ok": True}


@app.post("/api/app/admin/player/{tg_id}/links/clear")
async def api_admin_links_clear(tg_id: str, a: TgUser = Depends(admin_user)):
    from app.core import links
    return await links.clear(tg_id, a.id)


# ---------------------------------------------------------------- свои партии и разбор ошибок

@app.get("/api/app/games")
async def api_games(page: int = 0, u: TgUser = Depends(current_user)):
    from app.core import history
    return await history.games(u.id, page)


@app.get("/api/app/games/{match_id}")
async def api_game(match_id: str, u: TgUser = Depends(current_user)):
    from app.core import history
    return _out(await history.game(u.id, match_id))


@app.get("/api/app/games/{match_id}/review")
async def api_game_progress(match_id: str, u: TgUser = Depends(current_user)):
    from app.core import history
    return _out(await history.progress(u.id, match_id))


@app.post("/api/app/games/{match_id}/review")
async def api_game_review(match_id: str, u: TgUser = Depends(current_user)):
    from app.core import history
    return _out(await history.request(u.id, match_id))


# ---------------------------------------------------------------- задачи дня

class PuzzleIn(BaseModel):
    id: str = Field(max_length=20)
    train: bool = False          # клетка тренировки, а не задача дня


class PuzzleMoveIn(PuzzleIn):
    uci: str = Field(max_length=5)


class PuzzleHintIn(PuzzleIn):
    level: int = 1


class RetryIn(BaseModel):
    ply: int
    uci: str = Field(max_length=5)


@app.post("/api/app/games/{match_id}/try")
async def api_game_try(match_id: str, body: RetryIn, u: TgUser = Depends(current_user)):
    from app.core import history
    return _out(await history.retry(u.id, match_id, body.ply, body.uci))


@app.get("/api/app/puzzles")
async def api_puzzles(u: TgUser = Depends(current_user)):
    from app.core import puzzles
    return await puzzles.daily(u.id)


@app.post("/api/app/puzzles/move")
async def api_puzzle_move(body: PuzzleMoveIn, u: TgUser = Depends(current_user)):
    from app.core import puzzles
    return _out(await puzzles.move(u.id, body.id, body.uci, body.train))


@app.post("/api/app/puzzles/hint")
async def api_puzzle_hint(body: PuzzleHintIn, u: TgUser = Depends(current_user)):
    from app.core import puzzles
    return _out(await puzzles.hint(u.id, body.id, body.level, body.train))


@app.post("/api/app/puzzles/show")
async def api_puzzle_show(body: PuzzleIn, u: TgUser = Depends(current_user)):
    from app.core import puzzles
    return _out(await puzzles.show(u.id, body.id, body.train))


@app.get("/api/app/trainer")
async def api_trainer(u: TgUser = Depends(current_user)):
    from app.core import puzzles
    return await puzzles.trainer(u.id)


@app.get("/api/app/trainer/{n}")
async def api_trainer_open(n: int, again: bool = False, u: TgUser = Depends(current_user)):
    from app.core import puzzles
    return _out(await puzzles.train_open(u.id, n, again))


class AckIn(BaseModel):
    adult: bool = False
    terms: bool = False


@app.post("/api/app/fairplay/ack")
async def api_fairplay_ack(body: AckIn, u: TgUser = Depends(current_user)):
    """Игрок сам отметил обе галочки: есть 18 лет и согласен с условиями."""
    from app.core import fairplay
    if not body.adult:
        return fail("adult_required")
    if not body.terms:
        return fail("terms_required")
    return await fairplay.ack(u.id)


@app.get("/api/app/fairplay")
async def api_fairplay(u: TgUser = Depends(current_user)):
    """Честная игра: сколько заблокировано за читы и сколько возвращено игрокам (без имён)."""
    from app.core import fairplay
    return await fairplay.stats(7)


@app.get("/api/app/admin/fairplay")
async def api_admin_fairplay(a: TgUser = Depends(admin_user)):
    from app.core import fairplay
    s = await fairplay.stats(7)
    return {**s, "text": fairplay.post_text(s), "channel": fairplay.CHANNEL or None}


@app.post("/api/app/admin/fairplay/post")
async def api_admin_fairplay_post(a: TgUser = Depends(admin_user)):
    from app.core import fairplay
    return _out(await fairplay.post_now(), 409)


class PunishIn(BaseModel):
    days: int = 30


@app.get("/api/app/admin/player/{tg_id}/punish")
async def api_admin_punish_preview(tg_id: str, days: int = 30, a: TgUser = Depends(admin_user)):
    """Что будет при наказании за читы: кому сколько вернётся, сколько изъять."""
    from app.core import punish
    return _out(await punish.preview(tg_id, max(1, min(int(days), 365))), 404)


@app.post("/api/app/admin/player/{tg_id}/punish")
async def api_admin_punish(tg_id: str, body: PunishIn, a: TgUser = Depends(admin_user)):
    from app.core import punish
    res = await punish.execute(tg_id, a.id, max(1, min(int(body.days), 365)))
    if res.get("ok"):
        print(f"[Admin] {a.id} наказал {tg_id} за читы")
    return _out(res, 409)


@app.get("/api/app/admin/holds")
async def api_admin_holds(a: TgUser = Depends(admin_user)):
    from app.core import escrow
    return await escrow.list_review()


@app.post("/api/app/admin/holds/{match_id}")
async def api_admin_hold_decide(match_id: str, body: HoldIn, a: TgUser = Depends(admin_user)):
    from app.core import escrow
    res = await escrow.decide(match_id, body.action, a.id)
    if res.get("ok"):
        print(f"[Admin] {a.id}: выигрыш по партии {match_id} — {body.action}")
    return _out(res)


@app.get("/api/app/admin/collusion")
async def api_admin_collusion(a: TgUser = Depends(admin_user)):
    from app.core import escrow
    return {"ok": True, "items": await escrow.scan_pairs()}


@app.get("/api/app/admin/ml")
async def api_admin_ml(a: TgUser = Depends(admin_user)):
    return await ml_detector.status()


@app.post("/api/app/admin/ml/train")
async def api_admin_ml_train(a: TgUser = Depends(admin_user)):
    if ml_detector.training:
        return fail("already_training", 409)
    if not ml_detector.sklearn_available():
        return fail("no_sklearn")
    import asyncio
    asyncio.create_task(ml_detector.train())
    print(f"[Admin] {a.id} запустил обучение ML-модели (Mini App)")
    return {"ok": True, "started": True}


class TournamentIn(BaseModel):
    title: str
    tc: str
    entry_cents: int
    max_players: int
    start_in_min: int
    announce: bool = False
    verified_only: bool = False
    league: Optional[str] = None
    start_at: Optional[str] = None   # точная дата и время старта, ISO в UTC


@app.post("/api/app/admin/tournaments")
async def api_admin_tournament_create(body: TournamentIn, a: TgUser = Depends(admin_user)):
    res = await tournaments.create(a.id, body.title, body.tc, body.entry_cents, body.max_players, body.start_in_min, body.announce,
                                   body.verified_only, body.league, body.start_at)
    if res.get("ok"):
        print(f"[Admin] {a.id} создал турнир {res['id']} «{body.title}» (Mini App)")
    return _out(res)


@app.post("/api/app/admin/tournaments/{tid}/start")
async def api_admin_tournament_start(tid: int, a: TgUser = Depends(admin_user)):
    return _out(await tournaments.start(tid), 409)


@app.post("/api/app/admin/tournaments/{tid}/cancel")
async def api_admin_tournament_cancel(tid: int, a: TgUser = Depends(admin_user)):
    res = await tournaments.cancel(tid)
    if res.get("ok"):
        print(f"[Admin] {a.id} отменил турнир {tid} (Mini App)")
    return _out(res, 409)


@app.get("/api/app/admin/cryptopay")
async def api_admin_cryptopay(a: TgUser = Depends(admin_user)):
    from app.core import cryptopay
    return await cryptopay.admin_status()


class FlagIn(BaseModel):
    on: bool


@app.post("/api/app/admin/player/{tg_id}/gold")
async def api_admin_gold(tg_id: str, body: FlagIn, a: TgUser = Depends(admin_user)):
    from app.core import trust
    res = await trust.set_admin_verified(tg_id, body.on)
    if res.get("ok"):
        print(f"[Admin] {a.id} {'выдал' if body.on else 'снял'} золотую галочку игроку {tg_id} (Mini App)")
    return _out(res)


@app.post("/api/app/admin/payouts")
async def api_admin_payouts(body: FlagIn, a: TgUser = Depends(admin_user)):
    """Рубильник: on=True — автовыводы остановлены, все выводы идут на проверку."""
    from app.core import trust
    await trust.set_setting("payouts_paused", bool(body.on))
    print(f"[Admin] {a.id} {'остановил' if body.on else 'возобновил'} автовыводы (Mini App)")
    return {"ok": True, "paused": bool(body.on)}


@app.get("/api/app/admin/wallet")
async def api_admin_wallet(a: TgUser = Depends(admin_user)):
    return await admin_ops.pending_wallet()


@app.post("/api/app/admin/wallet/{txid}")
async def api_admin_wallet_resolve(txid: str, body: ResolveIn, a: TgUser = Depends(admin_user)):
    res = await admin_ops.resolve_wallet_tx(txid, body.approve)
    if res.get("ok"):
        print(f"[Admin] {a.id} {'одобрил' if body.approve else 'отклонил'} заявку {txid} (Mini App)")
    return _out(res, 409)

