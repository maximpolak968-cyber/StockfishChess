"""Этап 4, шаг 3: обучение новой модели и проверка.

1. По почерку (дебют и ритм) оцениваем силу игрока. 2. Считаем, насколько каждый признак отличается от обычного
для честных ТАКОЙ силы при том же контроле. 3. На этих отличиях учим модель. Рейтинг игрока не используется.
Игроки с хэшем % 5 == 4 отложены для экзамена и здесь не читаются вовсе.

4. Второй набор деревьев учим на партиях с подставленными ходами движка (tools/synth_cheaters.py).

python tools/train_cheat.py ПАПКА [--out app/models/cheat_model_v4.json.gz]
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
from true_strength import ridge                    # noqa: E402

ALL = STYLE + ACCURACY
LIMIT, MIN_G, FOLDS, SEEDS = 15, 5, 4, 4
REVIEW_N, STRONG_N = 4, 1      # ложных на проверке (из 2238 честных) у каждого набора деревьев
KINDS = ("full", "human", "half", "key", "losing", "weak", "some")
KN = np.array([1000, 1400, 1800, 2200, 2600.])
BANDS = [(0, 1400), (1400, 1800), (1800, 2200), (2200, 2500), (2500, 9999)]


def load(path, exam=False, name="features.jsonl"):
    P = []
    for line in open(os.path.join(path, name)):
        r = json.loads(line)
        if (int(r["id"], 16) % 5 == 4) != exam or len(r["games"]) < MIN_G:
            continue
        G = r["games"]
        r["F"] = np.array([[np.nan if g["f"][k] is None else g["f"][k] for k in ALL] for g in G])
        r["tc"] = np.array([[np.log(g["base"] + 40 * g["inc"]), min(g["inc"], 10) / 10] for g in G])
        r["elo"] = median(g["elo"] for g in G)
        del r["games"]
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

    def fit(self, H, M, S, rnd):
        """Первые деревья — честные против помеченных, вторые — против подставленных (S, по два способа на игрока)."""
        self.fit_base(H)
        by = {}
        for p in S:
            by.setdefault(p["id"], []).append(p)
        self.clf = self.fit_trees(H, M, rnd)
        self.clf2 = self.fit_trees(H, [x for v in by.values() for x in rnd.sample(v, min(2, len(v)))], rnd)
        return self

    def fit_trees(self, H, M, rnd):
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
        return [HistGradientBoostingClassifier(max_iter=150, learning_rate=.05, max_leaf_nodes=8, min_samples_leaf=60, l2_regularization=5,
                                               max_features=.3, random_state=s).fit(X, y, sample_weight=w) for s in range(SEEDS)]

    def score(self, sets):
        """[(первые деревья, вторые)]"""
        X = np.array([self.x(F, tc) for F, tc in sets])
        return np.array([np.mean([c.predict_proba(X)[:, 1] for c in q], axis=0) for q in (self.clf, self.clf2)]).T if len(X) else np.zeros((0, 2))

    def export(self, mp, **info):
        num = lambda a, k=6: [float("%.*g" % (k, v)) for v in np.ravel(a)]

        def dump(clf):            # порог + 1e-10: он часто равен значению из обучения, округление не должно менять ветку
            bst = []
            for c in clf:
                trees = []
                for (p,) in c._predictors:
                    n = p.nodes
                    leaf = n["is_leaf"].astype(bool)
                    trees.append([n["feature_idx"].tolist(), num(np.where(leaf, 0, n["num_threshold"] + 1e-10), 15), np.where(leaf, 0, n["left"]).tolist(),
                                  np.where(leaf, 0, n["right"]).tolist(), num(np.where(leaf, n["value"], 0))])
                bst.append({"base": float(np.ravel(c._baseline_prediction)[0]), "trees": trees})
            return bst
        mu, sd, w, b = self.par
        return info | {"version": 4, "features": ALL, "med": num(self.med, 9), "ridge": [num(mu, 12), num(sd, 12), num(w, 12), float(b)],
                       "knots": KN.tolist(), "coef": [num(c, 12) for c in self.C.T], "sd": num(self.sd, 12), "boosters": dump(self.clf),
                       "caught": {"boosters": dump(self.clf2), "map": mp}}


def fold(p):
    return int(p["id"], 16) // 5 % FOLDS


def cut(v, n):
    """Порог, выше которого ровно n честных."""
    q = np.sort(v)
    return float((q[-n] + q[-n - 1]) / 2)


def join(v, mp):
    """Общая шкала двух наборов деревьев, как в StyleModel.predict."""
    return np.maximum(v[:, 0], np.interp(v[:, 1], *zip(*mp)))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dir")
    ap.add_argument("--out", help="сохранить итоговую модель (.json.gz)")
    a = ap.parse_args()
    P, S = load(a.dir), load(a.dir, name="synth.jsonl")
    H, M = [p for p in P if not p["label"]], [p for p in P if p["label"]]
    print(f"честных {len(H)}, помеченных {len(M)}, подставленных {len(S)} (экзаменационные не читались)")
    sets = {"честные": H, "мастера (ГМ, ММ)": [p for p in H if p["title"] in ("GM", "IM")], "помеченные": M} | {k: [p for p in S if p["kind"] == k] for k in KINDS}
    r = {(k, n): np.zeros((len(v), 2)) for k, v in sets.items() for n in (LIMIT, MIN_G)}
    for i in range(FOLDS):
        no = lambda ps: [p for p in ps if fold(p) != i]
        mod = Model().fit(no(H), no(M), no(S), random.Random(1))
        for (k, n), v in r.items():
            v[[fold(p) == i for p in sets[k]]] = mod.score([(p["F"][:n], p["tc"][:n]) for p in sets[k] if fold(p) == i])
    h = r["честные", LIMIT]
    (r1, r2), (s1, s2) = ((cut(h[:, 0], n), cut(h[:, 1], n)) for n in (REVIEW_N, STRONG_N))
    mp = [[0.0, 0.0], [r2, r1], [s2, s1], [1.0, 1.0]]
    for nm, c in (("проверка", r1), ("высокий", s1)):
        for n in (LIMIT, MIN_G):
            print(f"{nm} {c:.3f}, {'до 15' if n == LIMIT else '5'} партий: " + ", ".join(
                f"{k} {(x := join(r[k, n], mp) >= c).sum()}/{len(x)}" if k in ("честные", "мастера (ГМ, ММ)") else f"{k} {100 * (join(r[k, n], mp) >= c).mean():.0f}%" for k in sets), flush=True)
    eh = np.array([p["elo"] for p in H])
    j = join(h, mp)
    print("честные за порогом по уровням:", {f"{lo}+": f"{((j >= r1) & (eh >= lo) & (eh < hi)).sum()}/{((eh >= lo) & (eh < hi)).sum()}" for lo, hi in BANDS})
    if a.out:
        mod = Model().fit(H, M, S, random.Random(1))
        d = mod.export(mp, thresholds={"review": r1, "strong": s1}, rating="не используется", source="Lichess, CC0")
        with gzip.open(a.out, "wt", encoding="utf-8") as f:
            json.dump(d, f, separators=(",", ":"))
        py = StyleModel.load(a.out)
        Q = H[:150] + M[:100]
        raw = [json.loads(x) for x in open(os.path.join(a.dir, "features.jsonl"))]
        G = {x["id"]: x["games"][:LIMIT] for x in raw}
        d = [abs(py.predict(G[p["id"]]) - v) for p, v in zip(Q, join(mod.score([(p["F"][:LIMIT], p["tc"][:LIMIT]) for p in Q]), mp))]
        print(f"сверка чистого Python со sklearn: наибольшее расхождение {max(d):.2g}; файл {os.path.getsize(a.out) // 1024} КБ")


if __name__ == "__main__":
    main()
