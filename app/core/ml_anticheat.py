"""
ML-античит (перенесён из старой версии: ml_features.py + ml_model.py).

Признаки берутся из последних партий игрока: CPL по ходам, время ходов, мышь, уход со вкладки (blur),
разнообразие дебютов и точность в конце партии.

• Пока модель не обучена, риск считает простая эвристика. Он только показывается админу в досье
  и не меняет счётчик подозрений.
• Модель (случайный лес scikit-learn) обучается на забаненных (читеры) и чистых игроках с историей.
  scikit-learn загружается только при обучении или при загрузке готовой модели, чтобы не держать
  его в памяти бесплатного инстанса зря.
• Обученная модель добавляет очки подозрения в анализе партии; сама по себе она никого не банит.
"""
import asyncio
import io
import math
import pickle
import statistics
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from app.core.database import db_connect, db_release
from app.core.config import (
    ADMIN_TG_ID, AI_ANTICHEAT_ENABLED, AI_CONFIDENCE_THRESHOLD, AI_STRONG_THRESHOLD,
    AI_MIN_SAMPLES, AI_MIN_CHEATERS, AI_RETRAIN_INTERVAL_HOURS, AI_FEATURE_WINDOW,
)

MODEL_NAME = "cheat_detector_v1"
MIN_GAMES = 5  # меньше — признаки ничего не значат

FEATURE_LABELS = {
    "cpl_mean": "средний CPL", "cpl_std": "разброс CPL", "cpl_min": "минимальный CPL", "cpl_p25": "CPL, 25-й перцентиль",
    "cpl_median": "медианный CPL", "cpl_p75": "CPL, 75-й перцентиль", "cpl_max": "максимальный CPL",
    "cpl_cv": "стабильность CPL", "time_mean": "среднее время хода", "time_std": "разброс времени хода",
    "time_cv": "стабильность времени хода", "time_autocorr": "ритм ходов", "time_entropy": "предсказуемость времени",
    "time_p10": "быстрые ходы (10-й перцентиль)", "time_p90": "долгие ходы (90-й перцентиль)",
    "fast_move_ratio": "доля ходов быстрее 2 с", "mouse_linearity_mean": "прямолинейность мыши",
    "mouse_jitter_mean": "микродрожание мыши", "mouse_speed_mean": "скорость мыши",
    "mouse_linearity_std": "разброс прямолинейности", "mouse_data_available": "есть данные мыши",
    "mouse_consistency": "постоянство мыши", "blur_mean": "уход со вкладки", "blur_std": "разброс ухода со вкладки",
    "blur_min": "минимальный уход со вкладки", "blur_consistency": "постоянство ухода со вкладки",
    "opening_diversity": "разнообразие дебютов", "total_games": "партий в выборке",
    "avg_game_length": "средняя длина партии", "endgame_accuracy": "точность в конце партии",
}


# ---------------------------------------------------------------- статистика без numpy

def _mean(xs, default):
    return float(statistics.fmean(xs)) if xs else default


def _std(xs, default):
    return float(statistics.pstdev(xs)) if len(xs) > 1 else (0.0 if xs else default)


def _pct(xs, q, default):
    """Перцентиль с линейной интерполяцией (как numpy.percentile по умолчанию)."""
    if not xs:
        return default
    s = sorted(xs)
    k = (len(s) - 1) * q / 100.0
    lo, hi = math.floor(k), math.ceil(k)
    return float(s[lo] + (s[hi] - s[lo]) * (k - lo))


def _autocorr(xs: List[float], lag: int = 1) -> float:
    if len(xs) < lag + 2:
        return 0.0
    m = statistics.fmean(xs)
    c0 = sum((x - m) ** 2 for x in xs) / len(xs)
    if c0 <= 0:
        return 0.0
    cl = sum((xs[i] - m) * (xs[i + lag] - m) for i in range(len(xs) - lag)) / len(xs)
    return float(cl / c0)


