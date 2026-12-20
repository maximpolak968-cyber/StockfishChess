"""Этап 4, шаг 3: обучение новой модели и сравнение с нынешней на одних игроках.

1. По почерку (дебют и ритм) оцениваем силу игрока. 2. Считаем, насколько каждый признак отличается от обычного
для честных ТАКОЙ силы при том же контроле. 3. На этих отличиях учим модель. Рейтинг игрока не используется.
Игроки с хэшем % 5 == 4 отложены для экзамена и здесь не читаются вовсе.

python tools/train_cheat.py ПАПКА [--out app/models/cheat_model_v3.json.gz]
"""
import argparse
import gzip
import json
import os
import random
import sys
from statistics import median

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from app.core.cheat_features import ACCURACY, STYLE, StyleModel     # noqa: E402
from true_strength import auc, ridge                    # noqa: E402

ALL = STYLE + ACCURACY
LIMIT, MIN_G, FOLDS, SEEDS = 15, 5, 4, 4
KN = np.array([1000, 1400, 1800, 2200, 2600.])
BANDS = [(0, 1400), (1400, 1800), (1800, 2200), (2200, 2500), (2500, 9999)]


def load(path, exam=False):
    P = []
    for line in open(os.path.join(path, "features.jsonl")):
        r = json.loads(line)
        if (int(r["id"], 16) % 5 == 4) != exam or len(r["games"]) < MIN_G:
            continue
        G = r["games"]
        r["F"] = np.array([[np.nan if g["f"][k] is None else g["f"][k] for k in ALL] for g in G])
        r["tc"] = np.array([[np.log(g["base"] + 40 * g["inc"]), min(g["inc"], 10) / 10] for g in G])
        r["elo"] = median(g["elo"] for g in G)
        r["weak"] = np.array([g["elo"] - g["opp"] >= 300 for g in G])
        P.append(r)
    return P


def hats(T):
    T = np.clip(T, KN[0], KN[-1])
    return np.array([np.interp(T, KN, np.eye(len(KN))[i]) for i in range(len(KN))]).T


