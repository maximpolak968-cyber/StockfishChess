"""
Фабрика задач: сервер сам составляет новые задачи на каждый день.

Откуда позиции:
  1. партии игроков, уже разобранные Stockfish, — там, где выигрывал только один ход (имён в задаче нет);
  2. если партий мало — сервер играет сам с собой слабыми ходами, и в этих партиях ошибок достаточно.
Каждый ход решения движок проверяет заново: лучший ход должен быть намного сильнее второго, иначе у задачи
два ответа. Одна и та же позиция второй раз не берётся.

Работает в воркере анализа, только когда нет партий на проверку, по одной партии за раз — выплаты
и античит не ждут. Запас небольшой: как набрался, фабрика стоит.
"""
import asyncio
import datetime
import hashlib
import json
import random
from typing import List, Optional, Tuple

import chess
import chess.engine

from app.core import coach
from app.core.review import wait_free
from app.core.anticheat_rules import win_chance
from app.core.database import db_connect, db_release

STOCK = 4                     # на столько дней вперёд держим задач каждого уровня
DAILY_STEPS = 400             # предел попыток в сутки: сервер не должен считать без конца
MIN_DIFF = 30.0               # на сколько процентов шансов лучший ход сильнее второго
SOLVE_NODES = 200_000
MAX_PLIES = 5                 # не больше трёх ходов решающего
SCORES = (2.65, 4.1)          # границы трудности: лёгкая | средняя | трудная (трети набора из tools/make_puzzles.py)
PAUSE = 2

_steps = {"day": None, "n": 0}