def _entropy(xs: List[float], bins: int = 10) -> float:
    """Энтропия Шеннона по гистограмме из равных интервалов (как numpy.histogram)."""
    if not xs:
        return 0.0
    lo, hi = min(xs), max(xs)
    if hi == lo:
        return 0.0
    counts = [0] * bins
    w = (hi - lo) / bins
    for x in xs:
        counts[min(int((x - lo) / w), bins - 1)] += 1
    n = len(xs)
    return float(-sum(c / n * math.log2(c / n) for c in counts if c))


# ---------------------------------------------------------------- признаки

async def extract_features(tg_id: str, window: int = AI_FEATURE_WINDOW) -> Optional[Dict[str, float]]:
    """30 признаков по последним партиям игрока; None, если партий меньше MIN_GAMES."""
    conn = await db_connect()
    try:
        games = await conn.fetch(
            """SELECT match_id FROM games
               WHERE (white_tg_id = $1 OR black_tg_id = $1) AND result IS NOT NULL
                 AND COALESCE(is_bot_game, FALSE) = FALSE
               ORDER BY COALESCE(ts_end, ts_start) DESC LIMIT $2""", tg_id, window)
        if len(games) < MIN_GAMES:
            return None
        ids = [g["match_id"] for g in games]
        moves = await conn.fetch(
            """SELECT match_id, move_number, cpl, duration_ms FROM game_moves
               WHERE tg_id = $1 AND match_id = ANY($2::text[]) ORDER BY match_id, move_number""", tg_id, ids)
        mouse = await conn.fetch(
            "SELECT linearity_score, micro_jitter_score, avg_speed FROM mouse_stats WHERE tg_id = $1 AND match_id = ANY($2::text[])",
            tg_id, ids)
        blur = await conn.fetch(
            """SELECT CASE WHEN white_tg_id = $1 THEN total_blur_sec_w ELSE total_blur_sec_b END / NULLIF(base_sec, 0) AS rate
               FROM games WHERE match_id = ANY($2::text[])""", tg_id, ids)
        openings = await conn.fetchval(
            """SELECT COUNT(DISTINCT move_san) FROM game_moves
               WHERE tg_id = $1 AND match_id = ANY($2::text[]) AND move_number <= 5""", tg_id, ids)
    finally:
        await db_release(conn)

    cpl = [float(m["cpl"]) for m in moves if m["cpl"] is not None and 0 < m["cpl"] < 500]
    times = [float(m["duration_ms"]) for m in moves if m["duration_ms"] and 100 < m["duration_ms"] < 120000]
    lin = [float(r["linearity_score"]) for r in mouse if r["linearity_score"]]
    jit = [float(r["micro_jitter_score"]) for r in mouse if r["micro_jitter_score"]]
    spd = [float(r["avg_speed"]) for r in mouse if r["avg_speed"]]
    blur_r = [float(r["rate"]) if r["rate"] is not None else 0.1 for r in blur]

    per_game: Dict[str, list] = {}
    for m in moves:
        per_game.setdefault(m["match_id"], []).append(m)
    lengths = [len(v) for v in per_game.values()]
    last_cpl = [v[-1]["cpl"] for v in per_game.values() if v and v[-1]["cpl"] is not None]
    endgame_cpl = _mean([float(x) for x in last_cpl], 60.0)

    cpl_mean, time_mean = _mean(cpl, 50.0), _mean(times, 3000.0)
    has_mouse = bool(lin or jit or spd)
    return {
        "cpl_mean": cpl_mean, "cpl_std": _std(cpl, 20.0), "cpl_min": min(cpl) if cpl else 0.0,
        "cpl_p25": _pct(cpl, 25, 20.0), "cpl_median": _pct(cpl, 50, 40.0), "cpl_p75": _pct(cpl, 75, 60.0),
        "cpl_max": max(cpl) if cpl else 100.0, "cpl_cv": _std(cpl, 20.0) / cpl_mean if cpl and cpl_mean > 0 else 1.0,
        "time_mean": time_mean, "time_std": _std(times, 2000.0),
        "time_cv": _std(times, 2000.0) / time_mean if times and time_mean > 0 else 1.0,
        "time_autocorr": _autocorr(times), "time_entropy": _entropy(times),
        "time_p10": _pct(times, 10, 1000.0), "time_p90": _pct(times, 90, 10000.0),
        "fast_move_ratio": sum(1 for t in times if t < 2000) / len(times) if times else 0.3,
        "mouse_linearity_mean": _mean(lin, 0.5), "mouse_jitter_mean": _mean(jit, 0.1), "mouse_speed_mean": _mean(spd, 500.0),
        "mouse_linearity_std": _std(lin, 0.2), "mouse_data_available": 1.0 if has_mouse else 0.0,
        "mouse_consistency": 1.0 - _std(lin, 0.5) if lin else 0.5,
        "blur_mean": _mean(blur_r, 0.1), "blur_std": _std(blur_r, 0.05), "blur_min": min(blur_r) if blur_r else 0.0,
        "blur_consistency": 1.0 - _std(blur_r, 0.5) if blur_r else 0.5,
        "opening_diversity": float(openings or 5) / 20.0, "total_games": float(len(games)),
        "avg_game_length": _mean([float(x) for x in lengths], 40.0),
        "endgame_accuracy": max(0.0, min(1.0, 1.0 - endgame_cpl / 100.0)),
    }


