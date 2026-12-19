"""
Задачи на каждый день: лёгкая, средняя и трудная, у всех игроков одинаковые. Новые — в полночь по Москве.

Задачи лежат в app/data/puzzles.json. Сделаны из настоящих партий, каждый ход решения проверен
Stockfish: сильный ход в позиции один (tools/make_puzzles.py).

Ответ проверяет сервер, решение заранее в приложение не отправляется. Ошибся — можно пробовать дальше,
но «без ошибок» уже не будет. Серия — сколько дней подряд решена хотя бы одна задача. Денег за задачи нет.
"""
import datetime
import hashlib
import json
import os
from functools import lru_cache
from typing import Dict, List, Optional

import chess

from app.core.database import db_connect, db_release

PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "puzzles.json")
LEVELS = ("easy", "medium", "hard")
MSK = datetime.timezone(datetime.timedelta(hours=3))
EPOCH = datetime.date(2026, 12, 1)


async def ensure_schema(conn):
    await conn.execute("""CREATE TABLE IF NOT EXISTS puzzle_progress (
        tg_id TEXT NOT NULL, day DATE NOT NULL, n SMALLINT NOT NULL, puzzle_id TEXT NOT NULL,
        step SMALLINT NOT NULL DEFAULT 0, mistakes INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'open',
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), PRIMARY KEY (tg_id, day, n))""")


@lru_cache(maxsize=1)
def _pool() -> Dict[str, List[dict]]:
    """Порядок перемешан, но постоянен: одна и та же задача не вернётся, пока не пройдут все."""
    with open(PATH, encoding="utf-8") as f:
        items = json.load(f)
    order = lambda x: hashlib.sha1(("order" + x["id"]).encode()).hexdigest()
    return {lv: sorted((x for x in items if x["level"] == lv), key=order) for lv in LEVELS}


def today(now: Optional[datetime.datetime] = None) -> datetime.date:
    return (now or datetime.datetime.now(datetime.timezone.utc)).astimezone(MSK).date()


def of_day(day: datetime.date) -> List[dict]:
    i, pool = (day - EPOCH).days, _pool()
    return [pool[lv][i % len(pool[lv])] for lv in LEVELS]


def _board(p: dict, step: int) -> chess.Board:
    """Позиция после step верных ходов игрока и ответов на них."""
    b = chess.Board(p["fen"])
    for u in p["line"][:step * 2]:
        b.push_uci(u)
    return b


def _moves(p: dict) -> int:
    return (len(p["line"]) + 1) // 2


def _dests(b: chess.Board) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = {}
    for m in b.legal_moves:
        to = out.setdefault(chess.square_name(m.from_square), [])
        if chess.square_name(m.to_square) not in to:
            to.append(chess.square_name(m.to_square))
    return out


def _solution(p: dict) -> List[dict]:
    b, out = chess.Board(p["fen"]), []
    for u in p["line"]:
        m = chess.Move.from_uci(u)
        row = {"san": b.san(m), "from": u[:2], "to": u[2:4], "side": "w" if b.turn else "b"}
        b.push(m)
        out.append({**row, "fen": b.board_fen()})
    return out


def _view(p: dict, n: int, row) -> dict:
    step, status = (row["step"], row["status"]) if row else (0, "new")
    b = _board(p, step if status not in ("solved", "shown") else 0)
    done = status in ("solved", "shown")
    last = p["last"] if done or not step else p["line"][step * 2 - 1]
    v = {"n": n, "id": p["id"], "level": LEVELS[n], "status": status, "mistakes": row["mistakes"] if row else 0,
         "side": "w" if chess.Board(p["fen"]).turn else "b", "moves": _moves(p), "mate": bool(p["mate"]), "step": 0 if done else step,
         "fen": b.board_fen(), "last": [last[:2], last[2:4]], "dests": {} if done else _dests(b)}
    if b.is_check():
        v["check"] = chess.square_name(b.king(b.turn))
    if done:
        v["solution"] = _solution(p)
    return v


