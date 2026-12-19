"""
Быстрый разбор партии по просьбе игрока.

Игрок ждёт на экране, поэтому разбор идёт отдельно от проверки античита и сразу, без общей очереди:
  1) быстро просматриваем все позиции с конца партии к началу — движок помнит уже посчитанное;
  2) глубже проверяем только места, где шансы на победу просели, и ответы на ошибки соперника.
Время на партию ограничено (REVIEW_SEC), какой бы ни была мощность сервера.

Пока игрок ждёт, фоновые расчёты (проверка партий, фабрика задач) стоят на паузе между позициями: wait_free().
"""
import asyncio
import io
import os
import time
from contextlib import asynccontextmanager
from typing import Callable, Dict, List, Optional

import chess
import chess.engine
import chess.pgn

from app.core.anticheat_rules import win_chance

REVIEW_SEC = float(os.getenv("REVIEW_SEC", "15"))
FIRST_PART = 0.65            # доля времени на быстрый просмотр, остальное — на важные места
FIRST_NODES, DEEP_NODES = 40_000, 120_000
SUSPECT = 4.0                # потеря шансов (%), с которой место проверяем глубже
MAX_SPOTS = 18

SPEED: Dict = {}             # имя движка и скорость, тысяч позиций в секунду — видно в /health
_free: Optional[asyncio.Event] = None
_busy = 0


def cpu_limit() -> int:
    """Сколько ядер серверу правда дано: в контейнере os.cpu_count() показывает ядра всей машины."""
    n = os.cpu_count() or 1
    try:
        quota, period = open("/sys/fs/cgroup/cpu.max").read().split()[:2]
        if quota != "max":
            n = min(n, int(int(quota) / int(period)))
    except (OSError, ValueError):
        pass
    return max(1, n)


def _event() -> asyncio.Event:
    global _free
    if _free is None:
        _free = asyncio.Event()
        _free.set()
    return _free


async def wait_free() -> None:
    """Фоновый расчёт зовёт это перед каждой позицией."""
    await _event().wait()


@asynccontextmanager
async def foreground():
    global _busy
    _busy += 1
    _event().clear()
    try:
        yield
    finally:
        _busy -= 1
        if not _busy:
            _event().set()


def _cp(info) -> int:
    return int(info["score"].relative.score(mate_score=10000))


async def open_engine(hash_mb: int = 32):
    from app.core.config import STOCKFISH_PATH
    transport, engine = await asyncio.wait_for(chess.engine.popen_uci(STOCKFISH_PATH), 20)
    try:
        await engine.configure({"Threads": 1, "Hash": hash_mb})
    except Exception:
        pass
    return transport, engine


async def analyze(pgn: str, progress: Callable[[int], None] = lambda p: None, budget: float = 0) -> Optional[List[Dict]]:
    """Ходы партии в том же виде, что у анализатора (для history.pack). None — движок не справился."""
    game = chess.pgn.read_game(io.StringIO(pgn or ""))
    moves = list(game.mainline_moves()) if game else []
    if not moves:
        return None
    budget = budget or REVIEW_SEC
    boards = [game.board()]
    for m in moves:
        b = boards[-1].copy()
        b.push(m)
        boards.append(b)
    n = len(boards)
    res: List[Optional[dict]] = [None] * n
    transport = None
    try:
        transport, engine = await open_engine()

        async def look(i: int, nodes: int, sec: float, pv: int) -> None:
            b = boards[i]
            if b.is_game_over():
                out = b.outcome()
                res[i] = {"cp": -10000 if out and out.winner is not None else 0, "line": [], "alts": []}
                return
            infos = await asyncio.wait_for(engine.analyse(b, chess.engine.Limit(nodes=nodes, time=sec), multipv=pv), sec + 15)
            infos = [x for x in (infos if isinstance(infos, list) else [infos]) if x.get("pv") and "score" in x]
            if not infos:
                raise RuntimeError("движок не дал хода")
            res[i] = {"cp": _cp(infos[0]), "line": [m.uci() for m in infos[0]["pv"][:8]], "alts": [[x["pv"][0].uci(), _cp(x)] for x in infos]}
            if infos[0].get("nps"):
                SPEED.update(name=engine.id.get("name"), knps=round(infos[0]["nps"] / 1000))

        t0, first = time.monotonic(), budget * FIRST_PART
        for k, i in enumerate(range(n - 1, -1, -1)):
            left = first - (time.monotonic() - t0)
            await look(i, FIRST_NODES, max(0.03, min(0.5, left / (n - k))), 1)
            progress(round(70 * (k + 1) / n))

        def loss(i: int) -> float:
            return max(0.0, win_chance(res[i]["cp"]) - win_chance(-res[i + 1]["cp"]))
        losses = [loss(i) for i in range(len(moves))]
        spots = {i: losses[i] for i in range(len(moves)) if losses[i] >= SUSPECT}
        for i in range(1, len(moves)):           # ответ на ошибку соперника: единственный ли он
            if losses[i - 1] >= 10 and losses[i] < SUSPECT:
                spots.setdefault(i, 1.0)
        todo = sorted(spots, key=lambda i: -spots[i])[:MAX_SPOTS]
        need: Dict[int, int] = {}
        for i in todo:                           # сама позиция — три лучших хода, после хода — лучший ответ
            need[i] = 3
            need.setdefault(i + 1, 1)
        jobs = sorted(need.items(), reverse=True)
        for k, (i, pv) in enumerate(jobs):
            left = budget - (time.monotonic() - t0)
            if left <= 0:
                break
            await look(i, DEEP_NODES, max(0.05, min(1.5, left / (len(jobs) - k))), pv)
            progress(70 + round(29 * (k + 1) / len(jobs)))
    except Exception as e:
        print(f"[Review] Движок: {type(e).__name__}: {e}")
        return None
    finally:
        if transport:
            transport.close()
    out = []
    for i, m in enumerate(moves):
        a, b = res[i], res[i + 1]
        out.append({"eval": a["cp"], "cpl": max(0, a["cp"] + b["cp"]), "best_uci": a["line"][0] if a["line"] else None,
                    "line": a["line"], "reply": b["line"], "alts": a["alts"]})
    return out


async def measure() -> None:
    """Один раз после запуска: какой движок и с какой скоростью считает."""
    transport = None
    try:
        await asyncio.sleep(15)
        async with foreground():
            transport, engine = await open_engine(16)
            info = await asyncio.wait_for(engine.analyse(
                chess.Board("r1bqkb1r/pppp1ppp/2n2n2/4p3/2B1P3/5N2/PPPP1PPP/RNBQK2R w KQkq - 4 4"), chess.engine.Limit(time=1.5)), 20)
            SPEED.update(name=engine.id.get("name"), knps=round(info.get("nps", 0) / 1000), cpu=cpu_limit())
    except Exception as e:
        print(f"[Review] Замер движка: {type(e).__name__}: {e}")
    finally:
        if transport:
            transport.close()
