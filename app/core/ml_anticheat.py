"""
ML-античит на сервере.

• Модель по умолчанию — app/models/cheat_model.json.gz: случайный лес, обученный на игроках Lichess
  (аккаунты, помеченные модераторами Lichess за помощь движка, против обычных игроков).
  Считается на чистом Python (app/core/cheat_model.py), scikit-learn для этого не нужен.
• Дообучение: раз в сутки, если есть scikit-learn и хотя бы AI_MIN_CHEATERS забаненных у нас,
  модель переучивается на данных Lichess (app/models/lichess_features.csv.gz — только числа)
  плюс наши игроки: забаненные — читеры, игроки с историей и без подозрений — честные.
  Результат хранится в таблице ml_models и при старте загружается вместо модели из файла.
• Модель лишь добавляет очки подозрения к партии, которую правила уже сочли подозрительной.
  Сама она никого не банит. Пороги — по доле ложных срабатываний на честных игроках.
"""
import asyncio
import csv
import gzip
import io
import os
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from app.core.database import db_connect, db_release
from app.core.config import ADMIN_TG_ID, AI_ANTICHEAT_ENABLED, AI_MIN_SAMPLES, AI_MIN_CHEATERS, AI_RETRAIN_INTERVAL_HOURS
from app.core.cheat_model import (FEATURES, MIN_GAMES, ForestModel, export_forest, game_summary, player_features)

MODEL_NAME = "cheat_detector_v2"
_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "models")
MODEL_FILE = os.path.join(_DIR, "cheat_model.json.gz")
DATASET_FILE = os.path.join(_DIR, "lichess_features.csv.gz")
WINDOW = 15  # последних партий игрока


async def player_feature_vector(tg_id: str, conn=None) -> Optional[Dict[str, float]]:
    """Признаки игрока по его последним партиям с анализом (как у данных Lichess)."""
    own = conn is None
    conn = conn or await db_connect()
    try:
        elo = await conn.fetchval("SELECT elo FROM users WHERE tg_id = $1", tg_id) or 1200
        games = await conn.fetch(
            """SELECT g.match_id, g.base_sec, g.inc_sec FROM games g
               WHERE (g.white_tg_id = $1 OR g.black_tg_id = $1) AND g.result IN ('white', 'black', 'draw')
                 AND COALESCE(g.is_bot_game, FALSE) = FALSE
                 AND EXISTS (SELECT 1 FROM game_moves m WHERE m.match_id = g.match_id AND m.tg_id = $1 AND m.cpl IS NOT NULL)
               ORDER BY COALESCE(g.ts_end, g.ts_start) DESC LIMIT $2""", tg_id, WINDOW)
        if len(games) < MIN_GAMES:
            return None
        rows = await conn.fetch(
            """SELECT match_id, move_number, cpl, duration_ms, legal_moves AS legal, eval_before FROM game_moves
               WHERE tg_id = $1 AND match_id = ANY($2::text[]) ORDER BY match_id, move_number""",
            tg_id, [g["match_id"] for g in games])
    finally:
        if own:
            await db_release(conn)
    by_game: Dict[str, list] = {}
    for r in rows:
        by_game.setdefault(r["match_id"], []).append(dict(r))
    summaries = [game_summary(by_game.get(g["match_id"], []), int(elo), int(g["base_sec"] or 600), int(g["inc_sec"] or 0))
                 for g in games]
    return player_features(summaries)


