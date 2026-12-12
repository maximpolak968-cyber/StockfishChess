"""
Ходы бота через Stockfish.

Почему переписано: раньше бот читал ответ движка вручную и сдавался после 50 строк. Только «uci»
выдаёт ~30 строк, а «go depth 15» на медленном сервере Render печатает много промежуточных строк —
строка с ходом не успевала прийти, и бот молчал.

Теперь: python-chess ведёт протокол UCI сам, ход ищется по времени (а не по глубине) — скорость
предсказуема даже на слабом процессоре; движок запускается один раз и переиспользуется; при любой
ошибке бот делает случайный допустимый ход, чтобы партия не зависла.

Уровни 1–8: слабые — через Skill Level и малую глубину, средние и сильные — через UCI_Elo.
"""
import asyncio
import random
from typing import Optional

import chess
import chess.engine

from app.core.config import STOCKFISH_PATH

LEVELS = {
    1: {"name": "Новичок", "elo": 800, "skill": 0, "depth": 1, "time": 0.05},
    2: {"name": "Любитель", "elo": 1000, "skill": 3, "depth": 2, "time": 0.1},
    3: {"name": "Разрядник", "elo": 1200, "skill": 6, "depth": 4, "time": 0.15},
    4: {"name": "Кандидат", "elo": 1400, "uci_elo": 1400, "time": 0.25},
    5: {"name": "Мастер", "elo": 1700, "uci_elo": 1700, "time": 0.35},
    6: {"name": "Международный мастер", "elo": 2000, "uci_elo": 2000, "time": 0.5},
    7: {"name": "Гроссмейстер", "elo": 2400, "uci_elo": 2400, "time": 0.8},
    8: {"name": "Stockfish на полную", "elo": 3000, "time": 1.2},
}
DEFAULT_LEVEL = 3

_engine: Optional[chess.engine.UciProtocol] = None
_transport = None
_lock = asyncio.Lock()


def level_info(level) -> dict:
    lv = int(level) if str(level).isdigit() and int(level) in LEVELS else DEFAULT_LEVEL
    return {"level": lv, **LEVELS[lv]}


async def _get_engine():
    global _engine, _transport
    if _engine is None:
        _transport, _engine = await asyncio.wait_for(chess.engine.popen_uci(STOCKFISH_PATH), timeout=15)
    return _engine


async def _reset_engine():
    global _engine, _transport
    try:
        if _engine:
            await asyncio.wait_for(_engine.quit(), timeout=2)
    except Exception:
        pass
    _engine, _transport = None, None


def _options_for(engine, lv: dict) -> dict:
    opts = {}
    names = set(engine.options.keys())
    if "uci_elo" in lv and "UCI_Elo" in names:
        o = engine.options["UCI_Elo"]
        elo = max(o.min or lv["uci_elo"], min(o.max or lv["uci_elo"], lv["uci_elo"]))
        opts.update({"UCI_LimitStrength": True, "UCI_Elo": elo})
        if "Skill Level" in names:
            opts["Skill Level"] = 20
    else:
        if "UCI_LimitStrength" in names:
            opts["UCI_LimitStrength"] = False
        if "Skill Level" in names:
            opts["Skill Level"] = lv.get("skill", 20)
    return opts


async def get_bot_move(fen: str, level: int = DEFAULT_LEVEL) -> Optional[str]:
    board = chess.Board(fen)
    if board.is_game_over():
        return None
    lv = LEVELS.get(int(level), LEVELS[DEFAULT_LEVEL])
    async with _lock:  # один движок на процесс: запросы по очереди
        for attempt in range(2):
            try:
                engine = await _get_engine()
                await engine.configure(_options_for(engine, lv))
                limit = chess.engine.Limit(time=lv["time"], depth=lv.get("depth"))
                res = await asyncio.wait_for(engine.play(board, limit), timeout=lv["time"] + 10)
                if res.move and res.move in board.legal_moves:
                    return res.move.uci()
            except Exception as e:
                print(f"[Bot] Ошибка Stockfish (попытка {attempt + 1}): {e!r}")
                await _reset_engine()
    move = random.choice(list(board.legal_moves))  # партия не должна зависнуть
    print(f"[Bot] Stockfish не ответил — случайный ход {move.uci()}")
    return move.uci()


async def make_bot_move_for_match(match_obj) -> Optional[str]:
    try:
        board = chess.Board() if match_obj.fen in ("startpos", None, "") else chess.Board(match_obj.fen)
        return await get_bot_move(board.fen(), getattr(match_obj, "bot_level", DEFAULT_LEVEL) or DEFAULT_LEVEL)
    except Exception as e:
        print(f"[Bot] Ошибка при генерации хода: {e!r}")
        return None
