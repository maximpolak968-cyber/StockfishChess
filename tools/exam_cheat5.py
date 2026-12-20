"""Экзамен v5 против v4 на новых игроках архива (хэш // 60 % 10 = 6…9): их не было ни в обучении, ни в выборе порогов.
Считает тот же чистый Python, что и сервер. Подбирать по нему ничего нельзя.

python tools/exam_cheat5.py ПАПКА [--honest 20000] [--notice 4000] [--models v4.json.gz v5.json.gz]
"""
import argparse
import collections
import json
import os
from concurrent.futures import ProcessPoolExecutor

import synth_cheaters as syn
import train_cheat5 as t5
from app.core.cheat_features import StyleModel
from exam_cheat import NOTICE_ROW, ROOT, upper

BANDS = [(0, 1400), (1400, 1800), (1800, 2200), (2200, 2500), (2500, 9999)]
MODELS = []


def init(d, paths):
    t5.init(d)
    MODELS.extend(StyleModel.load(p) for p in paths)


def one(job):
    line, kinds, notice = job
    r, out = json.loads(line), []
    for kind in ("", *kinds) if not r["label"] else ("",):
        p = t5.player(r, kind)
        if not p:
            continue
        gs, res = t5.games(p), []
        for m in MODELS:
            c, s = m.d["thresholds"]["review"], m.d["thresholds"]["strong"]
            v, five, note = m.predict(gs), m.predict(gs[:5]), None
            if notice:                       # как на сервере: после каждой партии, от старых к новым
                row, note, old = 0, False, gs[::-1]
                for n in range(5, len(old) + 1):
                    q = m.predict(old[:n])
                    row = row + 1 if q >= c else 0
                    note = note or q >= s or row >= NOTICE_ROW
            res.append((v >= c, v >= s, five >= c, note))
        out.append((kind or ("помеченные" if r["label"] else "честные"), p["elo"], p["title"], res))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dir")
    ap.add_argument("--honest", type=int, default=20000)
    ap.add_argument("--notice", type=int, default=4000)
    ap.add_argument("--synth", type=int, default=1500, help="честных, из которых сделаны читеры каждым способом")
    ap.add_argument("--models", nargs="+", default=[os.path.join(ROOT, f"cheat_model_{v}.json.gz") for v in ("v4", "v5")])
    a = ap.parse_args()
    jobs, n = [], 0
    for x in t5.lines(a.dir, t5.EXAM, a.honest):
        lab = '"label":1' in x[:60]
        jobs.append((x, (*syn.KINDS, *t5.PLACEBO) if not lab and n < a.synth else (), lab or n < a.notice))
        n += not lab
    R = collections.defaultdict(list)
    with ProcessPoolExecutor(8, initializer=init, initargs=(a.dir, a.models)) as pool:
        for res in pool.map(one, jobs, chunksize=20):
            for k, *v in res:
                R[k].append(v)
    H = R["честные"]
    print(f"экзамен: честных {len(H)}, помеченных {len(R['помеченные'])}, подставленных по {len(R['full'])} каждым способом")
    for i, path in enumerate(a.models):
        print("\n" + os.path.basename(path))
        for j, nm in enumerate(("проверка", "высокий", "проверка по 5 партиям", "письмо админу")):
            row = lambda k: [v[2][i][j] for v in R[k] if v[2][i][j] is not None]
            h = row("честные")
            print(f"  {nm}: честные {sum(h)}/{len(h)} = {1000 * sum(h) / len(h):.2f} на 1000 (95%: не больше {1000 * upper(sum(h), len(h)):.2f}); " + ", ".join(
                f"{k} {100 * sum(v) / len(v):.0f}%" for k in ("помеченные", *syn.KINDS) if (v := row(k))))
            if j < 2:
                t = [q for q in H if q[1]]                # v: [рейтинг, титул, результаты]
                print("     ложных по уровням: " + ", ".join(f"{lo}+ {sum(q[2][i][j] for q in v)}/{len(v)}" for lo, hi in BANDS if (v := [q for q in H if lo <= q[0] < hi]))
                      + f"; титулованные {sum(q[2][i][j] for q in t)}/{len(t)}; без подсказок: "
                      + ", ".join(f"{k} {100 * sum(v) / len(v):.1f}%" for k in t5.PLACEBO if (v := row(k))))


if __name__ == "__main__":
    main()