class CheatDetector:
    def __init__(self):
        self.model: Optional[ForestModel] = None
        self.source = "нет"
        self.trained_at: Optional[datetime] = None
        self.training = False
        self.last_error: Optional[str] = None
        self.load_file()

    def load_file(self) -> bool:
        try:
            m = ForestModel.load(MODEL_FILE)
        except Exception as e:
            print(f"[ML] Не удалось прочитать {MODEL_FILE}: {e}")
            return False
        if m:
            self.model, self.source = m, "Lichess (из проекта)"
            self.trained_at = None
        return bool(m)

    @property
    def is_trained(self) -> bool:
        return self.model is not None

    @staticmethod
    def sklearn_available() -> bool:
        import importlib.util
        return importlib.util.find_spec("sklearn") is not None

    def _threshold(self, name: str, default: float) -> float:
        return float(self.model.thresholds.get(name, default)) if self.model else default

    async def assess(self, tg_id: str) -> dict:
        """Риск игрока для досье админа."""
        if not self.model:
            return {"available": False, "reason": "модель не загружена"}
        f = await player_feature_vector(tg_id)
        if not f:
            return {"available": False, "reason": f"нужно хотя бы {MIN_GAMES} партий с анализом"}
        p = self.model.predict(f)
        review, strong = self._threshold("review", 0.8), self._threshold("strong", 0.95)
        verdict = "высокий" if p >= strong else "повышенный" if p >= review else "обычный"
        return {"available": True, "method": "model", "probability": round(p, 3), "verdict": verdict,
                "games": int(f["games"]), "reasons": [], "top": self.model.top_reasons(f)}

    async def score_bonus(self, tg_id: str, game_points: int) -> Tuple[int, Optional[float]]:
        """Очки к уже подозрительной партии: +3 при повышенном риске, +6 при высоком."""
        if not (AI_ANTICHEAT_ENABLED and self.model):
            return 0, None
        f = await player_feature_vector(tg_id)
        if not f:
            return 0, None
        p = self.model.predict(f)
        if p >= self._threshold("strong", 0.95):
            return 6, p
        if p >= self._threshold("review", 0.8):
            return 3, p
        return 0, p

    # ------------------------------------------------------------ дообучение на сервере

    async def own_samples(self) -> Tuple[List[List[float]], List[int]]:
        conn = await db_connect()
        try:
            cheaters = [r["tg_id"] for r in await conn.fetch(
                "SELECT tg_id FROM users WHERE is_banned = 1 AND tg_id <> $1", str(ADMIN_TG_ID or ""))]
            honest = [r["tg_id"] for r in await conn.fetch(
                """SELECT u.tg_id FROM users u WHERE u.is_banned = 0 AND COALESCE(u.suspicion_score, 0) < 5 AND u.tg_id <> $1
                     AND (SELECT COUNT(*) FROM games g WHERE (g.white_tg_id = u.tg_id OR g.black_tg_id = u.tg_id)
                          AND g.result IS NOT NULL AND COALESCE(g.is_bot_game, FALSE) = FALSE) >= 10
                   ORDER BY random() LIMIT 500""", str(ADMIN_TG_ID or ""))]
            X, y = [], []
            for label, ids in ((1, cheaters), (0, honest)):
                for uid in ids:
                    f = await player_feature_vector(uid, conn)
                    if f:
                        X.append([f[k] for k in FEATURES]); y.append(label)
        finally:
            await db_release(conn)
        return X, y

    async def pool_counts(self) -> Tuple[int, int]:
        conn = await db_connect()
        try:
            c = await conn.fetchval("SELECT COUNT(*) FROM users WHERE is_banned = 1 AND tg_id <> $1", str(ADMIN_TG_ID or ""))
            h = await conn.fetchval("SELECT COUNT(*) FROM users WHERE is_banned = 0 AND COALESCE(suspicion_score, 0) < 5")
        finally:
            await db_release(conn)
        return int(c or 0), int(h or 0)

    async def train(self) -> dict:
        if self.training:
            return {"ok": False, "error": "already_training"}
        if not self.sklearn_available():
            return {"ok": False, "error": "no_sklearn"}
        self.training, self.last_error = True, None
        try:
            X, y = await self.own_samples()
            if sum(y) < AI_MIN_CHEATERS or len(y) < AI_MIN_SAMPLES:
                self.last_error = "not_enough_data"
                return {"ok": False, "error": "not_enough_data", "cheaters": sum(y), "samples": len(y),
                        "need_cheaters": AI_MIN_CHEATERS, "need_samples": AI_MIN_SAMPLES}
            base_X, base_y = load_dataset()
            data = await asyncio.to_thread(fit_model, base_X + X, base_y + y, f"Lichess + свои игроки ({len(y)})")
            conn = await db_connect()
            try:
                blob = gzip.compress(data.encode("utf-8"))
                now = datetime.now(timezone.utc)
                await conn.execute(
                    """INSERT INTO ml_models (model_name, model_data, trained_at, samples, accuracy) VALUES ($1, $2, $3, $4, NULL)
                       ON CONFLICT (model_name) DO UPDATE SET model_data = EXCLUDED.model_data, trained_at = EXCLUDED.trained_at,
                         samples = EXCLUDED.samples""", MODEL_NAME, blob, now, len(y))
            finally:
                await db_release(conn)
            self.model, self.source, self.trained_at = ForestModel.from_json(data), "Lichess + свои игроки", now
            return {"ok": True, "own_samples": len(y), "own_cheaters": sum(y)}
        except Exception as e:
            self.last_error = str(e)[:200]
            print(f"[ML] Ошибка дообучения: {e}")
            return {"ok": False, "error": "train_failed"}
        finally:
            self.training = False

    async def load_db(self) -> bool:
        conn = await db_connect()
        try:
            row = await conn.fetchrow("SELECT model_data, trained_at FROM ml_models WHERE model_name = $1", MODEL_NAME)
        finally:
            await db_release(conn)
        if not row:
            return False
        self.model = ForestModel.from_json(gzip.decompress(bytes(row["model_data"])).decode("utf-8"))
        self.source, self.trained_at = "Lichess + свои игроки", row["trained_at"]
        print(f"[ML] Загружена дообученная модель от {self.trained_at}")
        return True

    async def status(self) -> dict:
        c, h = await self.pool_counts()
        m = self.model.data.get("metrics", {}) if self.model else {}
        return {
            "ok": True, "enabled": AI_ANTICHEAT_ENABLED, "sklearn": self.sklearn_available(),
            "trained": self.is_trained, "training": self.training, "source": self.source,
            "trained_at": self.trained_at.isoformat() if self.trained_at else None,
            "metrics": m, "last_error": self.last_error,
            "pool_cheaters": c, "pool_honest": h, "need_cheaters": AI_MIN_CHEATERS, "need_samples": AI_MIN_SAMPLES,
            "retrain_hours": AI_RETRAIN_INTERVAL_HOURS,
        }


