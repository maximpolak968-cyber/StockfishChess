"""Экзамен на отложенных игроках (хэш % 5 == 4): их не было ни в обучении, ни в выборе порогов.
Подбирать по нему ничего нельзя.

python tools/exam_cheat.py ПАПКА [--models v3.json.gz v4.json.gz]
"""
import argparse
import json
import math
import os
from concurrent.futures import ProcessPoolExecutor
from statistics import median

import train_cheat as tc
from app.core.cheat_features import StyleModel

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "models")
NOTICE_ROW = 5         # как в app/core/ml_anticheat.py


def upper(k, n):
    """Верхняя граница доли (95%, односторонняя, Клоппер — Пирсон)."""
    lo, hi = k / n, 1.0
    for _ in range(50):
        p = (lo + hi) / 2
        c = sum(math.comb(n, i) * p ** i * (1 - p) ** (n - i) for i in range(k + 1))
        lo, hi = (p, hi) if c > .05 else (lo, p)
    return hi


def one(job):
    """(вид, рейтинг, оценка по 15 партиям, написал бы бот админу по ходу партий)."""
    path, line = job
    global M
    if globals().get("PATH") != path:
        globals()["PATH"], M = path, StyleModel.load(path)
    r = json.loads(line)
    g, t = r["games"], M.d["thresholds"]
    ps, row, note = [], 0, False
    for n in range(5, len(g) + 1):
        ps.append(M.predict(g[max(0, n - 15):n]))
        row = row + 1 if ps[-1] >= t["review"] else 0
        note = note or ps[-1] >= t["strong"] or row >= NOTICE_ROW
    kind = r.get("kind") or ("помеченные" if r["label"] else "честные")
    return kind, median(x["elo"] for x in g), M.predict(g[:15]), note, len(g)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dir")
    ap.add_argument("--models", nargs="+", default=[os.path.join(ROOT, f"cheat_model_{v}.json.gz") for v in ("v3", "v4")])
    a = ap.parse_args()
    L = [x for f in ("features.jsonl", "synth.jsonl") for x in open(os.path.join(a.dir, f))
         if int(x[7:23], 16) % 5 == 4 and len(json.loads(x)["games"]) >= 5]
    for path in a.models:
        with ProcessPoolExecutor(8) as pool:
            R = list(pool.map(one, [(path, x) for x in L], chunksize=40))
        t = StyleModel.load(path).d["thresholds"]
        print(f"\n{os.path.basename(path)}")
        for nm, hit in (("проверка", lambda r: r[2] >= t["review"]), ("высокий", lambda r: r[2] >= t["strong"]), ("письмо админу за все партии", lambda r: r[3])):
            H = [r for r in R if r[0] == "честные"]
            k, strong = sum(map(hit, H)), [r for r in H if r[1] >= 2300]
            print(f"  {nm}: честные {k}/{len(H)} (95%: не больше {100 * upper(k, len(H)):.1f}%), 2300+ {sum(map(hit, strong))}/{len(strong)}; " + ", ".join(
                f"{q} {100 * sum(map(hit, v)) / len(v):.0f}%" for q in ("помеченные",) + tc.KINDS if (v := [r for r in R if r[0] == q])))
            if nm == "проверка":
                print("     по уровням: " + ", ".join(f"{lo}+ {sum(map(hit, v))}/{len(v)}" for lo, hi in tc.BANDS if (v := [r for r in H if lo <= r[1] < hi])))


if __name__ == "__main__":
    main()
