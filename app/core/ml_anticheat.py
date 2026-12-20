"""
ML-античит на сервере.

• Модель — app/models/cheat_model_v5.json.gz: обучена на игроках Lichess (2,3 млн партий архива) и на партиях с подставленными ходами
  движка; знает, как часто человек его силы ошибается в такой же позиции (docs/cheat_model_v5.md),
  считается на чистом Python (app/core/cheat_features.py), scikit-learn серверу не нужен.
• Рейтинг игрока модель не видит: силу она оценивает по дебюту и ритму ходов и сравнивает игрока с честными
  людьми такой же силы. Поэтому гроссмейстер с рейтингом новичка не выглядит читером.
• Сама модель никого не банит и не меняет счётчик чистых партий. Она добавляет очки к партии, которую правила
  уже сочли подозрительной. При высоком риске или повышенном 5 партий подряд — один раз просит админа посмотреть игрока.
• На сервере модель не переучивается: раньше «читерами» для обучения становились все забаненные, в том числе
  за мультиаккаунты и оскорбления, и модель портилась. Новую версию обучают отдельно и проверяют экзаменом.
"""
import asyncio
import os
from typing import Dict, List, Optional, Tuple

import chess

from app.core.database import db_connect, db_release
from app.core.config import AI_ANTICHEAT_ENABLED
from app.core.cheat_features import MIN_GAMES, StyleModel, game_features, move_rows

MODEL_FILE = os.path.join(os.path.dirname(os.path.dirname(__file__)), "models", "cheat_model_v5.json.gz")
WINDOW = 15            # последних партий игрока
NOTICE_ROW = 5         # повышенный риск столько проверенных партий подряд — просим админа посмотреть
MIN_CONTROL = 180      # секунд на 40 ходов: более быстрых партий в обучении не было
LICHESS_OFFSET = 300   # рейтинг Lichess примерно на столько выше нашего

# что показать админу: признак, название, в какую сторону подозрительно
_SHOW = (("wl", "Теряет шансов на победу", -1), ("acpl", "Ошибки за ход", -1), ("match", "Точные ходы", 1),
         ("cvf", "Ритм ходов", -1), ("op_loss", "Ошибки в дебюте", -1))


def game_moves_for_model(rows: List[Dict], tg_id: str) -> Optional[List[Dict]]:
    """Ходы игрока из game_moves (нужны ходы обоих, по порядку). None — партию не восстановить по записи."""
    board, took, out = chess.Board(), None, []
    cut = lambda v: max(-1000.0, min(1000.0, float(v)))          # как в обучении
    for r in sorted(rows, key=lambda r: (r["move_number"], r["color"] != "w")):
        if (r["move_number"], r["color"]) != (board.fullmove_number, "w" if board.turn else "b"):
            return None                                          # пропущен ход
        try:
            move = board.parse_san(r["move_san"])
        except ValueError:
            return None
        cap = move.to_square if board.is_capture(move) else None
        if str(r["tg_id"]) == str(tg_id) and r["move_number"] > 1 and r["cpl"] is not None and r["eval_before"] is not None:
            a = cut(r["eval_before"])
            out.append({"n": r["move_number"], "cpl": max(0.0, a - cut(float(r["eval_before"]) - float(r["cpl"]))), "ev": a,
                        "legal": r["legal"] if r["legal"] is not None else board.legal_moves.count(),
                        "ms": max(0, r["duration_ms"] or 0), "rec": cap is not None and cap == took, "cap": cap is not None,
                        "pieces": chess.popcount(board.occupied), "check": board.is_check()})
        took = cap
        board.push(move)
    return out


def _features(games, by_game, tg_id) -> List[Dict]:
    out = []
    for g in games:
        base, inc = int(g["base_sec"] or 600), int(g["inc_sec"] or 0)
        ms = game_moves_for_model(by_game.get(g["match_id"], []), tg_id)
        f = game_features(ms, base, inc) if ms else None
        if f:
            out.append({"f": f, "mv": move_rows(ms, base, inc), "base": base, "inc": inc})
    return out