def heuristic(f: Dict[str, float]) -> Tuple[float, List[str]]:
    """Правила из старой версии: вероятность 0..1 и причины по-русски."""
    score, why = 0.0, []
    if f["cpl_mean"] < 15:
        score += 0.3; why.append(f"очень низкий CPL ({f['cpl_mean']:.1f})")
    elif f["cpl_mean"] < 25:
        score += 0.15; why.append(f"низкий CPL ({f['cpl_mean']:.1f})")
    if f["time_cv"] < 0.3:
        score += 0.2; why.append(f"слишком ровное время ходов (CV {f['time_cv']:.2f})")
    if f["mouse_data_available"] > 0.5:
        if f["mouse_linearity_mean"] > 0.85:
            score += 0.2; why.append(f"прямолинейная мышь ({f['mouse_linearity_mean']:.2f})")
        if f["mouse_jitter_mean"] < 0.03:
            score += 0.15; why.append(f"нет микродрожания мыши ({f['mouse_jitter_mean']:.3f})")
    if f["blur_mean"] < 0.03 and f["cpl_mean"] < 30:
        score += 0.25; why.append(f"почти не уходит со вкладки ({f['blur_mean']:.1%}) при точной игре")
    if f["time_entropy"] < 2.0:
        score += 0.1; why.append(f"предсказуемое время ходов (энтропия {f['time_entropy']:.2f})")
    return min(1.0, score), why


# ---------------------------------------------------------------- модель

