"""Этап 2, шаг 2: нормы человеческой игры по рейтингу и контролю времени.

Учится на 70% честных игроков, проверяется на остальных 30% (делит по хэшу игрока).
Норма = обычное значение (медиана) и граница редкого: не больше 1 из 100 честных. Считается для партии
и для серии (среднее по 5+ партиям одного контроля). Пишет human_norms.json: только числа.

python tools/human_norms.py ПАПКА [--out файл]
"""
import argparse
import collections
import json
import math
import os
from statistics import fmean, median

CONTROLS = {"блиц": (180, 480), "рапид": (480, 10 ** 9)}       # секунды на 40 ходов: база + 40 × добавление
KNOTS = list(range(900, 2701, 200))                            # рейтинг Lichess
WINDOW = 200
SERIES = 5
# признак: (преобразование, в какую сторону подозрительно)
METRICS = {"acpl": (lambda g: math.log(g["acpl"] + 5), -1), "match": (lambda g: g["match"], 1),
           "errors": (lambda g: math.sqrt((g["blunders"] + g["mistakes"]) / g["n"]), -1),
           "cv": (lambda g: g["cv"], -1), "think": (lambda g: g["think"] and math.log(g["think"]), 0)}
BACK = {"acpl": lambda v: math.exp(v) - 5, "errors": lambda v: max(0, v) ** 2, "think": math.exp}
MIN_N = 12                                                     # как MIN_CRITICAL на сервере


def control(g):
    s = g["base"] + 40 * g["inc"]
    return next((c for c, (a, b) in CONTROLS.items() if a <= s < b), None)


def pct(xs, q):
    s = sorted(xs)
    k = (len(s) - 1) * q
    lo = int(k)
    return s[lo] + (s[min(lo + 1, len(s) - 1)] - s[lo]) * (k - lo)


def points(players, m, c):
    """(рейтинг, значение) по партиям и по сериям."""
    f, games, series = METRICS[m][0], [], []
    for p in players:
        xs = [(g["elo"], f(g)) for g in p["games"] if g["n"] >= MIN_N and control(g) == c and g[
            "acpl" if m == "errors" else m] is not None]
        games += xs
        if len(xs) >= SERIES:
            series.append((median(e for e, _ in xs), fmean(v for _, v in xs)))
    return {"партия": games, "серия": series}


def fit(pts, side):
    """Медиана и разброс в узлах рейтинга + общая граница редкого в единицах разброса."""
    med, sp, cnt = [], [], []
    for k in KNOTS:
        xs = [v for e, v in pts if abs(e - k) <= WINDOW]
        cnt.append(len(xs))
        if len(xs) < 40:
            med.append(None), sp.append(None)
            continue
        m = median(xs)
        med.append(m), sp.append((pct(xs, .84) - pct(xs, .16)) / 2 or 1e-6)
    out = {"med": med, "spread": sp, "n": cnt}
    z = [x for x in ((v - at(out, e)[0]) / at(out, e)[1] for e, v in pts)]
    out["rare"] = pct(z, .99 if side > 0 else .01) if side else None
    return out


def at(n, elo):
    ks = [i for i, v in enumerate(n["med"]) if v is not None]
    e = max(KNOTS[ks[0]], min(KNOTS[ks[-1]], elo))
    for i, j in zip(ks, ks[1:]):
        if KNOTS[i] <= e <= KNOTS[j]:
            w = (e - KNOTS[i]) / (KNOTS[j] - KNOTS[i])
            return tuple(n[x][i] + (n[x][j] - n[x][i]) * w for x in ("med", "spread"))
    return n["med"][ks[0]], n["spread"][ks[0]]


def is_rare(n, elo, v, side):
    m, s = at(n, elo)
    return ((v - m) / s - n["rare"]) * side > 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dir")
    ap.add_argument("--out")
    a = ap.parse_args()
    P = [json.loads(x) for x in open(os.path.join(a.dir, "summaries.jsonl"), encoding="utf-8")]
    for p in P:
        p["games"] = [g for g in p["games"] if control(g)]
    honest = [p for p in P if not p["label"]]
    marked = [p for p in P if p["label"]]
    test = [p for p in honest if int(p["id"], 16) % 10 < 3]
    train = [p for p in honest if int(p["id"], 16) % 10 >= 3]
    print(f"честных для норм {len(train)}, отложено {len(test)}, помеченных {len(marked)}")
    N = {m: {c: {} for c in CONTROLS} for m in METRICS}
    for m, (_, side) in METRICS.items():
        for c in CONTROLS:
            tr, te, ma = (points(x, m, c) for x in (train, test, marked))
            for kind in ("партия", "серия"):
                n = N[m][c][kind] = fit(tr[kind], side)
                back = BACK.get(m, lambda v: v)
                row = []
                for k, md, s in zip(KNOTS, n["med"], n["spread"]):
                    if md is not None:
                        row.append(f"{k}:{back(md):.3g}" + (f"/{back(md + n['rare'] * s):.3g}" if side else ""))
                print(f"\n{m} {c} {kind} (обычно/редко)  " + "  ".join(row))
                if side:
                    bins = collections.defaultdict(list)
                    for e, v in te[kind]:
                        bins[min(2400, max(900, int(e // 300 * 300)))].append(is_rare(n, e, v, side))
                    hit = [is_rare(n, e, v, side) for e, v in ma[kind]]
                    print("   отложенные за границей: " + "  ".join(f"{b}+:{sum(x)}/{len(x)}" for b, x in sorted(bins.items()))
                          + f"  | всего {100 * fmean(x for y in bins.values() for x in y):.1f}%  | помеченные {100 * fmean(hit):.1f}% из {len(hit)}")
    if a.out:
        json.dump({"source": "Lichess, CC0", "rating": "lichess", "knots": KNOTS, "controls": {k: v[0] for k, v in CONTROLS.items()},
                   "norms": N}, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"),
                  default=lambda x: round(x, 4))
    return N, honest, marked


if __name__ == "__main__":
    main()