async def player_games(tg_id: str) -> List[Dict]:
    """Признаки последних проверенных партий игрока с людьми."""
    conn = await db_connect()
    try:
        games = await conn.fetch(
            """SELECT g.match_id, g.base_sec, g.inc_sec FROM games g
               WHERE (g.white_tg_id = $1 OR g.black_tg_id = $1) AND g.result IN ('white', 'black', 'draw')
                 AND COALESCE(g.is_bot_game, FALSE) = FALSE
                 AND COALESCE(g.base_sec, 600) + 40 * COALESCE(g.inc_sec, 0) >= $3
                 AND EXISTS (SELECT 1 FROM game_moves m WHERE m.match_id = g.match_id AND m.tg_id = $1 AND m.cpl IS NOT NULL)
               ORDER BY COALESCE(g.ts_end, g.ts_start) DESC LIMIT $2""", tg_id, WINDOW, MIN_CONTROL)
        if len(games) < MIN_GAMES:
            return []
        rows = await conn.fetch(
            """SELECT match_id, tg_id, color, move_number, move_san, cpl, duration_ms, legal_moves AS legal, eval_before
               FROM game_moves WHERE match_id = ANY($1::text[])""", [g["match_id"] for g in games])
    finally:
        await db_release(conn)
    by_game: Dict[str, list] = {}
    for r in rows:
        by_game.setdefault(r["match_id"], []).append(dict(r))
    return await asyncio.to_thread(_features, games, by_game, tg_id)


def _word(z: float, side: int) -> str:
    z *= side
    return "резко необычно" if z >= 1.5 else "заметно необычно" if z >= 0.8 else "чуть необычно" if z >= 0.4 else "как у людей его силы"


class CheatDetector:
    def __init__(self):
        self.model: Optional[StyleModel] = None
        self.load_file()

    def load_file(self) -> bool:
        try:
            self.model = StyleModel.load(MODEL_FILE)
        except Exception as e:
            print(f"[ML] Не удалось прочитать модель: {e}")
            self.model = None
        return self.model is not None

    @property
    def is_trained(self) -> bool:
        return self.model is not None

    def threshold(self, name: str) -> float:
        return float(self.model.d["thresholds"][name])

    def asks_admin(self, points: int, previous: List[Dict]) -> bool:
        """Писать ли админу: previous — metrics прошлых партий игрока, от новых к старым."""
        if any(m.get("ml_notice") for m in previous):
            return False
        seen = [m["ml"] for m in previous if m.get("ml") is not None][:NOTICE_ROW - 1]
        return points >= 6 or (points > 0 and len(seen) == NOTICE_ROW - 1 and min(seen) >= self.threshold("review"))

    async def assess(self, tg_id: str) -> dict:
        """Риск игрока и его сила по почерку — для досье админа."""
        if not self.model:
            return {"available": False, "reason": "модель не загружена"}
        games = await player_games(tg_id)
        p = await asyncio.to_thread(self.model.predict, games)
        if p is None:
            return {"available": False, "reason": f"нужно хотя бы {MIN_GAMES} партий с анализом"}
        verdict = "высокий" if p >= self.threshold("strong") else "повышенный" if p >= self.threshold("review") else "обычный"
        z = dict(zip(self.model.KEYS, self.model.vector(games)))
        return {"available": True, "method": "model", "probability": round(p, 3), "verdict": verdict, "games": len(games),
                "strength": self._strength(games),
                "top": [{"name": n, "value": _word(z[k], s)} for k, n, s in _SHOW]}

    def _strength(self, games) -> int:
        """Сила по дебюту и ритму в нашей шкале рейтинга."""
        return int(round(max(600, min(2500, self.model.player_strength(games) - LICHESS_OFFSET)), -1))

    async def score_bonus(self, tg_id: str) -> Tuple[int, Optional[float], Optional[int]]:
        """(очки к уже подозрительной партии: +3 при повышенном риске, +6 при высоком; риск;
        сила по почерку — только если риска нет, по ней сильный новичок быстрее набирает рейтинг)."""
        if not (AI_ANTICHEAT_ENABLED and self.model):
            return 0, None, None
        games = await player_games(tg_id)
        p = await asyncio.to_thread(self.model.predict, games)
        if p is None:
            return 0, None, None
        if p >= self.threshold("review"):
            return (6 if p >= self.threshold("strong") else 3), p, None
        return 0, p, self._strength(games)

    def status(self) -> dict:
        d = self.model.d if self.model else {}
        return {"ok": True, "enabled": AI_ANTICHEAT_ENABLED, "trained": self.is_trained, "source": d.get("source"),
                "metrics": d.get("metrics") or {}}


detector = CheatDetector()