class CheatDetector:
    def __init__(self):
        self.model = None
        self.feature_names: Optional[List[str]] = None
        self.trained_at: Optional[datetime] = None
        self.samples = 0
        self.accuracy: Optional[float] = None
        self.training = False
        self.last_error: Optional[str] = None

    @property
    def is_trained(self) -> bool:
        return self.model is not None and bool(self.feature_names)

    @staticmethod
    def sklearn_available() -> bool:
        import importlib.util
        return importlib.util.find_spec("sklearn") is not None

    def _vector(self, f: Dict[str, float]) -> List[float]:
        return [float(f.get(n, 0.0)) for n in self.feature_names]

    async def assess(self, tg_id: str) -> dict:
        """Оценка риска игрока: {"available", "probability", "method", "reasons", "games"}."""
        f = await extract_features(tg_id)
        if not f:
            return {"available": False, "reason": f"нужно хотя бы {MIN_GAMES} партий с живыми соперниками"}
        h_prob, why = heuristic(f)
        out = {"available": True, "method": "heuristic", "probability": round(h_prob, 3), "reasons": why,
               "games": int(f["total_games"])}
        if self.is_trained:
            try:
                prob = float(self.model.predict_proba([self._vector(f)])[0][1])
                top = sorted(zip(self.feature_names, self.model.feature_importances_), key=lambda x: -x[1])[:4]
                out.update(method="model", probability=round(prob, 3), heuristic=round(h_prob, 3),
                           top=[{"name": FEATURE_LABELS.get(n, n), "value": round(float(f.get(n, 0.0)), 3)} for n, _ in top])
            except Exception as e:
                print(f"[ML] Ошибка предсказания для {tg_id}: {e}")
        return out

    async def score_bonus(self, tg_id: str, rule_score: int) -> Tuple[int, Optional[float]]:
        """Сколько очков подозрения добавить по ML после анализа партии и какую вероятность сохранить.
        Без обученной модели очки не добавляются: эвристика только для админа."""
        if not AI_ANTICHEAT_ENABLED:
            return 0, None
        a = await self.assess(tg_id)
        if not a.get("available"):
            return 0, None
        p = a["probability"]
        if a["method"] != "model":
            return 0, p
        if p >= AI_STRONG_THRESHOLD and rule_score >= 12:
            return max(1, rule_score // 2), p  # оба детектора подозревают — усиливаем (как в старом гибридном режиме)
        if p >= AI_CONFIDENCE_THRESHOLD:
            return int((p - AI_CONFIDENCE_THRESHOLD) * 30), p  # 0–6 очков
        return 0, p

    async def training_pool(self) -> Tuple[List[str], List[str]]:
        conn = await db_connect()
        try:
            cheaters = await conn.fetch(
                "SELECT tg_id FROM users WHERE is_banned = 1 AND tg_id <> $1", str(ADMIN_TG_ID or ""))
            honest = await conn.fetch(
                """SELECT u.tg_id FROM users u
                   WHERE u.is_banned = 0 AND COALESCE(u.suspicion_score, 0) < 5 AND u.tg_id <> $1
                     AND (SELECT COUNT(*) FROM games g WHERE (g.white_tg_id = u.tg_id OR g.black_tg_id = u.tg_id)
                            AND g.result IS NOT NULL AND COALESCE(g.is_bot_game, FALSE) = FALSE) >= 10
                   ORDER BY random() LIMIT 300""", str(ADMIN_TG_ID or ""))
        finally:
            await db_release(conn)
        return [r["tg_id"] for r in cheaters], [r["tg_id"] for r in honest]

    async def train(self) -> dict:
        if self.training:
            return {"ok": False, "error": "already_training"}
        if not self.sklearn_available():
            return {"ok": False, "error": "no_sklearn"}
        self.training, self.last_error = True, None
        try:
            cheaters, honest = await self.training_pool()
            X, y = [], []
            names = None
            for label, ids in ((1, cheaters), (0, honest)):
                for uid in ids:
                    f = await extract_features(uid)
                    if f:
                        names = names or sorted(f)
                        X.append([float(f[n]) for n in names]); y.append(label)
            n_cheat = sum(y)
            if n_cheat < AI_MIN_CHEATERS or len(y) < AI_MIN_SAMPLES or n_cheat == len(y):
                res = {"ok": False, "error": "not_enough_data", "cheaters": n_cheat, "samples": len(y),
                       "need_cheaters": AI_MIN_CHEATERS, "need_samples": AI_MIN_SAMPLES}
                self.last_error = "not_enough_data"
                return res
            model, acc = await asyncio.to_thread(_fit, X, y)
            self.model, self.feature_names = model, names
            self.trained_at, self.samples, self.accuracy = datetime.now(timezone.utc), len(y), acc
            await self._save()
            print(f"[ML] Модель обучена: {len(y)} примеров ({n_cheat} читеров), точность {acc}")
            return {"ok": True, "samples": len(y), "cheaters": n_cheat, "accuracy": acc}
        except Exception as e:
            self.last_error = str(e)[:200]
            print(f"[ML] Ошибка обучения: {e}")
            return {"ok": False, "error": "train_failed"}
        finally:
            self.training = False

    async def _save(self):
        buf = io.BytesIO()
        pickle.dump({"model": self.model, "feature_names": self.feature_names}, buf)
        conn = await db_connect()
        try:
            await conn.execute(
                """INSERT INTO ml_models (model_name, model_data, trained_at, samples, accuracy)
                   VALUES ($1, $2, $3, $4, $5)
                   ON CONFLICT (model_name) DO UPDATE SET model_data = EXCLUDED.model_data,
                     trained_at = EXCLUDED.trained_at, samples = EXCLUDED.samples, accuracy = EXCLUDED.accuracy""",
                MODEL_NAME, buf.getvalue(), self.trained_at, self.samples, self.accuracy)
        finally:
            await db_release(conn)

    async def load(self) -> bool:
        """Загружает модель, сохранённую этим же приложением (таблица ml_models)."""
        conn = await db_connect()
        try:
            row = await conn.fetchrow(
                "SELECT model_data, trained_at, samples, accuracy FROM ml_models WHERE model_name = $1", MODEL_NAME)
        finally:
            await db_release(conn)
        if not row or not self.sklearn_available():
            return False
        data = pickle.loads(bytes(row["model_data"]))
        self.model, self.feature_names = data["model"], data["feature_names"]
        self.trained_at, self.samples = row["trained_at"], int(row["samples"] or 0)
        self.accuracy = float(row["accuracy"]) if row["accuracy"] is not None else None
        print(f"[ML] Модель загружена (обучена {self.trained_at}, примеров {self.samples})")
        return True

    async def status(self) -> dict:
        cheaters, honest = await self.training_pool()
        return {
            "ok": True, "enabled": AI_ANTICHEAT_ENABLED, "sklearn": self.sklearn_available(),
            "trained": self.is_trained, "training": self.training,
            "trained_at": self.trained_at.isoformat() if self.trained_at else None,
            "samples": self.samples, "accuracy": self.accuracy, "last_error": self.last_error,
            "pool_cheaters": len(cheaters), "pool_honest": len(honest),
            "need_cheaters": AI_MIN_CHEATERS, "need_samples": AI_MIN_SAMPLES,
            "retrain_hours": AI_RETRAIN_INTERVAL_HOURS,
        }


def _fit(X, y):
    """Обучение в отдельном потоке: случайный лес + точность на кросс-валидации."""
    from sklearn.ensemble import RandomForestClassifier
    from sklearn.model_selection import cross_val_score
    model = RandomForestClassifier(n_estimators=100, max_depth=10, min_samples_split=5,
                                   random_state=42, class_weight="balanced", n_jobs=1)
    folds = min(5, sum(y), len(y) - sum(y))
    acc = None
    if folds >= 2:
        acc = round(float(cross_val_score(model, X, y, cv=folds).mean()), 3)
    model.fit(X, y)
    return model, acc


detector = CheatDetector()


async def retrain_loop():
    """При старте загружает модель; раз в AI_RETRAIN_INTERVAL_HOURS пробует переобучить."""
    await asyncio.sleep(30)
    try:
        if await detector.load():
            await asyncio.sleep(AI_RETRAIN_INTERVAL_HOURS * 3600)  # свежая модель уже есть
    except Exception as e:
        print(f"[ML] Не удалось загрузить модель: {e}")
    while True:
        try:
            if AI_ANTICHEAT_ENABLED and detector.sklearn_available():
                res = await detector.train()
                if not res.get("ok") and res.get("error") == "not_enough_data":
                    print(f"[ML] Мало данных для обучения: {res.get('cheaters')} читеров, {res.get('samples')} примеров")
        except Exception as e:
            print(f"[ML] Ошибка в цикле переобучения: {e}")
        await asyncio.sleep(AI_RETRAIN_INTERVAL_HOURS * 3600)