class Model:
    """Почерк → сила → отличия от нормы этой силы → классификатор."""

    def fill(self, F):
        return np.where(np.isnan(F), self.med, F)

    def style_x(self, F, tc):
        s, t = self.fill(F)[:, :len(STYLE)].mean(0), tc.mean(0)
        return np.r_[s, t, t[0] ** 2, s * t[0]]

    def fit_base(self, H):
        self.med = np.nanmedian(np.vstack([p["F"] for p in H]), axis=0)
        self.T, par = ridge([self.style_x(p["F"], p["tc"]) for p in H], [p["elo"] for p in H])
        self.par = par
        t = self.T([self.style_x(p["F"], p["tc"]) for p in H])
        F = np.vstack([p["F"] for p in H])
        tc = np.vstack([p["tc"] for p in H])
        B = self.basis(np.repeat(t, [len(p["F"]) for p in H]), tc)
        self.C, self.sd = [], []
        for j in range(F.shape[1]):
            ok = ~np.isnan(F[:, j])
            b = B[ok]
            c = np.linalg.solve(b.T @ b + 1.0 * np.eye(b.shape[1]), b.T @ F[ok, j])
            self.C.append(c), self.sd.append((F[ok, j] - b @ c).std())
        self.C, self.sd = np.array(self.C).T, np.array(self.sd)

    def basis(self, t, tc):
        return np.c_[hats(t), tc[:, :1] - 6, (tc[:, :1] - 6) ** 2, tc[:, 1:], (tc[:, :1] - 6) * ((t[:, None] - 1800) / 400)]

    def x(self, F, tc):
        t = self.T([self.style_x(F, tc)])[0]
        Z = (F - self.basis(np.full(len(F), t), tc) @ self.C) / self.sd
        n = (~np.isnan(Z)).sum(0)
        Z0 = np.where(np.isnan(Z), 0, Z)
        mean = Z0.sum(0) / (n + 1)                           # мало партий с признаком — ближе к норме
        A = Z[:, [ALL.index("acpl"), ALL.index("match"), ALL.index("wl"), ALL.index("cvf")]]
        srt = np.sort(A, axis=0)
        q = max(1, len(F) // 4)
        return np.r_[mean, srt[:q].mean(0), srt[-q:].mean(0), A.std(0)]

    def fit(self, H, M, rnd):
        self.fit_base(H)
        X, y, w = [], [], []
        lev = np.bincount([min(13, max(4, int(p["elo"] // 200))) for p in H], minlength=14)
        for lab, ps in ((0, H), (1, M)):
            for p in ps:
                sets = [np.arange(len(p["F"]))[:LIMIT]]
                for _ in range(2):
                    sets.append(np.array(rnd.sample(range(len(p["F"])), rnd.randint(MIN_G, min(LIMIT, len(p["F"]))))))
                for s in sets:
                    X.append(self.x(p["F"][s], p["tc"][s])), y.append(lab)
                    w.append(1 / len(M) if lab else 1 / lev[min(13, max(4, int(p["elo"] // 200)))] / (lev > 0).sum())
        X, y, w = np.array(X), np.array(y), np.array(w) / np.mean(w)
        from sklearn.ensemble import HistGradientBoostingClassifier
        self.clf = [HistGradientBoostingClassifier(max_iter=150, learning_rate=.05, max_leaf_nodes=8, min_samples_leaf=60, l2_regularization=5,
                                                   max_features=.3, random_state=s).fit(X, y, sample_weight=w) for s in range(SEEDS)]
        return self

    def score(self, sets):
        X = np.array([self.x(F, tc) for F, tc in sets])
        return np.mean([c.predict_proba(X)[:, 1] for c in self.clf], axis=0)

    def export(self, **info):
        num = lambda a, k=6: [float("%.*g" % (k, v)) for v in np.ravel(a)]
        bst = []                  # порог + 1e-7: он часто равен значению из обучения, округление не должно менять ветку
        for c in self.clf:
            trees = []
            for (p,) in c._predictors:
                n = p.nodes
                leaf = n["is_leaf"].astype(bool)
                trees.append([n["feature_idx"].tolist(), num(np.where(leaf, 0, n["num_threshold"] + 1e-7), 12), np.where(leaf, 0, n["left"]).tolist(),
                              np.where(leaf, 0, n["right"]).tolist(), num(np.where(leaf, n["value"], 0))])
            bst.append({"base": float(np.ravel(c._baseline_prediction)[0]), "trees": trees})
        mu, sd, w, b = self.par
        return info | {"version": 3, "features": ALL, "med": num(self.med, 9), "ridge": [num(mu, 12), num(sd, 12), num(w, 12), float(b)],
                       "knots": KN.tolist(), "coef": [num(c, 12) for c in self.C.T], "sd": num(self.sd, 12), "boosters": bst}


def fold(p):
    return int(p["id"], 16) // 5 % FOLDS


def cuts(v, elo, lim):
    """Граница, за которой на каждом уровне рейтинга не больше lim честных."""
    return max(np.quantile(v[(elo >= lo) & (elo < hi)], 1 - lim, method="higher") for lo, hi in BANDS)


def report(name, h, m, elo, extra=""):
    row = [f"AUC {auc(list(m), list(h)):.3f}"]
    for lim in (.01, .003):
        c = np.quantile(h, 1 - lim, method="higher")
        row.append(f"ложных {100 * lim:.1f}%: ловит {100 * (m > c).mean():4.1f}% (по уровням не хуже: {100 * (m > cuts(h, elo, lim)).mean():4.1f}%)")
    print(f"{name:34}" + " | ".join(row) + extra, flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dir")
    ap.add_argument("--out", help="сохранить итоговую модель (.json.gz)")
    a = ap.parse_args()
    P = load(a.dir)
    H, M = [p for p in P if not p["label"]], [p for p in P if p["label"]]
    eh, em = np.array([p["elo"] for p in H]), np.array([p["elo"] for p in M])
    print(f"честных {len(H)}, помеченных {len(M)} (экзаменационные не читались)")
    old = lambda key, ps: np.array([p[key] if p[key] is not None else 0 for p in ps])
    report("нынешняя, до 15 партий", old("old", H), old("old", M), eh)
    report("нынешняя, 5 партий", old("old5", H), old("old5", M), eh)
    r = {k: np.zeros(n) for k, n in (("h", len(H)), ("m", len(M)), ("h5", len(H)), ("m5", len(M)))}
    weak = []
    rnd = random.Random(1)
    for i in range(FOLDS):
        mod = Model().fit([p for p in H if fold(p) != i], [p for p in M if fold(p) != i], rnd)
        for ps, n in ((H, "h"), (M, "m")):
            f = np.array([fold(p) for p in ps]) == i
            mine = [p for p in ps if fold(p) == i]
            r[n][f] = mod.score([(p["F"][:LIMIT], p["tc"][:LIMIT]) for p in mine])
            r[n + "5"][f] = mod.score([(p["F"][:5], p["tc"][:5]) for p in mine])
        w = [p for p in H if fold(p) == i and p["elo"] >= 2200 and p["weak"].sum() >= MIN_G]
        weak += mod.score([(p["F"][p["weak"]][:LIMIT], p["tc"][p["weak"]][:LIMIT]) for p in w]).tolist()
    report("новая, до 15 партий", r["h"], r["m"], eh)
    report("новая, 5 партий", r["h5"], r["m5"], eh)
    rev, strong = (float(np.quantile(r["h"], 1 - q, method="higher")) for q in (.003, .001))
    tit = np.array([p["title"] in ("GM", "IM") for p in H])
    # помеченные, у которых точность и правда выше, чем у 90% честных того же рейтинга
    acc = lambda p: p["F"][:LIMIT, ALL.index("acpl")].mean()
    ha = np.array([acc(p) for p in H])
    sharp = np.array([acc(p) < np.quantile(ha[abs(eh - p["elo"]) <= 150], .1) for p in M])
    print(f"\nпомеченных, играющих точнее 90% честных своего рейтинга: {sharp.sum()} из {len(M)}")
    OR, OS = .857143, .88889
    for name, h, h12, m, c in (("нынешняя, порог сайта «проверка»", old("old", H), old("old1200", H), old("old", M), OR),
                               ("нынешняя, порог сайта «высокий»", old("old", H), old("old1200", H), old("old", M), OS),
                               (f"новая, проверка {rev:.3f}", r["h"], r["h"], r["m"], rev), (f"новая, высокий {strong:.3f}", r["h"], r["h"], r["m"], strong)):
        n = lambda v: f"{(v >= c).sum()} из {len(v)}"
        print(f"{name:36} честные {n(h)}; ГМ и ММ {n(h[tit])}; ГМ и ММ с рейтингом 1200 {n(h12[tit])}; все 2300+ с рейтингом 1200 {n(h12[eh >= 2300])};"
              f" помеченные {100 * (m >= c).mean():.0f}%, точные помеченные {100 * (m[sharp] >= c).mean():.0f}%")
    print(f"мастера только против слабых на 300+: {sum(v >= rev for v in weak)} из {len(weak)}")
    c = [rev, strong]
    print("новая, 5 партий при тех же порогах: честные", [(r["h5"] >= x).sum() for x in c], "помеченные %", [round(100 * (r["m5"] >= x).mean()) for x in c])
    print("честные за порогом по уровням:", {f"{lo}+": f"{((r['h'] >= rev) & (eh >= lo) & (eh < hi)).sum()}/{((eh >= lo) & (eh < hi)).sum()}" for lo, hi in BANDS})
    if a.out:
        mod = Model().fit(H, M, random.Random(1))
        d = mod.export(thresholds={"review": round(rev, 4), "strong": round(strong, 4)}, rating="не используется", source="Lichess, CC0")
        with gzip.open(a.out, "wt", encoding="utf-8") as f:
            json.dump(d, f, separators=(",", ":"))
        py = StyleModel.load(a.out)
        Q = (H[:150] + M[:100])
        d = [abs(py.predict(p["games"][:LIMIT]) - v) for p, v in zip(Q, mod.score([(p["F"][:LIMIT], p["tc"][:LIMIT]) for p in Q]))]
        print(f"сверка чистого Python со sklearn: наибольшее расхождение {max(d):.2g}; файл {os.path.getsize(a.out) // 1024} КБ")
        imp = np.mean([np.bincount(np.concatenate([t[0].nodes["feature_idx"][t[0].nodes["is_leaf"] == 0] for t in c._predictors]),
                                   weights=np.concatenate([t[0].nodes["gain"][t[0].nodes["is_leaf"] == 0] for t in c._predictors]), minlength=len(ALL) + 12) for c in mod.clf], axis=0)
        nm = ALL + [f"{k}_{s}" for s in ("мин", "макс", "разброс") for k in ("acpl", "match", "wl", "cvf")]
        print("важнее всего:", ", ".join(f"{nm[i]} {100 * imp[i] / imp.sum():.0f}%" for i in np.argsort(-imp)[:12]))


if __name__ == "__main__":
    main()
