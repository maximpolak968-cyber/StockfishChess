"""Обучение v5: к признакам v4 добавлена «норма позиции» — как часто человек такой силы за такое время ходит точно.

Игроки: прошлые данные (moves.jsonl) и новые из архива (big/moves.jsonl). Новые делятся по хэшу % 10:
0–2 — обучение, 3–5 — выбор порогов, 6–9 — экзамен (здесь не читаются, см. exam_cheat5.py).

python tools/train_cheat5.py ПАПКА --out app/models/cheat_model_v5.json.gz [--honest 8000]
"""
import argparse
import gzip
import json
import os
import random
import sys
import time
from concurrent.futures import ProcessPoolExecutor

import numpy as np
from sklearn.ensemble import HistGradientBoostingClassifier as Trees

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import synth_cheaters as syn                                                   # noqa: E402
import train_cheat as tc                                                       # noqa: E402
from app.core.cheat_features import NORM_FEATURES, StyleModel, move_rows        # noqa: E402

LIMIT, MIN_G, SEEDS = 15, 5, 4
KEYS = syn.KEYS + ("check",)
TRAIN, TUNE, EXAM = (0, 1, 2), (3, 4, 5), (6, 7, 8, 9)
PLACEBO = ("время", "сдвиг", "перестановка")      # изменения без подсказок: модель на них реагировать не должна


def part(i):
    return int(i, 16) // 60 % 10     # делитель — чтобы не совпасть с прежними делениями (% 5, // 5 % 4) и с корзинами файлов


def placebo(g, mode, rnd):
    ms, lag, up = [list(m) for m in g["m"]], rnd.uniform(.5, 4), 0
    if mode == "время":
        for m in ms[5:]:
            m[4] += int(lag * 1000 * rnd.uniform(.5, 1.5))
    elif mode == "сдвиг":
        for m in ms[8:]:
            if rnd.random() < .5:
                up += rnd.choice([0, 0, 10, 20, 40])
            m[2] = min(3000, m[2] + up)
    else:
        k = [x for x in range(8, len(ms)) if rnd.random() < .5]
        v = [ms[x][1] for x in k]
        rnd.shuffle(v)
        for x, y in zip(k, v):
            ms[x][1] = y
    return ms


def player(r, kind=""):
    """Игрок → {F, tc, mv, games}; kind — способ жульничать или изменение без подсказок."""
    rnd, res = random.Random(r["id"] + kind), []
    for g in r["games"]:
        if g["base"] + 40 * g["inc"] < 180:
            continue
        m = g["m"]
        if kind in PLACEBO:
            m = placebo(g, kind, rnd)
        elif kind and (kind != "some" or rnd.random() < .4):
            m = syn.cheat(g, kind, rnd)
        f = syn.feats(m, g)
        if f:
            f["mv"] = move_rows([dict(zip(KEYS, x)) for x in m], g["base"], g["inc"])
            res.append(f)
        if len(res) >= LIMIT:
            break
    if len(res) < MIN_G:
        return None
    return {"id": r["id"], "label": r["label"], "kind": kind, "title": r["title"], "elo": float(np.median([g["elo"] for g in res])),
            "F": np.array([[np.nan if g["f"][k] is None else g["f"][k] for k in tc.ALL] for g in res]),
            "tc": np.array([[np.log(g["base"] + 40 * g["inc"]), min(g["inc"], 10) / 10] for g in res]),
            "mv": [np.array(g["mv"], np.float32).reshape(-1, 13) for g in res]}


def init(d):
    syn.LOSS = json.load(open(os.path.join(d, "engine_loss.json")))


def load_one(job):
    line, kinds = job
    r = json.loads(line)
    if r["label"]:
        kinds = 0
    ks = random.Random(r["id"]).sample(syn.KINDS, kinds) if isinstance(kinds, int) else kinds
    return [p for p in (player(r, k) for k in ["", *ks]) if p]


