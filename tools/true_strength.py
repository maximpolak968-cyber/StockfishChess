"""Этап 3: оценка настоящей силы по партиям и случай «сильный игрок начал с рейтинга новичка».

Две независимые оценки в шкале рейтинга Lichess, обе учатся только на честных:
  точность — насколько хорошо играет после дебюта;
  почерк   — дебют и ритм: так, как играет человек такой силы (время не меньше 1,5 с, предходов у нас нет).
У сильного человека обе высокие. Точность мастера при почерке любителя — повод для проверки, но не доказательство.
Свой рейтинг и результат партий в оценки не входят. Проверка — каждый игрок вне своего обучения (5 частей).

python tools/true_strength.py ПАПКА [--out файл]
"""
import argparse
import collections
import json
import math
import os
import random
from statistics import fmean, median

import numpy as np

from human_norms import MIN_N, control

NEW = 1500             # наши 1200 ≈ 1500 на Lichess
ABOVE = 400            # «играет сильнее рейтинга»: точность выше рейтинга на столько
ROUNDS = 4             # случайных наборов партий на игрока
ACC = ("acpl", "match", "err")
STYLE = ("op_loss", "op_t", "cvf", "medt", "quick", "top", "rec", "think")


def game_row(g):
    if g["n"] < MIN_N or not control(g) or g["op_loss"] is None or not g["think"] or not g["op_t"]:
        return None
    return {"acpl": math.log(g["acpl"] + 5), "match": g["match"], "err": math.sqrt((g["blunders"] + g["mistakes"]) / g["n"]),
            "op_loss": math.log(g["op_loss"] + 3), "op_t": math.log(g["op_t"]), "cvf": g["cvf"], "medt": g["medt"], "quick": g["quick"],
            "top": math.log(g["top"]), "rec": g["rec"], "think": math.log(g["think"]),
            "tc": math.log(g["base"] + 40 * g["inc"]), "inc": min(g["inc"], 10) / 10,
            "elo": g["elo"], "opp": g["opp"], "win": g["win"]}


def vec(rows, names, fill):
    out = []
    for n in names:
        xs = [r[n] for r in rows if r[n] is not None]
        out.append(fmean(xs) if xs else fill)
    tc = fmean(r["tc"] for r in rows)
    return out + [tc, tc * tc, fmean(r["inc"] for r in rows)] + [x * tc for x in out]