async def ensure_schema(conn):
    await conn.execute("""CREATE TABLE IF NOT EXISTS puzzles (
        id TEXT PRIMARY KEY, data JSONB NOT NULL, level TEXT NOT NULL, source TEXT NOT NULL, used_on DATE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_puzzles_free ON puzzles(level, created_at) WHERE used_on IS NULL")
    await conn.execute("""CREATE TABLE IF NOT EXISTS puzzle_days (
        day DATE NOT NULL, n SMALLINT NOT NULL, data JSONB NOT NULL, PRIMARY KEY (day, n))""")


def puzzle_id(fen: str) -> str:
    return hashlib.sha1(fen.encode()).hexdigest()[:10]


def trivial(board: chess.Board, mv: chess.Move) -> bool:
    """Один ход, который видит любой: забрать незащищённую фигуру, увести свою из-под боя, уйти от шаха."""
    if board.is_check() or mv.promotion:
        return True
    if board.is_capture(mv):
        return not board.is_attacked_by(not board.turn, mv.to_square)
    return board.is_attacked_by(not board.turn, mv.from_square) and not board.gives_check(mv)


def _cp(info) -> int:
    return info["score"].relative.score(mate_score=10000)


async def solve(engine, fen: str, last: str) -> Optional[dict]:
    """Проверить позицию и собрать решение. None — задачи не вышло."""
    board = chess.Board(fen)
    line: List[Tuple[str, bool]] = []
    mate = False
    limit = chess.engine.Limit(nodes=SOLVE_NODES)
    while len(line) < MAX_PLIES:
        await wait_free()
        infos = await engine.analyse(board, limit, multipv=2)
        best, s1 = infos[0]["pv"][0], _cp(infos[0])
        if len(infos) > 1:
            any_mate = all(i["score"].relative.mate() == 1 for i in infos)     # любой мат в один ход засчитаем
            if not any_mate and win_chance(s1) - win_chance(_cp(infos[1])) < MIN_DIFF:
                break
        elif not line:
            return None                                                        # единственный легальный ход — не задача
        if win_chance(s1) < 65:
            break
        line.append((best.uci(), not board.is_capture(best) and not board.gives_check(best) and not best.promotion))
        board.push(best)
        if board.is_checkmate():
            mate = True
            break
        if board.is_game_over() or len(line) >= MAX_PLIES:
            break
        reply = (await engine.play(board, limit)).move
        line.append((reply.uci(), False))
        board.push(reply)
        if board.is_game_over():
            break
    if len(line) % 2 == 0:
        line = line[:-1]                      # последний ход — всегда за решающим
    own = line[0::2]
    if not own:
        return None
    start, first = chess.Board(fen), chess.Move.from_uci(own[0][0])
    retake = start.is_capture(first) and chess.square_name(first.to_square) == last[2:4]
    if len(own) == 1 and not mate and (retake or trivial(start, first)):
        return None
    if any(len(u) == 5 and u[4] != "q" for u, _ in own):
        return None                           # превращение не в ферзя: в приложении выбора фигуры нет
    end = chess.Board(fen)
    for u, _ in line:
        end.push_uci(u)
    after = [] if end.is_game_over() else [m.uci() for m in (await engine.analyse(end, limit)).get("pv", [])[:8]]
    score = len(own) + 2 * sum(q for _, q in own) + (0 if mate else 1) - (1 if retake else 0) + start.legal_moves.count() / 60
    ucis = [u for u, _ in line]
    return {"id": puzzle_id(fen), "fen": fen, "last": last, "line": ucis, "after": after, "mate": mate,
            "level": "easy" if score < SCORES[0] else "medium" if score < SCORES[1] else "hard",
            "motif": coach.motif(start, ucis, mate)}


# ---------------------------------------------------------------- откуда берём позиции

def from_review(pgn: str, data: List[list]) -> List[Tuple[str, str]]:
    """Позиции разобранной партии, где выигрывал один ход: оценки уже посчитаны."""
    import io
    import chess.pgn
    game = chess.pgn.read_game(io.StringIO(pgn or ""))
    if not game or not data or any(len(r) < 6 for r in data):
        return []
    out, board, prev = [], game.board(), None
    for i, mv in enumerate(game.mainline_moves()):
        alts = data[i][5] if i < len(data) else []
        if i >= 8 and prev and len(alts) >= 2 and alts[0][1] >= 150 and alts[0][1] - alts[1][1] >= 150 and board.legal_moves.count() > 3:
            out.append((board.fen(), prev.uci()))
        board.push(mv)
        prev = mv
    return out


async def self_play(engine, rnd: random.Random) -> List[Tuple[str, str]]:
    """Короткая партия сервера с самим собой. Иногда ходим слабо — тогда у соперника появляется удар."""
    board, out, prev = chess.Board(), [], None
    limit = chess.engine.Limit(nodes=6000)
    while not board.is_game_over() and board.ply() < 90:
        await wait_free()
        infos = await engine.analyse(board, limit, multipv=5)
        scores = [_cp(i) for i in infos]
        if prev and board.ply() >= 10 and len(infos) > 1 and scores[0] >= 150 and scores[0] - scores[1] >= 150 and board.legal_moves.count() > 3:
            out.append((board.fen(), prev.uci()))
        if scores[0] > 900 or scores[0] < -900:
            break                             # исход ясен, дальше однообразно
        if board.ply() < 8:
            pick = rnd.choice(infos)          # разные дебюты
        elif rnd.random() < 0.12:
            pick = infos[-1]
        else:
            near = [i for i, s in zip(infos, scores) if scores[0] - s <= 60]
            pick = rnd.choice(near)
        prev = pick["pv"][0]
        board.push(prev)
    return out


# ---------------------------------------------------------------- шаг фабрики

async def _need(conn) -> bool:
    rows = {r["level"]: r["n"] for r in await conn.fetch("SELECT level, COUNT(*) AS n FROM puzzles WHERE used_on IS NULL GROUP BY level")}
    return any(rows.get(lv, 0) < STOCK for lv in ("easy", "medium", "hard"))


async def step() -> bool:
    """Одна партия: взять позиции, проверить, сохранить. False — делать нечего."""
    today = datetime.date.today()
    if _steps["day"] != today:
        _steps.update(day=today, n=0)
    if _steps["n"] >= DAILY_STEPS:
        return False
    conn = await db_connect()
    try:
        if not await _need(conn):
            return False
        src = await conn.fetchrow(
            """UPDATE game_review r SET mined = TRUE FROM games g WHERE g.match_id = r.match_id AND r.match_id = (
                   SELECT match_id FROM game_review WHERE status = 'done' AND NOT mined ORDER BY created_at DESC LIMIT 1 FOR UPDATE SKIP LOCKED)
               RETURNING g.pgn, r.data""")
    finally:
        await db_release(conn)
    _steps["n"] += 1
    from app.core.config import STOCKFISH_PATH
    transport = None
    made = 0
    try:
        transport, engine = await asyncio.wait_for(chess.engine.popen_uci(STOCKFISH_PATH), 15)
        await engine.configure({"Threads": 1, "Hash": 16})
        rnd = random.Random()
        if src:
            data = json.loads(src["data"]) if isinstance(src["data"], str) else src["data"]
            spots, source = from_review(src["pgn"], data), "game"
        else:
            spots, source = await asyncio.wait_for(self_play(engine, rnd), 90), "self"
        rnd.shuffle(spots)
        for fen, last in spots[:2]:           # не больше двух из одной партии: задачи должны быть разными
            p = await asyncio.wait_for(solve(engine, fen, last), 60)
            if not p:
                continue
            conn = await db_connect()
            try:
                made += (await conn.execute("INSERT INTO puzzles (id, data, level, source) VALUES ($1, $2::jsonb, $3, $4) ON CONFLICT DO NOTHING",
                                            p["id"], json.dumps(p), p["level"], source)).endswith(" 1")
            finally:
                await db_release(conn)
    except Exception as e:
        print(f"[Puzzles] Фабрика: {type(e).__name__}: {e}")
    finally:
        if transport:
            transport.close()
    if made:
        print(f"[Puzzles] Новых задач: {made} ({'из партии игроков' if src else 'из партии сервера с собой'})")
    return True