class Model5(tc.Model):
    def strength_of(self, p):
        return float(round(self.T([self.style_x(p["F"], p["tc"])])[0]))

    def fit_norm(self, H, moves, iters):
        X = []
        for p in H:
            a = np.vstack(p["mv"])
            X.append(np.c_[np.full(len(a), self.strength_of(p), np.float32), a])
        X = np.vstack(X)
        rng = np.random.default_rng(1)
        X = X[rng.permutation(len(X))]
        k = min(200000, len(X) // 10)
        hold, X = X[:k], X[k:k + moves]
        self.net = Trees(max_iter=iters, learning_rate=.15, max_leaf_nodes=24, min_samples_leaf=400, early_stopping=False, random_state=1).fit(X[:, :-1], X[:, -1])
        q = self.net.predict_proba(hold[:, :-1])[np.arange(len(hold)), hold[:, -1].astype(int)]
        base = np.bincount(hold[:, -1].astype(int), minlength=4) / len(hold)
        print(f"норма позиции: выучена на {len(X):,} ходах; неожиданность хода {-np.log(q).mean():.4f} (без неё {-(base * np.log(base)).sum():.4f})", flush=True)
        L = np.array(syn.LOSS)
        self.engine = np.array([(L <= 5).mean(), ((L > 5) & (L < 50)).mean(), ((L >= 50) & (L < 150)).mean(), max(.002, (L >= 150).mean())])

    def norm_rows(self, ps):
        """Для каждого игрока — таблица партий × 11, как StyleModel._norm_game."""
        out = []
        for a in range(0, len(ps), 400):
            chunk = ps[a:a + 400]
            B = np.vstack([np.c_[np.full(sum(map(len, p["mv"])), self.strength_of(p), np.float32), np.vstack(p["mv"])] for p in chunk])
            Q, c = self.net.predict_proba(B[:, :-1]), B[:, -1].astype(int)
            ratio = self.engine[c] / Q[np.arange(len(c)), c]
            hit, l5, l2 = (c == 0) - Q[:, 0], np.log(.5 * ratio + .5), np.log(.2 * ratio + .8)
            bad, k = (c >= 2) - (Q[:, 2] + Q[:, 3]), 0
            mean = lambda v, w: v[w].mean() if w.sum() >= 3 else np.nan
            for p in chunk:
                E = []
                for m in p["mv"]:
                    s = slice(k, k + len(m))
                    k += len(m)
                    t = B[s, 10]
                    hard, slow, beh, al = Q[s, 0] < .3, t > np.median(t) if len(m) else np.zeros(0, bool), B[s, 3] <= -80, np.ones(len(m), bool)
                    E.append([mean(hit[s], al), mean(l5[s], al), mean(l2[s], al), mean(bad[s], al), mean(hit[s], hard), mean(bad[s], slow),
                              mean(hit[s], slow), mean(l5[s], slow), mean(l5[s], beh), mean(l5[s], ~beh), mean(bad[s], beh)])
                out.append(np.array(E))
        return out

    def x5(self, F, E, t):
        n = (~np.isnan(E)).sum(0)
        E0 = np.nan_to_num(E)
        s, q = np.sort(E0[:, :4], axis=0), max(1, len(E) // 4)
        return np.r_[self.x(F, t), E0.sum(0) / (n + 1), s[:q].mean(0), s[-q:].mean(0), s.std(0), E0[:, 1].mean() * np.sqrt(len(E))]

    def design(self, ps, rnd, extra):
        X, who = [], []
        for i, (p, E) in enumerate(zip(ps, self.norm_rows(ps))):
            N = len(E)
            sets = [np.arange(N)] + [np.array(rnd.sample(range(N), rnd.randint(MIN_G, N))) for _ in range(extra)]
            for s in sets:
                X.append(self.x5(p["F"][s], E[s], p["tc"][s]))
                who.append(i)
        return np.array(X), np.array(who)

    def fit5(self, H, M, S, rnd, moves, iters):
        self.fit_base(H)
        self.fit_norm(H, moves, iters)
        band = np.array([min(13, max(4, int(p["elo"] // 200))) for p in H])
        lev = np.bincount(band, minlength=14).clip(150)              # редкие уровни не раздуваем
        Xh, wh = self.design(H, rnd, 1)
        clf = []
        for bad in (M, S):
            Xb, _ = self.design(bad, rnd, 1)
            w = np.r_[(1 / lev[band])[wh], np.ones(len(Xb))]
            w[:len(Xh)] /= w[:len(Xh)].sum()
            w[len(Xh):] /= len(Xb)
            X, y = np.vstack([Xh, Xb]), np.r_[np.zeros(len(Xh)), np.ones(len(Xb))]
            clf.append([Trees(max_iter=220, learning_rate=.05, max_leaf_nodes=8, min_samples_leaf=80, l2_regularization=5, max_features=.3,
                              early_stopping=False, random_state=s).fit(X, y, sample_weight=w / w.mean()) for s in range(SEEDS)])
        self.clf, self.clf2 = clf
        return self

    def score5(self, ps, n=LIMIT):
        ps = [p | {"F": p["F"][:n], "tc": p["tc"][:n], "mv": p["mv"][:n]} for p in ps]
        X, _ = self.design(ps, None, 0)
        return np.array([np.mean([c.predict_proba(X)[:, 1] for c in q], axis=0) for q in (self.clf, self.clf2)]).T

    def export5(self, mp, **info):
        d = self.export(mp, **info)
        trees = []
        num = lambda a, k: [float("%.*g" % (k, v)) for v in a]
        for it in self.net._predictors:
            for k, p in enumerate(it):
                n = p.nodes
                leaf = n["is_leaf"].astype(bool)
                trees.append([k, [n["feature_idx"].tolist(), num(np.where(leaf, 0, n["num_threshold"]), 17), np.where(leaf, 0, n["left"]).tolist(),
                                  np.where(leaf, 0, n["right"]).tolist(), num(np.where(leaf, n["value"], 0), 6)]])
        d.update(version=5, norm={"base": np.ravel(self.net._baseline_prediction).tolist(), "trees": trees, "engine": self.engine.tolist()})
        return d


def lines(d, parts, honest, marked=10 ** 9):
    """Строки новых игроков из нужных частей."""
    n, out = [0, 0], []
    for line in open(os.path.join(d, "big", "moves.jsonl"), encoding="utf-8"):
        lab = int('"label":1' in line[:60])
        if part(line[7:23]) in parts and n[lab] < (marked if lab else honest):
            n[lab] += 1
            out.append(line)
    return out


def read(pool, L, kinds):
    return [p for ps in pool.map(load_one, [(x, kinds) for x in L], chunksize=20) for p in ps]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dir")
    ap.add_argument("--out")
    ap.add_argument("--honest", type=int, default=8000)
    ap.add_argument("--tune", type=int, default=12000)
    ap.add_argument("--moves", type=int, default=3000000)
    ap.add_argument("--iters", type=int, default=60)
    ap.add_argument("--per1000", type=float, nargs=2, default=(1.0, .25), help="ложных на 1000 честных: проверка, высокий (на набор деревьев)")
    a = ap.parse_args()
    t0 = time.time()
    with ProcessPoolExecutor(6, initializer=init, initargs=(a.dir,)) as pool:
        init(a.dir)
        P = read(pool, open(os.path.join(a.dir, "moves.jsonl")).readlines() + lines(a.dir, TRAIN, a.honest), 2)
        H, M, S = ([p for p in P if f(p)] for f in (lambda p: not p["label"] and not p["kind"], lambda p: p["label"], lambda p: p["kind"]))
        print(f"обучение: честных {len(H)}, помеченных {len(M)}, подставленных {len(S)}; {time.time() - t0:.0f} с", flush=True)
        mod = Model5().fit5(H, M, S, random.Random(1), a.moves, a.iters)
        del P, S, M
        print(f"обучена, {time.time() - t0:.0f} с", flush=True)
        L, res = lines(a.dir, TUNE, a.tune), {}
        for i in range(0, len(L), 1500):
            ps = read(pool, L[i:i + 1500], 1)
            for n in (LIMIT, MIN_G):
                for p, v in zip(ps, mod.score5(ps, n)):
                    res.setdefault((p["kind"] or ("помеченные" if p["label"] else "честные"), n), []).append(v)
    res = {k: np.array(v) for k, v in res.items()}
    h = res["честные", LIMIT]
    cuts = [[tc.cut(h[:, j], max(1, round(q * len(h) / 1000))) for j in (0, 1)] for q in a.per1000]
    (r1, r2), (s1, s2) = cuts
    mp = [[0.0, 0.0], [r2, r1], [s2, s1], [1.0, 1.0]]
    for nm, c in (("проверка", r1), ("высокий", s1)):
        for n in (LIMIT, MIN_G):
            print(f"{nm}, до {n} партий: честные {(tc.join(res['честные', n], mp) >= c).sum()}/{len(h)}; " + ", ".join(
                f"{k} {100 * (tc.join(res[k, n], mp) >= c).mean():.0f}%" for k in ("помеченные",) + syn.KINDS), flush=True)
    if a.out:
        d = mod.export5(mp, thresholds={"review": r1, "strong": s1}, rating="не используется", source="Lichess, CC0")
        with gzip.open(a.out, "wt", encoding="utf-8") as f:
            json.dump(d, f, separators=(",", ":"))
        py, ps = StyleModel.load(a.out), [p for x in L[:60] for p in load_one((x, 1))]
        t1 = time.time()
        q = [py.predict(games(p)) for p in ps]
        t1 = (time.time() - t1) / len(ps)
        print(f"сверка чистого Python: наибольшее расхождение {np.abs(np.array(q) - tc.join(mod.score5(ps), mp)).max():.2g}, {1000 * t1:.0f} мс на игрока, "
              f"файл {os.path.getsize(a.out) // 1024} КБ; всего {time.time() - t0:.0f} с")


def games(p):
    """Обратно в вид, который получает сервер."""
    out = []
    for f, t, m in zip(p["F"], p["tc"], p["mv"]):
        inc = t[1] * 10
        out.append({"f": {k: None if np.isnan(v) else float(v) for k, v in zip(tc.ALL, f)}, "base": float(np.exp(t[0]) - 40 * inc), "inc": inc,
                    "mv": [[float(v) for v in r[:-1]] + [int(r[-1])] for r in m]})
    return out


if __name__ == "__main__":
    main()
