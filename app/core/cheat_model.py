"""
Признаки игрока и модель античита без внешних библиотек.

Одни и те же функции считают признаки и при обучении (партии Lichess с оценками и часами),
и на сервере (наши game_moves). Модель — случайный лес, выгруженный в JSON:
предсказание на чистом Python, поэтому серверу не нужен scikit-learn в памяти и нет
проблем с версиями при загрузке.

Мышь и уход со вкладки сюда не входят: в данных Lichess их нет. Они остаются в правилах
(anticheat_rules) как усилители.
"""
import gzip
import json
import math
import os
from statistics import fmean, pstdev
from typing import Dict, List, Optional

from app.core.anticheat_rules import (OPENING_SKIP, DECIDED_CP, FORCED_LEGAL, CPL_CAP, expected_acpl)

MIN_GAMES = 5
MIN_CRITICAL_PER_GAME = 8

FEATURES = [
    "games", "acpl_mean", "acpl_min", "acpl_std", "ratio_mean", "ratio_min", "ratio_p25",
    "match_mean", "match_max", "blunder_rate", "mistake_rate", "perfect_rate",
    "cpl_p25", "cpl_median", "cpl_p75", "time_cv_mean", "time_cv_min", "think_share_mean",
    "fast_rate", "time_cpl_corr", "acpl_consistency", "suspicious_share",
]

LABELS = {
    "games": "партий в выборке", "acpl_mean": "средний CPL", "acpl_min": "лучшая партия (CPL)", "acpl_std": "разброс CPL по партиям",
    "ratio_mean": "CPL к норме рейтинга", "ratio_min": "лучшая партия к норме", "ratio_p25": "четверть лучших партий к норме",
    "match_mean": "ходы без потерь (≤5 сп)", "match_max": "максимум ходов без потерь", "blunder_rate": "доля грубых ошибок",
    "mistake_rate": "доля ошибок", "perfect_rate": "доля идеальных ходов", "cpl_p25": "CPL, 25-й перцентиль",
    "cpl_median": "медианный CPL", "cpl_p75": "CPL, 75-й перцентиль", "time_cv_mean": "неровность времени ходов",
    "time_cv_min": "самое ровное время в партии", "think_share_mean": "доля времени на ход", "fast_rate": "доля ходов быстрее 1 с",
    "time_cpl_corr": "связь времени и точности", "acpl_consistency": "стабильность точности", "suspicious_share": "доля подозрительных партий",
}


def _pct(xs, q):
    s = sorted(xs)
    k = (len(s) - 1) * q / 100.0
    lo, hi = math.floor(k), math.ceil(k)
    return float(s[lo] + (s[hi] - s[lo]) * (k - lo))


def _corr(a, b):
    if len(a) < 5:
        return 0.0
    ma, mb = fmean(a), fmean(b)
    sa, sb = pstdev(a), pstdev(b)
    if sa == 0 or sb == 0:
        return 0.0
    return float(sum((x - ma) * (y - mb) for x, y in zip(a, b)) / (len(a) * sa * sb))


def game_summary(moves: List[Dict], rating: int, base_sec: int, inc_sec: int = 0) -> Optional[Dict]:
    """Сводка одной партии игрока по значимым ходам (без дебюта, решённых позиций и вынужденных ходов).
    moves: [{move_number, cpl, duration_ms, legal, eval_before}]."""
    crit = [m for m in moves
            if m.get("cpl") is not None and int(m.get("move_number") or 0) > OPENING_SKIP
            and (m.get("legal") is None or m["legal"] > FORCED_LEGAL)
            and (m.get("eval_before") is None or abs(m["eval_before"]) <= DECIDED_CP)]
    if len(crit) < MIN_CRITICAL_PER_GAME:
        return None
    cpls = [min(float(m["cpl"]), CPL_CAP) for m in crit]
    acpl = fmean(cpls)
    exp = expected_acpl(rating, base_sec)
    times = [float(m["duration_ms"]) for m in crit if m.get("duration_ms") is not None and m["duration_ms"] >= 0]
    budget = (base_sec / 40.0 + inc_sec) * 1000.0 if base_sec else 0
    cv = (pstdev(times) / fmean(times)) if len(times) >= 5 and fmean(times) > 0 else None
    paired = [(float(m["duration_ms"]), min(float(m["cpl"]), CPL_CAP)) for m in crit if m.get("duration_ms") is not None]
    match = sum(1 for c in cpls if c <= 5) / len(cpls)
    return {
        "acpl": acpl, "ratio": acpl / exp, "match": match, "cpls": cpls,
        "blunders": sum(1 for c in cpls if c >= 150), "mistakes": sum(1 for c in cpls if 50 <= c < 150),
        "perfect": sum(1 for c in cpls if c == 0), "n": len(cpls),
        "time_cv": cv, "think_share": (fmean(times) / budget) if times and budget else None,
        "fast": sum(1 for t in times if t < 1000), "n_times": len(times),
        "pairs": paired,
        "suspicious": acpl / exp < 0.45 and match >= 0.60,
    }