def level_weights(y):
    """Каждые 200 пунктов рейтинга весят одинаково — иначе оценка тянется к тем, кого в данных больше."""
    b = np.clip(np.array(y) // 200, 4, 13).astype(int)
    n = np.bincount(b, minlength=14)
    return 1.0 / np.maximum(n[b], 30)


def ridge(X, y, lam=3.0):
    """Взвешенная регрессия + калибровка: у честных любого уровня оценка в среднем равна рейтингу."""
    X, y = np.array(X), np.array(y, float)
    W = level_weights(y)
    W = W / W.mean()
    mu = np.average(X, axis=0, weights=W)
    sd, b = np.sqrt(np.average((X - mu) ** 2, axis=0, weights=W)) + 1e-9, np.average(y, weights=W)
    Z = (X - mu) / sd
    w = np.linalg.solve((Z * W[:, None]).T @ Z + lam * np.eye(Z.shape[1]), (Z * W[:, None]).T @ (y - b))
    e = Z @ w
    slope = np.average(e * (y - b), weights=W) / np.average((y - b) ** 2, weights=W)      # оценка сжата к середине — растягиваем
    w = w / slope
    return lambda Q: (np.array(Q) - mu) / sd @ w + b, (mu, sd, w, b)


def samples(players, k, rnd, weak=False):
    """Наборы по k партий игрока: [(игрок, партии, рейтинг)]."""
    out = []
    for p in players:
        rows = [r for g in p["games"] if (r := game_row(g)) and (not weak or r["elo"] - r["opp"] >= 300)]
        if len(rows) >= k:
            elo = median(r["elo"] for r in rows)
            out += [(p, rnd.sample(rows, k), elo) for _ in range(ROUNDS)]
    return out


def auc(pos, neg):
    xs = sorted([(v, 1) for v in pos] + [(v, 0) for v in neg])
    s = sum(i + 1 for i, (_, t) in enumerate(xs) if t)
    return (s - len(pos) * (len(pos) + 1) / 2) / (len(pos) * len(neg))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dir")
    ap.add_argument("--out")
    a = ap.parse_args()
    P = [json.loads(x) for x in open(os.path.join(a.dir, "summaries.jsonl"), encoding="utf-8")]
    honest, marked = [p for p in P if not p["label"]], [p for p in P if p["label"]]
    fold = lambda p: int(p["id"], 16) % 5
    saved = {}
    for k in (1, 3, 5, 8, 10):
        rnd = random.Random(k)
        H, M = samples(honest, k, rnd), samples(marked, k, rnd)
        W = [x for x in samples(honest, k, rnd, weak=True) if x[2] >= 2300]
        est = {}
        for kind, names in (("acc", ACC), ("style", STYLE)):
            V = lambda S: np.array([vec(r, names, .45) for _, r, _ in S])
            vh, vm, vw = V(H), V(M), V(W) if W else None
            y, f = np.array([e for *_, e in H]), np.array([fold(p) for p, *_ in H])
            fw = np.array([fold(p) for p, *_ in W])
            h, m, w = np.zeros(len(H)), np.zeros(len(M)), np.zeros(len(W))
            for i in range(5):
                fn, par = ridge(vh[f != i], y[f != i])
                h[f == i] = fn(vh[f == i])
                m += fn(vm) / 5
                if W and (fw == i).any():
                    w[fw == i] = fn(vw[fw == i])
            est[kind] = h, m, w
            saved[f"{kind}{k}"] = [np.round(x, 5).tolist() for x in ridge(vh, y)[1]]
        print(f"\n=== партий {k}: наборов честных {len(H)}, помеченных {len(M)}")
        for kind, t in (("acc", "точность"), ("style", "почерк")):
            h = est[kind][0]
            b = collections.defaultdict(list)
            for v, (_, _, e) in zip(h, H):
                b[min(2500, max(900, int(e // 400 * 400 + 100)))].append(v)
            print(f"  {t:9} промах ±{median(abs(h - y)):.0f}; оценка по рейтингу " + "  ".join(f"{x}+:{median(v):.0f}" for x, v in sorted(b.items())))
        (ah, am, aw), (th, tm, tw) = est["acc"], est["style"]
        gap, gapm, gapw = ah - th, am - tm, aw - tw
        em, strong = np.array([e for *_, e in M]), y >= 2300
        # граница: на КАЖДОМ уровне за ней не больше 1% честных
        bands = [(0, 1400), (1400, 1800), (1800, 2200), (2200, 2500), (2500, 9999)]
        cut = max(np.quantile(gap[(y >= lo) & (y < hi)], .99) for lo, hi in bands if ((y >= lo) & (y < hi)).sum() >= 150)
        up, upm = ah >= NEW + ABOVE, (am >= NEW + ABOVE) & (em < 2000)
        print(f"  мастер против помеченного (точность обоих выше новичка): разрыв {auc(gapm[upm], gap[up & strong]):.2f},"
              f" один почерк {auc(-tm[upm], -th[up & strong]):.2f}")
        print(f"  граница разрыва {cut:.0f}")

        def split(v, g, name):
            hi = v >= NEW + ABOVE
            n = len(v)
            if n:
                print(f"    {name:34} обычный {100 * (~hi).mean():3.0f}% | сильный, поднять рейтинг {100 * (hi & (g <= cut)).mean():3.0f}%"
                      f" | на проверку {100 * (hi & (g > cut)).mean():4.1f}%   ({n})")
        print(f"  если бы у всех был рейтинг {NEW} (наши {NEW - 300}):")
        for lo, hi in ((1400, 1600), (1800, 2100), (2100, 2300), (2300, 2500), (2500, 9999)):
            q = (y >= lo) & (y < hi)
            split(ah[q], gap[q], f"честные {lo}–{hi if hi < 9999 else ''}")
        tt = np.array([p["title"] in ("GM", "IM") for p, *_ in H])
        split(ah[tt], gap[tt], "гроссмейстеры и ММ")
        split(aw, gapw, "мастера против слабых 300+")
        q = (em >= 1300) & (em < 1700)
        split(am[q], gapm[q], "помеченные 1300–1700")
        # у людей со своим рейтингом
        sus = am >= em + ABOVE
        print(f"  помеченные, играющие сильнее своего рейтинга на {ABOVE}+: {100 * sus.mean():.0f}%, из них на проверку {100 * (gapm[sus] > cut).mean():.0f}% ({sus.sum()})")
        low = tt & (ah >= NEW + ABOVE)
        print(f"  наборов ГМ/ММ с разрывом за границей: {100 * (gap[low] > cut).mean():.2f}%, разных игроков {len({p['id'] for (p, *_), g, t in zip(H, gap, tt) if t and g > cut})} из {len({p['id'] for (p, *_), t in zip(H, tt) if t})}")
    if a.out:
        json.dump({"rating": "lichess", "acc": ACC, "style": STYLE, "weights": saved}, open(a.out, "w"))


if __name__ == "__main__":
    main()
