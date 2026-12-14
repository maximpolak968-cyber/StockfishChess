"""
Турниры по олимпийской системе (проиграл — выбыл) с платным входом. Создаёт админ.

Жизненный цикл: registration → running → finished (или cancelled).
• Регистрация: взнос замораживается на балансе (tournament_lock); до старта можно выйти — деньги вернутся.
• Старт (по времени start_at): меньше MIN_PLAYERS — отмена и возврат. Иначе взносы списываются,
  фонд = взносы − комиссия, посев по рейтингу, сетка на ближайшую степень двойки; лишним местам —
  «пропуск хода» для сильнейших посевов.
• Матч — одна партия. Ничья — переигровка со сменой цвета (до MAX_GAMES партий), затем проходит
  более высокий посев. Если за NO_SHOW_SEC партия не началась — проходит пришедший, а если не пришёл
  никто — более высокий посев.
• Финал сыгран — призы: при 8+ участниках 60/25/7.5/7.5 %, при 4–7 — 70/30 %.

Чистые функции (bracket_order, first_round, prize_split) не трогают базу — их проверяют тесты.
"""
import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

from app.core.database import db_connect, db_release
from app.core.config import ADMIN_TG_ID, COMMISSION_BPS

TOUR_TC = {  # контроль времени: (база, добавка, подпись)
    "bullet_1_0": (60, 0, "Пуля 1+0"),
    "blitz_3_0": (180, 0, "Блиц 3+0"),
    "blitz_3_2": (180, 2, "Блиц 3+2"),
    "blitz_5_0": (300, 0, "Блиц 5+0"),
    "rapid_10_0": (600, 0, "Рапид 10+0"),
}
SIZES = (8, 16, 32)
MIN_PLAYERS = 4
MIN_ENTRY_CENTS, MAX_ENTRY_CENTS = 50, 100_000
MAX_GAMES = 3            # партий в матче (ничьи переигрываются)
NO_SHOW_SEC = 300        # 5 минут на то, чтобы начать партию
TICK_SEC = 15

_locks: Dict[int, asyncio.Lock] = {}


def _lock(tid: int) -> asyncio.Lock:
    return _locks.setdefault(int(tid), asyncio.Lock())


def _iso(ts) -> Optional[str]:
    return ts.isoformat() if ts else None


# ---------------------------------------------------------------- чистая логика

def bracket_size(n: int) -> int:
    size = 4
    while size < n:
        size *= 2
    return size


def bracket_order(size: int) -> List[int]:
    """Порядок посевов в сетке: 1 и 2 встречаются только в финале. Для 8: 1,8,4,5,2,7,3,6."""
    order = [1]
    while len(order) < size:
        m = len(order) * 2 + 1
        order = [x for s in order for x in (s, m - s)]
    return order


def first_round(n: int) -> List[tuple]:
    """Пары первого круга посевами: [(seed_a, seed_b или None — пропуск), ...] по слотам."""
    order = bracket_order(bracket_size(n))
    return [(a if a <= n else None, b if b <= n else None) for a, b in zip(order[::2], order[1::2])]


def prize_split(players: int, pool_cents: int) -> Dict[int, int]:
    """Призы по местам: {1: ..., 2: ..., 3: ...(каждому полуфиналисту)}. Остаток от округления — победителю."""
    if players >= 8:
        shares = {1: 0.60, 2: 0.25, 3: 0.075}
        third_count = 2
    else:
        shares = {1: 0.70, 2: 0.30}
        third_count = 0
    out = {place: int(pool_cents * share) for place, share in shares.items()}
    paid = out[1] + out[2] + out.get(3, 0) * third_count
    out[1] += pool_cents - paid
    return out


def round_name(round_no: int, total_rounds: int) -> str:
    left = total_rounds - round_no
    return {0: "Финал", 1: "Полуфинал", 2: "Четвертьфинал"}.get(left, f"1/{2 ** left} финала")


# ---------------------------------------------------------------- деньги (своя бухгалтерия: повторный вход возможен)

async def _tx(conn, uid, kind, cents, comment, tid):
    await conn.execute(
        """INSERT INTO wallet_tx (id, tg_id, kind, amount_cents, status, comment, match_id)
           VALUES ($1, $2, $3, $4, 'completed', $5, $6)""",
        uuid.uuid4().hex, uid, kind, cents, comment, f"tour{tid}")


