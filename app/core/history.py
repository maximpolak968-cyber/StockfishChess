"""
История своих партий и разбор ошибок.

Игрок нажимает «Разобрать» — партию сразу берёт быстрый разбор (review.py), ждать проверку античита не нужно.
Если проверка успела раньше, показываем её оценки: второй раз движок не запускается.

Игрок видит только свои завершённые партии и только шахматное содержание: оценку, лучший ход, ошибки.
Ничего из выводов античита (счётчик подозрений, признаки) сюда не попадает.
"""
import asyncio
import io
import json
import time
from typing import Dict, List, Optional

import chess
import chess.pgn

from app.core.report import MARKS, build, mark_of
from app.core.database import db_connect, db_release

PAGE = 20
DAILY_REQUESTS = 30          # столько партий в сутки можно отправить на разбор самому
MIN_PLIES = 6                # короче разбирать нечего
PROGRESS: Dict[str, int] = {}    # готовность разборов, которые идут сейчас, в процентах


async def ensure_schema(conn):
    await conn.execute("""CREATE TABLE IF NOT EXISTS game_review (
        match_id TEXT PRIMARY KEY REFERENCES games(match_id) ON DELETE CASCADE,
        status TEXT NOT NULL DEFAULT 'pending', data JSONB, requested_by TEXT, attempts INTEGER NOT NULL DEFAULT 0,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
    await conn.execute("ALTER TABLE game_review ADD COLUMN IF NOT EXISTS mined BOOLEAN NOT NULL DEFAULT FALSE")   # из партии уже взяли задачи
    await conn.execute("""CREATE TABLE IF NOT EXISTS mistake_fixed (
        tg_id TEXT NOT NULL, match_id TEXT NOT NULL, ply SMALLINT NOT NULL, fixed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (tg_id, match_id, ply))""")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_game_review_todo ON game_review(created_at) WHERE status IN ('pending', 'processing')")


# ---------------------------------------------------------------- разбор

def pack(move_data: List[Dict]) -> List[list]:
    """Из результата анализатора — [оценка до хода глазами ходящего, потеря в сантипешках, лучший ход,
    лучшая линия, ответ соперника на сделанный ход, три лучших хода с оценками]."""
    return [[m.get("eval"), m.get("cpl"), m.get("best_uci"), m.get("line") or [], m.get("reply") or [], m.get("alts") or []] for m in move_data]


def _has_lines(data) -> bool:
    """Разборы до появления тренера линий не хранили — их можно заказать заново."""
    return bool(data) and all(len(r) > 3 for r in data)


async def save(conn, match_id: str, move_data: List[Dict], asked: bool = False) -> None:
    """asked — разбор по просьбе игрока. Проверка античита готовый разбор не меняет: игрок его уже видел."""
    await conn.execute(
        """INSERT INTO game_review (match_id, status, data) VALUES ($1, 'done', $2::jsonb)
           ON CONFLICT (match_id) DO UPDATE SET status = 'done', data = EXCLUDED.data, mined = FALSE
           WHERE $3 OR game_review.status <> 'done' OR COALESCE(jsonb_array_length(game_review.data->0), 0) < 6""",
        match_id, json.dumps(pack(move_data)), asked)


# ---------------------------------------------------------------- для приложения

_SELECT = """SELECT g.match_id, g.white_tg_id, g.black_tg_id, g.result, g.base_sec, g.inc_sec, g.stake_cents, g.pgn,
                    g.end_reason, g.bot_level, COALESCE(g.is_bot_game, FALSE) AS bot, g.white_elo_delta, g.black_elo_delta,
                    COALESCE(g.ts_end, g.ts_start) AS at, uw.username AS w_name, ub.username AS b_name,
                    r.status AS review, q.status AS queued, r.data AS data
             FROM games g
             LEFT JOIN users uw ON uw.tg_id = g.white_tg_id
             LEFT JOIN users ub ON ub.tg_id = g.black_tg_id
             LEFT JOIN game_review r ON r.match_id = g.match_id
             LEFT JOIN analysis_queue q ON q.match_id = g.match_id
             WHERE (g.white_tg_id = $1 OR g.black_tg_id = $1) AND g.result IS NOT NULL"""


def _review_state(r) -> str:
    if r["review"] in ("pending", "processing"):
        return "pending"
    if r["review"] == "done" or r["queued"] == "done":
        return "done"
    return "none"                # партия ждёт проверку — игроку ждать её незачем, он может разобрать сразу


def _card(r, uid: str) -> Dict:
    white = r["white_tg_id"] == uid
    res = r["result"]
    outcome = ("win" if (res == "white") == white else "loss") if res in ("white", "black") else "draw" if res == "draw" else "aborted"
    name = "Stockfish" + (f" · уровень {r['bot_level']}" if r["bot_level"] else "") if r["bot"] else (r["b_name"] if white else r["w_name"]) or "Игрок"
    return {"match_id": r["match_id"], "color": "w" if white else "b", "opponent": name, "is_bot": bool(r["bot"]), "outcome": outcome,
            "tc": f"{(r['base_sec'] or 0) // 60}+{r['inc_sec'] or 0}", "stake_cents": int(r["stake_cents"] or 0),
            "elo_delta": r["white_elo_delta"] if white else r["black_elo_delta"],
            "at": r["at"].isoformat() if r["at"] else None, "review": _review_state(r)}


async def games(uid: str, page: int = 0) -> Dict:
    page = max(0, min(500, int(page)))
    conn = await db_connect()
    try:
        rows = await conn.fetch(
            _SELECT + " AND COALESCE(g.pgn, '') <> '' ORDER BY COALESCE(g.ts_end, g.ts_start) DESC, g.match_id LIMIT $2 OFFSET $3",
            uid, PAGE + 1, page * PAGE)
    finally:
        await db_release(conn)
    return {"ok": True, "items": [_card(r, uid) for r in rows[:PAGE]], "more": len(rows) > PAGE}


async def game(uid: str, match_id: str, admin: bool = False) -> Dict:
    """admin — чужая партия глазами белых (с ботом — глазами игрока), только для просмотра."""
    conn = await db_connect()
    try:
        if admin:
            uid = await conn.fetchval("SELECT COALESCE(white_tg_id, black_tg_id) FROM games WHERE match_id = $1", match_id) or ""
        r = await conn.fetchrow(_SELECT + " AND g.match_id = $2", uid, match_id)
        if not r:
            return {"ok": False, "error": "not_found"}
        data = r["data"] if r["review"] == "done" else None
        data = json.loads(data) if isinstance(data, str) else data
        if data is None and r["queued"] == "done":
            # Разобрана до появления этого раздела: оценки есть, лучший ход не сохранялся
            data = [[m["eval_before"], m["cpl"], None] for m in await conn.fetch(
                "SELECT eval_before, cpl FROM game_moves WHERE match_id = $1 ORDER BY move_number, color DESC", match_id)]
        fixed = {x["ply"] for x in await conn.fetch("SELECT ply FROM mistake_fixed WHERE tg_id = $1 AND match_id = $2", uid, match_id)}
    finally:
        await db_release(conn)
    card = _card(r, uid)
    if admin:
        names = [r["w_name"] or ("Stockfish" if r["bot"] else "Игрок"), r["b_name"] or ("Stockfish" if r["bot"] else "Игрок")]
        card.update(admin=True, names=names)
    # много шахматных расчётов: в отдельном потоке, чтобы не тормозить идущие партии
    body = await asyncio.to_thread(build, r["pgn"], data, card["color"], card["outcome"], r["end_reason"] or "")
    for i in fixed:
        if 0 < i <= len(body["plies"]):
            body["plies"][i - 1]["fixed"] = True
    if admin:
        for p in body["plies"]:           # переходить за игрока админ не может
            p.pop("dests", None)
            p.pop("hints", None)
    if card["review"] == "done" and not body["reviewed"]:
        card["review"] = "none"
    return {"ok": True, **card, "reason": r["end_reason"], **body, "can_request": len(body["plies"]) >= MIN_PLIES,
            "old": body["reviewed"] and not _has_lines(data)}


# ---------------------------------------------------------------- переходить и работа над ошибками

GOOD_LOSS = 6.0        # ход не хуже лучшего больше чем на столько процентов шансов — тоже верный


async def retry(uid: str, match_id: str, ply: int, uci: str) -> Dict:
    """Игрок ищет ход лучше на месте своей ошибки. Только в своих законченных и разобранных партиях."""
    from app.core import coach
    from app.core.anticheat_rules import win_chance
    conn = await db_connect()
    try:
        r = await conn.fetchrow(_SELECT + " AND g.match_id = $2", uid, match_id)
    finally:
        await db_release(conn)
    data = r and r["review"] == "done" and (json.loads(r["data"]) if isinstance(r["data"], str) else r["data"])
    if not data or not _has_lines(data):
        return {"ok": False, "error": "not_found"}
    moves = list(chess.pgn.read_game(io.StringIO(r["pgn"] or "")).mainline_moves())
    mine = chess.WHITE if r["white_tg_id"] == uid else chess.BLACK
    if not 1 <= ply <= min(len(moves), len(data)):
        return {"ok": False, "error": "not_found"}
    board = chess.Board()
    for m in moves[:ply - 1]:
        board.push(m)
    row = data[ply - 1]
    if board.turn != mine or row[0] is None or row[1] is None or not mark_of(win_chance(row[0]) - win_chance(row[0] - row[1])):
        return {"ok": False, "error": "not_found"}
    mv = coach.parse(board, uci)
    if not mv:
        return {"ok": True, "result": "illegal"}
    after = board.copy(stack=False)
    san = board.san(mv)
    after.push(mv)
    out = {"ok": True, "played": {"san": san, "from": uci[:2], "to": uci[2:4], "fen": after.board_fen()}}
    if mv == moves[ply - 1]:
        return {**out, "result": "same", "text": f"{{{san}}} уже был в партии. Попробуйте другой ход.", "reply": coach.view_line(after, row[4], 1)}
    known = {u: cp for u, cp in row[5]}
    best_cp = row[0]
    if mv.uci() in known:
        cp, reply = known[mv.uci()], []
    else:
        if not coach.allowed(uid):
            return {"ok": False, "error": "rate_limited"}
        j = await coach.judge(board, mv)
        if not j:
            return {"ok": False, "error": "engine_busy"}
        cp, reply = j["cp"], j["reply"]
    loss = win_chance(best_cp) - win_chance(cp)
    if after.is_checkmate() or loss <= GOOD_LOSS:
        conn = await db_connect()
        try:
            await conn.execute("INSERT INTO mistake_fixed (tg_id, match_id, ply) VALUES ($1, $2, $3) ON CONFLICT DO NOTHING", uid, match_id, ply)
        finally:
            await db_release(conn)
        is_best = mv.uci() == row[2]
        why = coach.why_good(board, row[3] if is_best else [mv.uci()] + reply, True, coach.stops(board, moves[ply - 1], row[4], mv))
        return {**out, "result": "best" if is_best else "good",
                "text": why if is_best else why + f" Движок чуть выше ставит {{{board.san(chess.Move.from_uci(row[2]))}}}, но ваш ход тоже хорош."}
    if not reply:                    # ход из тройки движка, но заметно слабее лучшего: узнаем, чем он плох
        j = await coach.judge(board, mv) if coach.allowed(uid) else None
        reply = j["reply"] if j else []
    return {**out, "result": "wrong", "text": coach.why_bad(board, mv, reply, row[3], win_chance(best_cp), win_chance(cp)),
            "reply": coach.view_line(after, reply, 1)}


async def my_mistakes(uid: str, limit: int = 20) -> List[dict]:
    """Свои ошибки и зевки из последних разобранных партий, которые ещё не исправлены."""
    from app.core.anticheat_rules import win_chance
    conn = await db_connect()
    try:
        rows = await conn.fetch(_SELECT + " AND r.status = 'done' ORDER BY COALESCE(g.ts_end, g.ts_start) DESC LIMIT 15", uid)
        fixed = {(x["match_id"], x["ply"]) for x in await conn.fetch("SELECT match_id, ply FROM mistake_fixed WHERE tg_id = $1", uid)}
    finally:
        await db_release(conn)
    out = []
    for r in rows:
        data = json.loads(r["data"]) if isinstance(r["data"], str) else r["data"]
        if not _has_lines(data):
            continue
        mine = 0 if r["white_tg_id"] == uid else 1
        for i, row in enumerate(data):
            if i % 2 == mine and row[0] is not None and row[1] is not None and row[2] and (r["match_id"], i + 1) not in fixed \
                    and win_chance(row[0]) - win_chance(row[0] - row[1]) >= MARKS[1][0]:
                out.append({"match_id": r["match_id"], "ply": i + 1})
    return out[:limit]


async def request(uid: str, match_id: str) -> Dict:
    """Игрок просит разобрать партию, которую проверка пропустила."""
    g = await game(uid, match_id)
    if not g["ok"]:
        return g
    if g["review"] != "none" and not g["old"]:
        return {"ok": True, "review": g["review"]}
    if not g["can_request"]:
        return {"ok": False, "error": "game_too_short"}
    conn = await db_connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"review:{uid}")
            used = await conn.fetchval(
                "SELECT COUNT(*) FROM game_review WHERE requested_by = $1 AND created_at > NOW() - INTERVAL '24 hours'", uid)
            if used >= DAILY_REQUESTS:
                return {"ok": False, "error": "review_limit"}
            await conn.execute(
                """INSERT INTO game_review (match_id, status, requested_by) VALUES ($1, 'pending', $2)
                   ON CONFLICT (match_id) DO UPDATE SET status = 'pending', attempts = 0, requested_by = $2, created_at = NOW()
                   WHERE game_review.status <> 'processing'""", match_id, uid)
    finally:
        await db_release(conn)
    _wake_event().set()
    return {"ok": True, "review": "pending"}


async def progress(uid: str, match_id: str) -> Dict:
    """Готовность разбора — приложение спрашивает раз в секунду, поэтому ответ лёгкий."""
    conn = await db_connect()
    try:
        r = await conn.fetchrow(
            """SELECT r.status, (SELECT COUNT(*) FROM game_review x WHERE x.status IN ('pending', 'processing')
                                 AND x.match_id <> r.match_id AND x.created_at < r.created_at) AS ahead
               FROM game_review r JOIN games g ON g.match_id = r.match_id
               WHERE r.match_id = $2 AND (g.white_tg_id = $1 OR g.black_tg_id = $1)""", uid, match_id)
    finally:
        await db_release(conn)
    if not r:
        return {"ok": False, "error": "not_found"}
    return {"ok": True, "status": r["status"], "percent": PROGRESS.get(match_id, 0), "ahead": r["ahead"] if r["status"] == "pending" else 0}


_wake: Optional[asyncio.Event] = None


def _wake_event() -> asyncio.Event:
    global _wake
    if _wake is None:
        _wake = asyncio.Event()
    return _wake


async def review_worker() -> None:
    """Разборы по просьбе игроков, по одному, сразу как попросили."""
    from app.core import review
    while True:
        try:
            _wake_event().clear()
            t0 = time.monotonic()
            async with review.foreground():
                again = await work_one()
            if again:            # под потоком просьб выплаты всё равно должны двигаться: проверке — столько же времени
                if await _money_waits():
                    await asyncio.sleep(time.monotonic() - t0)
                continue
        except Exception as e:
            print(f"[Review] Ошибка воркера: {type(e).__name__}: {e}")
            await asyncio.sleep(3)
        try:
            await asyncio.wait_for(_wake_event().wait(), 20)
        except asyncio.TimeoutError:
            pass


async def _money_waits() -> bool:
    conn = await db_connect()
    try:
        return await conn.fetchval(
            """SELECT EXISTS (SELECT 1 FROM analysis_queue q JOIN games g ON g.match_id = q.match_id WHERE q.status IN ('pending', 'processing')
                              AND (COALESCE(g.stake_cents, 0) > 0 OR g.tournament_id IS NOT NULL))""")
    finally:
        await db_release(conn)


async def work_one() -> bool:
    """Разобрать одну партию по просьбе игрока. False — просьб нет."""
    from app.core import review
    conn = await db_connect()
    try:
        job = await conn.fetchrow(
            """UPDATE game_review r SET status = 'processing', attempts = r.attempts + 1 FROM games g
               WHERE g.match_id = r.match_id AND r.match_id = (
                   SELECT match_id FROM game_review WHERE status = 'pending' ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED)
               RETURNING r.match_id, r.attempts, g.pgn""")
    finally:
        await db_release(conn)
    if not job:
        return False
    mid = job["match_id"]
    try:
        moves = await review.analyze(job["pgn"] or "", lambda p: PROGRESS.__setitem__(mid, p))
        conn = await db_connect()
        try:
            if moves:
                await save(conn, mid, moves, asked=True)
            else:
                await conn.execute("UPDATE game_review SET status = $2 WHERE match_id = $1", mid, "pending" if job["attempts"] < 3 else "failed")
        finally:
            await db_release(conn)
    finally:
        PROGRESS.pop(mid, None)
    return True


async def reset_stuck() -> None:
    """После перезапуска сервера недоделанные разборы начинаем заново."""
    conn = await db_connect()
    try:
        await conn.execute("UPDATE game_review SET status = 'pending' WHERE status = 'processing'")
    finally:
        await db_release(conn)