def player_features(summaries: List[Dict]) -> Optional[Dict[str, float]]:
    """Признаки игрока по сводкам его партий (не меньше MIN_GAMES)."""
    g = [s for s in summaries if s]
    if len(g) < MIN_GAMES:
        return None
    acpls = [s["acpl"] for s in g]
    ratios = [s["ratio"] for s in g]
    matches = [s["match"] for s in g]
    allc = [c for s in g for c in s["cpls"]]
    total = len(allc)
    cvs = [s["time_cv"] for s in g if s["time_cv"] is not None]
    shares = [s["think_share"] for s in g if s["think_share"] is not None]
    nt = sum(s["n_times"] for s in g)
    pairs = [p for s in g for p in s["pairs"]]
    mean_acpl = fmean(acpls)
    return {
        "games": float(len(g)), "acpl_mean": mean_acpl, "acpl_min": min(acpls), "acpl_std": pstdev(acpls),
        "ratio_mean": fmean(ratios), "ratio_min": min(ratios), "ratio_p25": _pct(ratios, 25),
        "match_mean": fmean(matches), "match_max": max(matches),
        "blunder_rate": sum(s["blunders"] for s in g) / total, "mistake_rate": sum(s["mistakes"] for s in g) / total,
        "perfect_rate": sum(s["perfect"] for s in g) / total,
        "cpl_p25": _pct(allc, 25), "cpl_median": _pct(allc, 50), "cpl_p75": _pct(allc, 75),
        "time_cv_mean": fmean(cvs) if cvs else 1.0, "time_cv_min": min(cvs) if cvs else 1.0,
        "think_share_mean": fmean(shares) if shares else 1.0,
        "fast_rate": (sum(s["fast"] for s in g) / nt) if nt else 0.0,
        "time_cpl_corr": _corr([p[0] for p in pairs], [p[1] for p in pairs]),
        "acpl_consistency": pstdev(acpls) / mean_acpl if mean_acpl > 0 else 0.0,
        "suspicious_share": sum(1 for s in g if s["suspicious"]) / len(g),
    }


# ---------------------------------------------------------------- модель в JSON

class ForestModel:
    """Случайный лес из JSON: деревья в виде массивов (как tree_ у scikit-learn) + калибровка вероятности."""

    def __init__(self, data: Dict):
        self.data = data
        self.features: List[str] = data["features"]
        self.trees = data["trees"]
        self.calib = data.get("calibration")
        self.thresholds = data.get("thresholds", {})
        self.importance = data.get("importance", {})

    @classmethod
    def load(cls, path: str) -> Optional["ForestModel"]:
        if not os.path.exists(path):
            return None
        opener = gzip.open if path.endswith(".gz") else open
        with opener(path, "rt", encoding="utf-8") as f:
            return cls(json.load(f))

    @classmethod
    def from_json(cls, text: str) -> "ForestModel":
        return cls(json.loads(text))

    def _tree(self, t, x) -> float:
        node = 0
        left, right, feat, thr, val = t["l"], t["r"], t["f"], t["t"], t["v"]
        while left[node] != -1:
            node = left[node] if x[feat[node]] <= thr[node] else right[node]
        return val[node]

    def raw(self, feats: Dict[str, float]) -> float:
        x = [float(feats.get(n, 0.0)) for n in self.features]
        return sum(self._tree(t, x) for t in self.trees) / len(self.trees)

    def predict(self, feats: Dict[str, float]) -> float:
        p = self.raw(feats)
        if self.calib:
            xs, ys = self.calib["x"], self.calib["y"]
            if p <= xs[0]:
                return ys[0]
            if p >= xs[-1]:
                return ys[-1]
            for i in range(1, len(xs)):
                if p <= xs[i]:
                    span = xs[i] - xs[i - 1] or 1.0
                    return ys[i - 1] + (ys[i] - ys[i - 1]) * (p - xs[i - 1]) / span
        return p

    def top_reasons(self, feats: Dict[str, float], n: int = 4) -> List[Dict]:
        ranked = sorted(self.importance.items(), key=lambda kv: -kv[1])[:n]
        return [{"name": LABELS.get(k, k), "value": round(float(feats.get(k, 0.0)), 3)} for k, _ in ranked]


def export_forest(forest, features: List[str], calibration=None, thresholds=None, metrics=None, source="") -> Dict:
    """Выгрузка обученного sklearn RandomForestClassifier в JSON (вызывается только при обучении)."""
    trees = []
    for est in forest.estimators_:
        t = est.tree_
        prob = []
        for v in t.value[:, 0, :]:
            s = float(v.sum())
            prob.append(round(float(v[1]) / s, 5) if s else 0.0)
        trees.append({"l": t.children_left.tolist(), "r": t.children_right.tolist(), "f": t.feature.tolist(),
                      "t": [round(float(x), 6) for x in t.threshold], "v": prob})
    return {"version": 2, "features": features, "trees": trees, "calibration": calibration,
            "thresholds": thresholds or {}, "metrics": metrics or {}, "source": source,
            "importance": {f: round(float(i), 5) for f, i in zip(features, forest.feature_importances_)}}