# ---------------------------------------------------------------- лиги
# Турнир проходит в одной лиге: записаться можно, только если текущий уровень в её пределах.
LEAGUES = {"novice": ("Новички", 1, 4), "amateur": ("Любители", 5, 7), "pro": ("Профи", 8, 10)}
TOUR_MIN_GAMES = 20
MAX_START_DAYS = 90   # турнир можно назначить не раньше чем через 5 минут и не позже чем через 90 дней
MSK = timezone(timedelta(hours=3))   # для платного турнира — история хотя бы из 20 партий с людьми


def league_info(code: Optional[str]) -> Optional[dict]:
    if code not in LEAGUES:
        return None
    name, lo, hi = LEAGUES[code]
    return {"code": code, "name": name, "from": lo, "to": hi}


# ---------------------------------------------------------------- админ

async def create(admin_id: str, title: str, tc: str, entry_cents: int, max_players: int,
                 start_in_min: int, announce: bool = False, verified_only: bool = False, league: Optional[str] = None,
                 start_at_iso: Optional[str] = None) -> dict:
    title = (title or "").strip()[:60]
    if not title:
        return {"ok": False, "error": "need_title"}
    if tc not in TOUR_TC:
        return {"ok": False, "error": "bad_time"}
    if not (MIN_ENTRY_CENTS <= int(entry_cents) <= MAX_ENTRY_CENTS):
        return {"ok": False, "error": "bad_entry"}
    if int(max_players) not in SIZES:
        return {"ok": False, "error": "bad_size"}
    if start_at_iso:   # точная дата и время (из приложения приходит в UTC)
        try:
            start_at = datetime.fromisoformat(str(start_at_iso).replace("Z", "+00:00"))
            if start_at.tzinfo is None:
                start_at = start_at.replace(tzinfo=timezone.utc)
        except ValueError:
            return {"ok": False, "error": "bad_start"}
        start_in_min = int((start_at - datetime.now(timezone.utc)).total_seconds() // 60)
    if not (5 <= int(start_in_min) <= MAX_START_DAYS * 24 * 60):
        return {"ok": False, "error": "bad_start"}
    if league not in LEAGUES:
        return {"ok": False, "error": "bad_league"}
    base, inc, _ = TOUR_TC[tc]
    if not start_at_iso:
        start_at = datetime.now(timezone.utc) + timedelta(minutes=int(start_in_min))
    conn = await db_connect()
    try:
        tid = await conn.fetchval(
            """INSERT INTO tournaments (title, tc, base_sec, inc_sec, entry_cents, max_players, start_at, created_by, verified_only, league)
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10) RETURNING id""",
            title, tc, base, inc, int(entry_cents), int(max_players), start_at, str(admin_id), bool(verified_only), league)
    finally:
        await db_release(conn)
    if announce:
        asyncio.create_task(_announce(tid))
    return {"ok": True, "id": tid}


async def cancel(tid: int, reason: str = "Турнир отменён администратором") -> dict:
    """Отмена с полным возвратом взносов (и до старта, и во время турнира)."""
    async with _lock(tid):
        conn = await db_connect()
        try:
            async with conn.transaction():
                t = await conn.fetchrow("SELECT * FROM tournaments WHERE id = $1 FOR UPDATE", tid)
                if not t:
                    return {"ok": False, "error": "not_found"}
                if t["status"] in ("finished", "cancelled"):
                    return {"ok": False, "error": "not_active"}
                players = await conn.fetch("SELECT tg_id FROM tournament_players WHERE tournament_id = $1", tid)
                fee = int(t["entry_cents"])
                for p in players:
                    if t["status"] == "registration":   # взнос ещё заморожен
                        await conn.execute("UPDATE users SET locked_cents = locked_cents - $1, balance_cents = balance_cents + $1 "
                                           "WHERE tg_id = $2", fee, p["tg_id"])
                    else:                                # взнос уже списан
                        await conn.execute("UPDATE users SET balance_cents = balance_cents + $1 WHERE tg_id = $2", fee, p["tg_id"])
                    await _tx(conn, p["tg_id"], "tournament_refund", fee, f"Возврат взноса: {t['title']}", tid)
                if t["status"] != "registration":   # комиссия уже учтена при старте — возвращаем её вместе со взносами
                    from app.core import escrow
                    await escrow.ledger(conn, "tournament_fee_refund", -int(t["fee_cents"] or 0), f"tour{tid}")
                await conn.execute("UPDATE tournaments SET status = 'cancelled', finished_at = NOW() WHERE id = $1", tid)
                await conn.execute("UPDATE tournament_matches SET status = 'cancelled' WHERE tournament_id = $1 AND status <> 'done'", tid)
        finally:
            await db_release(conn)
    for p in players:
        await _notify(p["tg_id"], f"❌ {reason}: «{t['title']}». Взнос {fee / 100:.2f}$ возвращён на баланс.")
    return {"ok": True}


# ---------------------------------------------------------------- игрок

async def register(tid: int, uid: str) -> dict:
    async with _lock(tid):
        conn = await db_connect()
        try:
            async with conn.transaction():
                t = await conn.fetchrow("SELECT * FROM tournaments WHERE id = $1 FOR UPDATE", tid)
                if not t:
                    return {"ok": False, "error": "not_found"}
                if t["status"] != "registration":
                    return {"ok": False, "error": "registration_closed"}
                if int(t["entry_cents"] or 0) > 0:
                    from app.core import fairplay
                    if not await fairplay.acked(uid, conn):
                        return {"ok": False, "error": fairplay.ACK_ERROR}
                    from app.core import links
                    if await links.money_block(uid, conn):
                        return {"ok": False, "error": "linked_banned"}
                if t["verified_only"]:
                    from app.core import trust
                    if (await trust.status(uid, conn))["badge"] not in ("verified", "admin"):
                        return {"ok": False, "error": "need_badge"}
                if await conn.fetchval("SELECT 1 FROM tournament_players WHERE tournament_id = $1 AND tg_id = $2", tid, uid):
                    return {"ok": False, "error": "already_registered"}
                lg = league_info(t.get("league"))
                if lg:   # только своя лига — по текущему уровню
                    from app.core.rating import level_of
                    lvl = level_of(int(await conn.fetchval("SELECT elo FROM users WHERE tg_id = $1", uid) or 1000))
                    if not (lg["from"] <= lvl <= lg["to"]):
                        return {"ok": False, "error": "wrong_league", "level": lvl, "league": lg}
                if int(t["entry_cents"]) > 0:
                    games = int(await conn.fetchval(
                        """SELECT COUNT(*) FROM games WHERE (white_tg_id = $1 OR black_tg_id = $1) AND COALESCE(is_bot_game, FALSE) = FALSE
                           AND result IN ('white', 'black', 'draw')""", uid) or 0)
                    if games < TOUR_MIN_GAMES:
                        return {"ok": False, "error": "tour_min_games", "games": games, "need": TOUR_MIN_GAMES}
                count = await conn.fetchval("SELECT COUNT(*) FROM tournament_players WHERE tournament_id = $1", tid)
                if count >= t["max_players"]:
                    return {"ok": False, "error": "tournament_full"}
                fee = int(t["entry_cents"])
                res = await conn.execute(
                    "UPDATE users SET balance_cents = balance_cents - $1, locked_cents = locked_cents + $1 "
                    "WHERE tg_id = $2 AND balance_cents >= $1 AND COALESCE(is_banned, 0) = 0", fee, uid)
                if not res.endswith(" 1"):
                    return {"ok": False, "error": "insufficient_funds"}
                await _tx(conn, uid, "tournament_lock", fee, f"Взнос: {t['title']}", tid)
                await conn.execute("INSERT INTO tournament_players (tournament_id, tg_id) VALUES ($1, $2)", tid, uid)
        finally:
            await db_release(conn)
    return {"ok": True}


async def unregister(tid: int, uid: str) -> dict:
    async with _lock(tid):
        conn = await db_connect()
        try:
            async with conn.transaction():
                t = await conn.fetchrow("SELECT * FROM tournaments WHERE id = $1 FOR UPDATE", tid)
                if not t:
                    return {"ok": False, "error": "not_found"}
                if t["status"] != "registration":
                    return {"ok": False, "error": "registration_closed"}
                deleted = await conn.fetchval(
                    "DELETE FROM tournament_players WHERE tournament_id = $1 AND tg_id = $2 RETURNING tg_id", tid, uid)
                if not deleted:
                    return {"ok": False, "error": "not_registered"}
                fee = int(t["entry_cents"])
                await conn.execute("UPDATE users SET locked_cents = locked_cents - $1, balance_cents = balance_cents + $1 "
                                   "WHERE tg_id = $2", fee, uid)
                await _tx(conn, uid, "tournament_refund", fee, f"Выход из турнира: {t['title']}", tid)
        finally:
            await db_release(conn)
    return {"ok": True}


async def listing(uid: str) -> dict:
    conn = await db_connect()
    try:
        rows = await conn.fetch(
            """SELECT t.*, (SELECT COUNT(*) FROM tournament_players p WHERE p.tournament_id = t.id) AS players,
                      EXISTS(SELECT 1 FROM tournament_players p WHERE p.tournament_id = t.id AND p.tg_id = $1) AS joined,
                      u.username AS winner_name
               FROM tournaments t LEFT JOIN users u ON u.tg_id = t.winner_tg_id
               WHERE t.status IN ('registration', 'running') OR t.created_at > NOW() - INTERVAL '7 days'
               ORDER BY CASE t.status WHEN 'running' THEN 0 WHEN 'registration' THEN 1 ELSE 2 END, t.start_at DESC
               LIMIT 30""", uid)
    finally:
        await db_release(conn)
    return {"ok": True, "items": [_brief(r) for r in rows]}


def _brief(r) -> dict:
    players = int(r["players"] or 0)
    entries = int(r["entry_cents"]) * players
    pool = int(r["prize_pool_cents"]) if r["status"] in ("running", "finished") else entries - int(entries * COMMISSION_BPS / 10000)
    return {"id": r["id"], "title": r["title"], "tc": r["tc"], "tc_name": TOUR_TC.get(r["tc"], (0, 0, r["tc"]))[2],
            "entry_cents": int(r["entry_cents"]), "max_players": int(r["max_players"]), "players": players,
            "status": r["status"], "start_at": _iso(r["start_at"]), "round": int(r["round"] or 0),
            "prize_pool_cents": max(pool, 0), "joined": bool(r["joined"]), "winner": r["winner_name"],
            "verified_only": bool(r.get("verified_only")), "league": league_info(r.get("league"))}


async def detail(tid: int, uid: str) -> dict:
    conn = await db_connect()
    try:
        t = await conn.fetchrow(
            """SELECT t.*, (SELECT COUNT(*) FROM tournament_players p WHERE p.tournament_id = t.id) AS players,
                      EXISTS(SELECT 1 FROM tournament_players p WHERE p.tournament_id = t.id AND p.tg_id = $2) AS joined,
                      u.username AS winner_name
               FROM tournaments t LEFT JOIN users u ON u.tg_id = t.winner_tg_id WHERE t.id = $1""", tid, uid)
        if not t:
            return {"ok": False, "error": "not_found"}
        players = await conn.fetch(
            """SELECT p.tg_id, p.seed, p.status, p.place, p.prize_cents, u.username, u.elo
               FROM tournament_players p LEFT JOIN users u ON u.tg_id = p.tg_id
               WHERE p.tournament_id = $1 ORDER BY p.seed NULLS LAST, u.elo DESC NULLS LAST""", tid)
        matches = await conn.fetch(
            """SELECT m.*, g.white_token, g.black_token, g.white_tg_id AS gw, g.black_tg_id AS gb, g.result AS game_result
               FROM tournament_matches m LEFT JOIN games g ON g.match_id = m.match_id
               WHERE m.tournament_id = $1 ORDER BY m.round, m.slot""", tid)
    finally:
        await db_release(conn)
    names = {p["tg_id"]: (p["username"] or f"ID {p['tg_id']}") for p in players}
    from app.core import trust
    bdg = await trust.badges(list(names))
    seeds = {p["tg_id"]: p["seed"] for p in players}
    total_rounds = (bracket_size(int(t["players"])) .bit_length() - 1) if t["status"] != "registration" else 0
    rounds: Dict[int, list] = {}
    my_game = None
    for m in matches:
        side = lambda x: {"id": x, "name": names.get(x, "—"), "seed": seeds.get(x), "badge": bdg.get(x)} if x else None
        rounds.setdefault(m["round"], []).append({
            "slot": m["slot"], "a": side(m["player_a"]), "b": side(m["player_b"]), "winner": m["winner_tg_id"],
            "status": m["status"], "games": int(m["games_played"] or 0), "note": m["note"]})
        if m["status"] == "playing" and uid in (m["gw"], m["gb"]) and m["game_result"] is None:
            from app.handlers.bot_handlers import game_link
            token = m["white_token"] if uid == m["gw"] else m["black_token"]
            opp = m["gb"] if uid == m["gw"] else m["gw"]
            my_game = {"url": game_link(m["match_id"], token=token), "opponent": names.get(opp, "—"),
                       "color": "white" if uid == m["gw"] else "black", "round": round_name(m["round"], total_rounds)}
    return {
        "ok": True, "tournament": _brief(t) | {"winner_id": t["winner_tg_id"], "total_rounds": total_rounds},
        "players": [{"id": p["tg_id"], "name": names[p["tg_id"]], "badge": bdg.get(p["tg_id"]), "elo": int(p["elo"] or 1200), "seed": p["seed"],
                     "status": p["status"], "place": p["place"], "prize_cents": int(p["prize_cents"] or 0)} for p in players],
        "rounds": [{"round": r, "name": round_name(r, total_rounds), "matches": ms} for r, ms in sorted(rounds.items())],
        "my_game": my_game,
        "prizes": prize_split(max(int(t["players"]), MIN_PLAYERS), _brief(t)["prize_pool_cents"]),
    }


# ---------------------------------------------------------------- ход турнира

async def start(tid: int) -> dict:
    async with _lock(tid):
        conn = await db_connect()
        try:
            t = await conn.fetchrow("SELECT * FROM tournaments WHERE id = $1", tid)
            if not t or t["status"] != "registration":
                return {"ok": False, "error": "not_registration"}
            players = await conn.fetch(
                """SELECT p.tg_id, COALESCE(u.elo, 1200) AS elo FROM tournament_players p
                   LEFT JOIN users u ON u.tg_id = p.tg_id WHERE p.tournament_id = $1
                   ORDER BY COALESCE(u.elo, 1200) DESC, p.joined_at""", tid)
        finally:
            await db_release(conn)
    if len(players) < MIN_PLAYERS:
        await cancel(tid, f"Турнир не состоялся: записалось меньше {MIN_PLAYERS} игроков")
        return {"ok": False, "error": "not_enough_players"}

    async with _lock(tid):
        fee = int(t["entry_cents"])
        entries = fee * len(players)
        commission = int(entries * COMMISSION_BPS / 10000)
        pool = entries - commission
        by_seed = {i + 1: p["tg_id"] for i, p in enumerate(players)}
        conn = await db_connect()
        try:
            async with conn.transaction():
                for seed, uid in by_seed.items():
                    await conn.execute("UPDATE users SET locked_cents = locked_cents - $1 WHERE tg_id = $2", fee, uid)
                    await _tx(conn, uid, "tournament_entry", fee, f"Взнос списан: {t['title']}", tid)
                    from app.core import trust
                    await trust.add_wagered(conn, [uid], fee)
                    await conn.execute("UPDATE tournament_players SET seed = $1, status = 'active' WHERE tournament_id = $2 AND tg_id = $3",
                                       seed, tid, uid)
                await conn.execute(
                    "UPDATE tournaments SET status = 'running', round = 1, prize_pool_cents = $1, fee_cents = $2, started_at = NOW() WHERE id = $3",
                    pool, commission, tid)
                from app.core import escrow
                await escrow.ledger(conn, "tournament_fee", commission, f"tour{tid}")
                for slot, (a, b) in enumerate(first_round(len(players))):
                    pa, pb = by_seed.get(a) if a else None, by_seed.get(b) if b else None
                    bye = not (pa and pb)
                    await conn.execute(
                        """INSERT INTO tournament_matches (tournament_id, round, slot, player_a, player_b, status, winner_tg_id, note)
                           VALUES ($1, 1, $2, $3, $4, $5, $6, $7)""",
                        tid, slot, pa, pb, "done" if bye else "pending", (pa or pb) if bye else None, "пропуск хода" if bye else None)
        finally:
            await db_release(conn)
    for uid in by_seed.values():
        await _notify(uid, f"🏆 Турнир «{t['title']}» начался! Участников: {len(players)}, призовой фонд {pool / 100:.2f}$.\n"
                           "Пары первого круга — в приложении. Ссылка на вашу партию придёт сюда.")
    await _launch_pending(tid)
    return {"ok": True}


async def _launch_pending(tid: int):
    """Создаёт партии для матчей круга, у которых их ещё нет."""
    async with _lock(tid):
        conn = await db_connect()
        try:
            t = await conn.fetchrow("SELECT * FROM tournaments WHERE id = $1", tid)
            pending = await conn.fetch(
                "SELECT * FROM tournament_matches WHERE tournament_id = $1 AND status = 'pending' AND round = $2",
                tid, t["round"])
            players = await conn.fetchval("SELECT COUNT(*) FROM tournament_players WHERE tournament_id = $1", tid)
        finally:
            await db_release(conn)
        total = bracket_size(int(players)).bit_length() - 1
        for m in pending:
            await _new_game(t, m, swap=False, round_title=round_name(m["round"], total))
    await _maybe_advance(tid)


async def _new_game(t, m, swap: bool, round_title: str):
    """Партия матча. Цвет в первой партии — у более высокого посева белые; переигровка — наоборот."""
    from app.handlers.bot_handlers import game_link
    from app.handlers.web_handlers import ACTIVE_MATCHES_IN_MEMORY
    from app.game.state import Match
    from aiogram.types import InlineKeyboardMarkup
    from app.core.keyboard_policy import open_button
    white, black = (m["player_a"], m["player_b"])
    if (int(m["games_played"] or 0) % 2 == 1) != swap:
        white, black = black, white
    mid, wt, bt = uuid.uuid4().hex[:8], uuid.uuid4().hex, uuid.uuid4().hex
    conn = await db_connect()
    try:
        async with conn.transaction():
            await conn.execute(
                """INSERT INTO games (match_id, white_tg_id, black_tg_id, fen, base_sec, inc_sec, stake_cents,
                                      ts_start, white_token, black_token, result, settled, tournament_id)
                   VALUES ($1, $2, $3, 'startpos', $4, $5, 0, NOW(), $6, $7, NULL, 0, $8)""",
                mid, white, black, int(t["base_sec"]), int(t["inc_sec"]), wt, bt, t["id"])
            await conn.execute(
                "UPDATE tournament_matches SET match_id = $1, status = 'playing', game_started_at = NOW() WHERE id = $2",
                mid, m["id"])
            names = {r["tg_id"]: r["username"] for r in await conn.fetch(
                "SELECT tg_id, username FROM users WHERE tg_id = ANY($1::text[])", [white, black])}
    finally:
        await db_release(conn)
    match = Match(mid=mid, base_sec=int(t["base_sec"]), inc_sec=int(t["inc_sec"]))
    match.white_tg, match.black_tg = white, black
    ACTIVE_MATCHES_IN_MEMORY[mid] = match
    replay = " (переигровка после ничьей)" if int(m["games_played"] or 0) else ""
    for uid, token, color, opp in ((white, wt, "белыми", black), (black, bt, "чёрными", white)):
        await _notify(uid, f"🏆 «{t['title']}» · {round_title}{replay}\nСоперник: {names.get(opp) or opp}. Вы играете {color}.\n"
                           f"Начните партию в течение {NO_SHOW_SEC // 60} минут, иначе засчитается неявка.",
                      InlineKeyboardMarkup(inline_keyboard=[[open_button("♟ Играть", game_link(mid, token=token))]]))


async def on_game_finished(match_id: str, result: str):
    """Вызывается из _finalize_game. result: white | black | draw."""
    conn = await db_connect()
    try:
        m = await conn.fetchrow(
            """SELECT m.*, g.white_tg_id AS gw, g.black_tg_id AS gb FROM tournament_matches m
               JOIN games g ON g.match_id = m.match_id WHERE m.match_id = $1 AND m.status = 'playing'""", match_id)
    finally:
        await db_release(conn)
    if not m:
        return
    winner = m["gw"] if result == "white" else m["gb"] if result == "black" else None
    await _resolve(m, winner, draw=(result == "draw"))


async def _resolve(m, winner: Optional[str], draw: bool = False, note: Optional[str] = None):
    tid = m["tournament_id"]
    async with _lock(tid):
        conn = await db_connect()
        try:
            t = await conn.fetchrow("SELECT * FROM tournaments WHERE id = $1", tid)
            cur = await conn.fetchrow("SELECT * FROM tournament_matches WHERE id = $1", m["id"])
            if t["status"] != "running" or cur["status"] != "playing" or cur["match_id"] != m["match_id"]:
                return
            games = int(cur["games_played"] or 0) + 1
            seeds = {r["tg_id"]: r["seed"] for r in await conn.fetch(
                "SELECT tg_id, seed FROM tournament_players WHERE tournament_id = $1", tid)}
            if draw and games < MAX_GAMES:
                await conn.execute("UPDATE tournament_matches SET games_played = $1 WHERE id = $2", games, m["id"])
                replay = True
            else:
                replay = False
                if winner is None:   # ничьи кончились или неявка обоих — проходит более высокий посев
                    a, b = cur["player_a"], cur["player_b"]
                    winner = a if (seeds.get(a) or 99) < (seeds.get(b) or 99) else b
                    note = note or ("ничьи — проходит более высокий посев" if draw else note)
                loser = cur["player_b"] if winner == cur["player_a"] else cur["player_a"]
                await conn.execute(
                    "UPDATE tournament_matches SET games_played = $1, status = 'done', winner_tg_id = $2, note = $3 WHERE id = $4",
                    games, winner, note, m["id"])
                await conn.execute("UPDATE tournament_players SET status = 'eliminated', out_round = $1 WHERE tournament_id = $2 AND tg_id = $3",
                                   cur["round"], tid, loser)
            players = await conn.fetchval("SELECT COUNT(*) FROM tournament_players WHERE tournament_id = $1", tid)
        finally:
            await db_release(conn)
    total = bracket_size(int(players)).bit_length() - 1
    if replay:
        conn = await db_connect()
        try:
            fresh = await conn.fetchrow("SELECT * FROM tournament_matches WHERE id = $1", m["id"])
        finally:
            await db_release(conn)
        await _new_game(t, fresh, swap=False, round_title=round_name(fresh["round"], total))
        return
    if cur["round"] < total:
        await _notify(loser, f"Турнир «{t['title']}»: вы выбыли ({round_name(cur['round'], total).lower()}). Спасибо за игру!")
        await _notify(winner, f"🏆 «{t['title']}»: вы прошли дальше! Ждём, пока закончатся остальные партии круга.")
    await _maybe_advance(tid)


async def _maybe_advance(tid: int):
    """Если все матчи круга сыграны — следующий круг или итоги."""
    async with _lock(tid):
        conn = await db_connect()
        try:
            t = await conn.fetchrow("SELECT * FROM tournaments WHERE id = $1", tid)
            if not t or t["status"] != "running":
                return
            r = int(t["round"])
            rows = await conn.fetch("SELECT * FROM tournament_matches WHERE tournament_id = $1 AND round = $2 ORDER BY slot", tid, r)
            if not rows or any(x["status"] != "done" for x in rows):
                return
            players = await conn.fetchval("SELECT COUNT(*) FROM tournament_players WHERE tournament_id = $1", tid)
            total = bracket_size(int(players)).bit_length() - 1
            if r >= total:
                finish = rows[0]
            else:
                finish = None
                async with conn.transaction():
                    await conn.execute("UPDATE tournaments SET round = $1 WHERE id = $2", r + 1, tid)
                    for k in range(len(rows) // 2):
                        a, b = rows[2 * k]["winner_tg_id"], rows[2 * k + 1]["winner_tg_id"]
                        await conn.execute(
                            "INSERT INTO tournament_matches (tournament_id, round, slot, player_a, player_b, status) VALUES ($1, $2, $3, $4, $5, 'pending')",
                            tid, r + 1, k, a, b)
        finally:
            await db_release(conn)
    if finish:
        await _finish(tid, finish)
    else:
        await _launch_pending(tid)


async def _finish(tid: int, final):
    async with _lock(tid):
        conn = await db_connect()
        try:
            async with conn.transaction():
                t = await conn.fetchrow("SELECT * FROM tournaments WHERE id = $1 FOR UPDATE", tid)
                if t["status"] != "running":
                    return
                players = await conn.fetchval("SELECT COUNT(*) FROM tournament_players WHERE tournament_id = $1", tid)
                total = bracket_size(int(players)).bit_length() - 1
                prizes = prize_split(int(players), int(t["prize_pool_cents"]))
                winner = final["winner_tg_id"]
                runner = final["player_b"] if winner == final["player_a"] else final["player_a"]
                semis = [r["tg_id"] for r in await conn.fetch(
                    "SELECT tg_id FROM tournament_players WHERE tournament_id = $1 AND status = 'eliminated' AND out_round = $2",
                    tid, total - 1)] if total >= 2 else []
                places = [(winner, 1), (runner, 2)] + ([(s, 3) for s in semis] if 3 in prizes else [])
                from app.core import escrow
                for uid, place in places:
                    cents = prizes.get(place, 0)
                    if cents > 0:   # приз — сначала на проверке античитом (app/core/escrow.py), как выигрыш партии
                        await escrow.hold_in(conn, f"tour{tid}:{uid}", uid, None, 0, cents, kind="tournament", tournament_id=tid,
                                             comment=f"Приз за {place}-е место: {t['title']} — на проверке")
                    await conn.execute(
                        "UPDATE tournament_players SET place = $1, prize_cents = $2, status = CASE WHEN $1 = 1 THEN 'winner' ELSE status END "
                        "WHERE tournament_id = $3 AND tg_id = $4", place, cents, tid, uid)
                await conn.execute("UPDATE tournaments SET status = 'finished', winner_tg_id = $1, finished_at = NOW() WHERE id = $2",
                                   winner, tid)
                everyone = [r["tg_id"] for r in await conn.fetch("SELECT tg_id FROM tournament_players WHERE tournament_id = $1", tid)]
                wname = await conn.fetchval("SELECT username FROM users WHERE tg_id = $1", winner)
        finally:
            await db_release(conn)
    prize_of = dict(places)
    for uid in everyone:
        place = prize_of.get(uid)
        extra = (f"\nВаше место: {place}, приз {prizes.get(place, 0) / 100:.2f}$ — после проверки партий придёт на баланс."
                 if place and prizes.get(place) else "")
        await _notify(uid, f"🏆 Турнир «{t['title']}» завершён. Победитель: {wname or winner}!{extra}")


# ---------------------------------------------------------------- планировщик

async def tick():
    """Старт турниров по времени и неявки на партии."""
    conn = await db_connect()
    try:
        due = [r["id"] for r in await conn.fetch(
            "SELECT id FROM tournaments WHERE status = 'registration' AND start_at <= NOW()")]
        stale = await conn.fetch(
            """SELECT m.* FROM tournament_matches m JOIN games g ON g.match_id = m.match_id
               WHERE m.status = 'playing' AND g.result IS NULL AND COALESCE(g.pgn, '') = ''
                 AND m.game_started_at < NOW() - make_interval(secs => $1)""", NO_SHOW_SEC)
    finally:
        await db_release(conn)
    for tid in due:
        try:
            await start(tid)
        except Exception as e:
            print(f"[Tournament] Ошибка старта {tid}: {e}")
    for m in stale:
        await _no_show(m)


async def _no_show(m):
    from app.handlers.web_handlers import ACTIVE_MATCHES_IN_MEMORY
    from app.game.logic import _abort_match
    from app.instances import bot
    match = ACTIVE_MATCHES_IN_MEMORY.get(m["match_id"])
    if match and match.is_running:
        return  # партия уже идёт
    conn = await db_connect()
    try:
        g = await conn.fetchrow("SELECT white_tg_id, black_tg_id FROM games WHERE match_id = $1", m["match_id"])
    finally:
        await db_release(conn)
    present = None
    if match:
        if match.white_connected and not match.black_connected:
            present = g["white_tg_id"]
        elif match.black_connected and not match.white_connected:
            present = g["black_tg_id"]
        await _abort_match(match, reason="no_show", bot_instance=None, matches_dict=ACTIVE_MATCHES_IN_MEMORY)
    else:
        conn = await db_connect()
        try:
            await conn.execute("UPDATE games SET result = 'aborted', settled = 1, ts_end = NOW() WHERE match_id = $1 AND result IS NULL",
                               m["match_id"])
        finally:
            await db_release(conn)
    await _resolve(m, present, note="неявка соперника" if present else "неявка обоих — проходит более высокий посев")


async def scheduler_loop():
    await asyncio.sleep(10)
    while True:
        try:
            await tick()
        except Exception as e:
            print(f"[Tournament] Ошибка планировщика: {e}")
        await asyncio.sleep(TICK_SEC)


# ---------------------------------------------------------------- уведомления

async def _notify(uid, text, markup=None):
    if not uid:
        return
    from app.instances import bot
    try:
        await bot.send_message(int(uid), text, reply_markup=markup)
    except Exception as e:
        print(f"[Tournament] Не удалось уведомить {uid}: {e}")


def _fits(t, elo) -> bool:
    lg = league_info(t.get("league"))
    if not lg:
        return True
    from app.core.rating import level_of
    return lg["from"] <= level_of(int(elo or 1000)) <= lg["to"]


async def _announce(tid: int):
    """Анонс нового турнира всем игрокам (не быстрее ~20 сообщений в секунду)."""
    from aiogram.types import InlineKeyboardMarkup
    from app.core.keyboard_policy import open_button, app_url
    conn = await db_connect()
    try:
        t = await conn.fetchrow("SELECT * FROM tournaments WHERE id = $1", tid)
        users = [r["tg_id"] for r in await conn.fetch(
            "SELECT tg_id, elo FROM users WHERE COALESCE(is_banned, 0) = 0 AND tg_id ~ '^[0-9]+$'")
            if _fits(t, r["elo"])]   # анонс — только тем, кто проходит в лигу
    finally:
        await db_release(conn)
    kb = InlineKeyboardMarkup(inline_keyboard=[[open_button("🏆 Записаться", app_url(f"tournament-{tid}"))]])
    lg = league_info(t.get("league"))
    text = (f"🏆 Новый турнир «{t['title']}»" + (f" · лига {lg['name']} ({lg['from']}–{lg['to']} уровень)" if lg else "") +
            f"\n{TOUR_TC[t['tc']][2]} · олимпийская система · до {t['max_players']} игроков\n"
            f"Взнос {int(t['entry_cents']) / 100:.2f}$, призы из фонда взносов. Старт {t['start_at'].astimezone(MSK):%d.%m в %H:%M} по Москве.")
    for uid in users:
        await _notify(uid, text, kb)
        await asyncio.sleep(0.05)