async def _streak(conn, uid: str, day: datetime.date) -> Dict:
    days = [r["day"] for r in await conn.fetch(
        "SELECT DISTINCT day FROM puzzle_progress WHERE tg_id = $1 AND status = 'solved' ORDER BY day DESC", uid)]
    streak, want = 0, day if days and days[0] == day else day - datetime.timedelta(days=1)   # сегодня ещё не решал — серия жива
    for d in days:
        if d != want:
            break
        streak, want = streak + 1, want - datetime.timedelta(days=1)
    total = await conn.fetchval("SELECT COUNT(*) FROM puzzle_progress WHERE tg_id = $1 AND status = 'solved'", uid)
    return {"streak": streak, "solved_total": int(total or 0)}


async def daily(uid: str) -> Dict:
    day = today()
    conn = await db_connect()
    try:
        rows = {r["n"]: r for r in await conn.fetch("SELECT * FROM puzzle_progress WHERE tg_id = $1 AND day = $2", uid, day)}
        st = await _streak(conn, uid, day)
    finally:
        await db_release(conn)
    midnight = datetime.datetime.combine(day + datetime.timedelta(days=1), datetime.time(), MSK)
    left = int((midnight - datetime.datetime.now(datetime.timezone.utc)).total_seconds())
    return {"ok": True, "day": day.isoformat(), "next_in": max(0, left), **st,
            "items": [_view(p, n, rows[n] if n in rows and rows[n]["puzzle_id"] == p["id"] else None)
                      for n, p in enumerate(of_day(day))]}


async def _act(uid: str, puzzle_id: str, fn) -> Dict:
    """Одно действие с задачей дня: строка заблокирована, двойное нажатие не засчитается дважды."""
    day = today()
    todays = of_day(day)
    n = next((i for i, p in enumerate(todays) if p["id"] == puzzle_id), None)
    if n is None:
        return {"ok": False, "error": "puzzle_expired"}
    p = todays[n]
    conn = await db_connect()
    try:
        async with conn.transaction():
            await conn.execute(
                """INSERT INTO puzzle_progress (tg_id, day, n, puzzle_id) VALUES ($1, $2, $3, $4)
                   ON CONFLICT (tg_id, day, n) DO UPDATE SET puzzle_id = $4, step = 0, mistakes = 0, status = 'open'
                   WHERE puzzle_progress.puzzle_id <> $4""", uid, day, n, p["id"])   # набор задач сменился днём — начинаем с начала
            row = await conn.fetchrow("SELECT * FROM puzzle_progress WHERE tg_id = $1 AND day = $2 AND n = $3 FOR UPDATE", uid, day, n)
            if row["status"] in ("solved", "shown"):
                return {"ok": True, "result": "done", "puzzle": _view(p, n, row), **await _streak(conn, uid, day)}
            result, step, mistakes, status, extra = fn(p, dict(row))
            row = await conn.fetchrow(
                """UPDATE puzzle_progress SET step = $4, mistakes = $5, status = $6, updated_at = NOW()
                   WHERE tg_id = $1 AND day = $2 AND n = $3 RETURNING *""", uid, day, n, step, mistakes, status)
            return {"ok": True, "result": result, **extra, "puzzle": _view(p, n, row), **await _streak(conn, uid, day)}
    finally:
        await db_release(conn)


async def move(uid: str, puzzle_id: str, uci: str) -> Dict:
    def check(p, row):
        step, mistakes = row["step"], row["mistakes"]
        b = _board(p, step)
        want = p["line"][step * 2]
        try:
            m = chess.Move.from_uci(uci)
            if m not in b.legal_moves and len(uci) == 4:
                m = chess.Move.from_uci(uci + "q")
            if m not in b.legal_moves:
                raise ValueError
        except ValueError:
            return "illegal", step, mistakes, row["status"], {}
        b.push(m)
        last_move = step + 1 >= _moves(p)
        if m.uci() == want or b.is_checkmate():      # любой мат — тоже решение
            if last_move or b.is_checkmate():
                return "solved", step + 1, mistakes, "solved", {"played": b.board_fen()}
            return "right", step + 1, mistakes, "open", {"played": b.board_fen()}
        return "wrong", step, mistakes + 1, "open", {}
    return await _act(uid, puzzle_id, check)


async def show(uid: str, puzzle_id: str) -> Dict:
    """Показать решение: задача закрыта, но не засчитана."""
    return await _act(uid, puzzle_id, lambda p, row: ("shown", row["step"], row["mistakes"], "shown", {}))
