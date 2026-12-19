"""
История своих партий и разбор ошибок.

Разбор берётся из той же проверки Stockfish, что и античит: отдельно движок второй раз не запускается.
Партии, которые проверка пропускает (с ботом, слишком короткие, сыгранные до появления разбора), игрок
может отправить на разбор сам — они идут в последнюю очередь, когда нет партий на проверку.

Игрок видит только свои завершённые партии и только шахматное содержание: оценку, лучший ход, ошибки.
Ничего из выводов античита (счётчик подозрений, признаки) сюда не попадает.
"""
import io
import json
import math
from typing import Dict, List, Optional

import chess
import chess.pgn

from app.core.database import db_connect, db_release

PAGE = 20
DAILY_REQUESTS = 10          # столько партий в сутки можно отправить на разбор самому
MIN_PLIES = 6                # короче разбирать нечего
# Потеря шансов на победу за ход, в процентных пунктах (пороги Lichess)
MARKS = ((15.0, "blunder"), (10.0, "mistake"), (5.0, "inaccuracy"))


async def ensure_schema(conn):
    await conn.execute("""CREATE TABLE IF NOT EXISTS game_review (
        match_id TEXT PRIMARY KEY REFERENCES games(match_id) ON DELETE CASCADE,
        status TEXT NOT NULL DEFAULT 'pending', data JSONB, requested_by TEXT, attempts INTEGER NOT NULL DEFAULT 0,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_game_review_todo ON game_review(created_at) WHERE status IN ('pending', 'processing')")


# ---------------------------------------------------------------- разбор

def mark_of(loss: float) -> Optional[str]:
    return next((name for lim, name in MARKS if loss >= lim), None)


def pack(move_data: List[Dict]) -> List[list]:
    """Из результата анализатора — [оценка до хода глазами ходящего, потеря в сантипешках, лучший ход]."""
    return [[m.get("eval"), m.get("cpl"), m.get("best_uci")] for m in move_data]


async def save(conn, match_id: str, move_data: List[Dict]) -> None:
    await conn.execute(
        """INSERT INTO game_review (match_id, status, data) VALUES ($1, 'done', $2::jsonb)
           ON CONFLICT (match_id) DO UPDATE SET status = 'done', data = EXCLUDED.data""", match_id, json.dumps(pack(move_data)))


def accuracy(losses: List[float]) -> Optional[int]:
    """Точность игры 0–100 % — формула Lichess по средней потере шансов каждого хода."""
    if not losses:
        return None
    xs = [max(0.0, min(100.0, 103.1668 * math.exp(-0.04354 * x) - 3.1669)) for x in losses]
    return round(sum(xs) / len(xs))


def build(pgn: str, data: Optional[List[list]]) -> Dict:
    """Ходы партии с позициями; если есть разбор — с оценками, ошибками и лучшими ходами."""
    from app.core.anticheat_rules import win_chance
    game = chess.pgn.read_game(io.StringIO(pgn or ""))
    board = game.board() if game else chess.Board()
    plies, losses = [], {"w": [], "b": []}
    counts = {c: {"blunder": 0, "mistake": 0, "inaccuracy": 0} for c in "wb"}
    for i, mv in enumerate(game.mainline_moves() if game else []):
        side = "w" if board.turn else "b"
        p = {"san": board.san(mv), "from": chess.square_name(mv.from_square), "to": chess.square_name(mv.to_square), "side": side}
        row = data[i] if data and i < len(data) else None
        if row and row[0] is not None and row[1] is not None:
            before, after = win_chance(row[0]), win_chance(row[0] - row[1])
            loss = max(0.0, before - after)
            losses[side].append(loss)
            p["win"] = [round(before), round(after)]                    # шансы того, кто ходил: до и после
            p["white"] = round(after if side == "w" else 100 - after)   # шансы белых после хода — для шкалы
            mark = mark_of(loss)
            if mark:
                counts[side][mark] += 1
                p["mark"] = mark
                if row[2] and row[2] != mv.uci():
                    try:
                        best = chess.Move.from_uci(row[2])
                        if best in board.legal_moves:
                            p["best"] = {"san": board.san(best), "from": row[2][:2], "to": row[2][2:4]}
                    except ValueError:
                        pass
        board.push(mv)
        p["fen"] = board.fen().split(" ")[0]
        if board.is_check():
            p["check"] = chess.square_name(board.king(board.turn))
        plies.append(p)
    reviewed = bool(losses["w"] or losses["b"])
    return {"plies": plies, "reviewed": reviewed,
            "summary": {c: {"accuracy": accuracy(losses[c]), **counts[c]} for c in "wb"} if reviewed else None}


# ---------------------------------------------------------------- для приложения

_SELECT = """SELECT g.match_id, g.white_tg_id, g.black_tg_id, g.result, g.base_sec, g.inc_sec, g.stake_cents, g.pgn,
                    g.end_reason, g.bot_level, COALESCE(g.is_bot_game, FALSE) AS bot, g.white_elo_delta, g.black_elo_delta,
                    COALESCE(g.ts_end, g.ts_start) AS at, uw.username AS w_name, ub.username AS b_name,
                    r.status AS review, q.status AS queued
             FROM games g
             LEFT JOIN users uw ON uw.tg_id = g.white_tg_id
             LEFT JOIN users ub ON ub.tg_id = g.black_tg_id
             LEFT JOIN game_review r ON r.match_id = g.match_id
             LEFT JOIN analysis_queue q ON q.match_id = g.match_id
             WHERE (g.white_tg_id = $1 OR g.black_tg_id = $1) AND g.result IS NOT NULL"""


def _review_state(r) -> str:
    if r["review"] == "done" or r["queued"] == "done":
        return "done"
    if r["review"] in ("pending", "processing") or r["queued"] in ("pending", "processing"):
        return "pending"
    return "none"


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


async def game(uid: str, match_id: str) -> Dict:
    conn = await db_connect()
    try:
        r = await conn.fetchrow(_SELECT + " AND g.match_id = $2", uid, match_id)
        if not r:
            return {"ok": False, "error": "not_found"}
        data = await conn.fetchval("SELECT data FROM game_review WHERE match_id = $1 AND status = 'done'", match_id)
        data = json.loads(data) if isinstance(data, str) else data
        if data is None and r["queued"] == "done":
            # Разобрана до появления этого раздела: оценки есть, лучший ход не сохранялся
            data = [[m["eval_before"], m["cpl"], None] for m in await conn.fetch(
                "SELECT eval_before, cpl FROM game_moves WHERE match_id = $1 ORDER BY move_number, color DESC", match_id)]
    finally:
        await db_release(conn)
    body = build(r["pgn"], data)
    card = _card(r, uid)
    if card["review"] == "done" and not body["reviewed"]:
        card["review"] = "none"
    return {"ok": True, **card, "reason": r["end_reason"], **body, "can_request": len(body["plies"]) >= MIN_PLIES}


async def request(uid: str, match_id: str) -> Dict:
    """Игрок просит разобрать партию, которую проверка пропустила."""
    g = await game(uid, match_id)
    if not g["ok"]:
        return g
    if g["review"] != "none":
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
                   WHERE game_review.status <> 'done' OR game_review.data IS NULL""", match_id, uid)
    finally:
        await db_release(conn)
    return {"ok": True, "review": "pending"}


async def work_one() -> bool:
    """Разобрать одну партию по просьбе игрока. Вызывает воркер анализа, когда основная очередь пуста."""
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
    from app.core import analysis
    _, _, moves = await analysis.analyze_game_cpl(job["pgn"] or "")
    conn = await db_connect()
    try:
        if moves:
            await save(conn, job["match_id"], moves)
        else:
            await conn.execute("UPDATE game_review SET status = $2 WHERE match_id = $1", job["match_id"],
                               "pending" if job["attempts"] < 3 else "failed")
    finally:
        await db_release(conn)
    return True


async def reset_stuck() -> None:
    """После перезапуска сервера недоделанные разборы начинаем заново."""
    conn = await db_connect()
    try:
        await conn.execute("UPDATE game_review SET status = 'pending' WHERE status = 'processing'")
    finally:
        await db_release(conn)