def load_dataset() -> Tuple[List[List[float]], List[int]]:
    if not os.path.exists(DATASET_FILE):
        return [], []
    X, y = [], []
    with gzip.open(DATASET_FILE, "rt", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            X.append([float(row[k]) for k in FEATURES]); y.append(int(row["label"]))
    return X, y


def fit_model(X, y, source: str, trees: int = 150) -> str:
    """Обучение (scikit-learn): лес + калибровка на отложенной части + пороги по ложным срабатываниям.
    Возвращает JSON модели. Используется и офлайн-скриптом обучения, и дообучением на сервере."""
    import json
    import numpy as np
    from sklearn.ensemble import RandomForestClassifier
    from sklearn.isotonic import IsotonicRegression
    from sklearn.model_selection import train_test_split
    from sklearn.metrics import roc_auc_score
    X, y = np.array(X, dtype=float), np.array(y, dtype=int)
    Xa, Xb, ya, yb = train_test_split(X, y, test_size=0.25, stratify=y, random_state=7)
    rf = RandomForestClassifier(n_estimators=trees, max_depth=9, min_samples_leaf=5, class_weight="balanced",
                                random_state=7, n_jobs=-1).fit(Xa, ya)
    raw = rf.predict_proba(Xb)[:, 1]
    iso = IsotonicRegression(out_of_bounds="clip").fit(raw, yb)
    xs = sorted(set(round(float(v), 4) for v in iso.X_thresholds_))
    calib = {"x": xs, "y": [round(float(iso.predict([v])[0]), 4) for v in xs]}
    cal = iso.predict(raw)
    clean = np.sort(cal[yb == 0])
    thr = lambda fpr: float(clean[min(len(clean) - 1, int(len(clean) * (1 - fpr)))]) + 1e-6
    review, strong = thr(0.01), thr(0.002)
    metrics = {"auc": round(float(roc_auc_score(yb, raw)), 3), "holdout": int(len(yb)),
               "recall_review": round(float((cal[yb == 1] >= review).mean()), 3),
               "recall_strong": round(float((cal[yb == 1] >= strong).mean()), 3),
               "fpr_review": round(float((cal[yb == 0] >= review).mean()), 4),
               "train_cheaters": int(y.sum()), "train_total": int(len(y))}
    rf_full = RandomForestClassifier(n_estimators=trees, max_depth=9, min_samples_leaf=5, class_weight="balanced",
                                     random_state=7, n_jobs=-1).fit(X, y)
    data = export_forest(rf_full, FEATURES, calibration=calib, thresholds={"review": review, "strong": strong},
                         metrics=metrics, source=source)
    data["trained_at"] = datetime.now(timezone.utc).isoformat()
    return json.dumps(data, separators=(",", ":"))


detector = CheatDetector()


async def retrain_loop():
    """При старте: дообученная модель из базы (если есть), иначе модель из файла. Раз в сутки — дообучение."""
    await asyncio.sleep(30)
    try:
        await detector.load_db()
    except Exception as e:
        print(f"[ML] Не удалось загрузить модель из базы: {e}")
    while True:
        try:
            if AI_ANTICHEAT_ENABLED and detector.sklearn_available():
                c, _ = await detector.pool_counts()
                if c >= AI_MIN_CHEATERS:      # без своих читеров переучивать незачем — модель из файла лучше
                    await detector.train()
        except Exception as e:
            print(f"[ML] Ошибка в цикле дообучения: {e}")
        await asyncio.sleep(AI_RETRAIN_INTERVAL_HOURS * 3600)
