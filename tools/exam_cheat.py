"""Этап 5: экзамен новой модели на отложенных игроках. Запускать один раз на готовой модели: подбирать по нему ничего нельзя.

python tools/exam_cheat.py ПАПКА [--model app/models/cheat_model_v3.json.gz]
"""
import argparse
import json
import math
import os
from statistics import median

import train_cheat as tc
from app.core.cheat_features import StyleModel
from true_strength import auc

NAMES = ("новички и начинающие <1400", "любители 1400–1800", "крепкие 1800–2200", "сильные 2200–2500", "мастера 2500+")


def upper(k, n):
    """Верхняя граница доли (95%, односторонняя, Клоппер — Пирсон)."""
    lo, hi = k / n, 1.0
    for _ in range(50):
        p = (lo + hi) / 2
        c = sum(math.comb(n, i) * p ** i * (1 - p) ** (n - i) for i in range(k + 1))
        lo, hi = (p, hi) if c > .05 else (lo, p)
    return hi


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dir")
    ap.add_argument("--model", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "models", "cheat_model_v3.json.gz"))
    a = ap.parse_args()
    m = StyleModel.load(a.model)
    P = [json.loads(x) for x in open(os.path.join(a.dir, "features.jsonl"))]
    P = [p for p in P if int(p["id"], 16) % 5 == 4 and len(p["games"]) >= 5]
    for p in P:
        p["p"], p["elo"] = m.predict(p["games"][:15]), median(g["elo"] for g in p["games"])
    H, M = [p for p in P if not p["label"]], [p for p in P if p["label"]]
    print(f"экзамен: честных {len(H)}, помеченных {len(M)}; AUC новая {auc([p['p'] for p in M], [p['p'] for p in H]):.3f}, "
          f"нынешняя {auc([p['old'] or 0 for p in M], [p['old'] or 0 for p in H]):.3f}")
    for nm, key, key12, c in (("новая: проверка", "p", "p", m.d["thresholds"]["review"]), ("новая: высокий", "p", "p", m.d["thresholds"]["strong"]),
                              ("нынешняя: проверка", "old", "old1200", .857143), ("нынешняя: высокий", "old", "old1200", .88889)):
        f = lambda ps, k=key: sum((p[k] or 0) >= c for p in ps)
        ms = [p for p in H if p["elo"] >= 2300]
        print(f"\n{nm}: ложных {f(H)} из {len(H)} (с уверенностью 95% не больше {100 * upper(f(H), len(H)):.1f}%), помеченных {100 * f(M) / len(M):.0f}%,"
              f" сильные 2300+ с рейтингом 1200: {f(ms, key12)} из {len(ms)}")
        print("   по уровням: " + "; ".join(f"{n} {f(q)}/{len(q)}" for n, (lo, hi) in zip(NAMES, tc.BANDS) if (q := [p for p in H if lo <= p["elo"] < hi])))


if __name__ == "__main__":
    main()
