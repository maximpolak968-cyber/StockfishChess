"""Шаг 3: проверка собранных данных. python tools/lichess_check.py ПАПКА"""
import collections
import json
import os
import sys
from statistics import median


def cp(v):
    if v is None:
        return None
    if isinstance(v, str):
        return 1000 if not v.startswith("m-") else -1000
    return max(-1000, min(1000, v))


def main():
    rows, broken, ids, G = collections.defaultdict(list), 0, set(), collections.Counter()
    dup = both = 0
    for line in open(os.path.join(sys.argv[1], "games.jsonl"), encoding="utf-8"):
        try:
            r = json.loads(line)
        except ValueError:
            broken += 1
            continue
        dup += r["id"] in ids
        ids.add(r["id"])
        rows[r["group"]].append(r)
        both += "name" in r or "user" in r
    print(f"игроков {len(ids)}, повторов {dup}, битых строк {broken}, строк с именами {both}")
    print(f"{'группа':18}{'игроков':>8}{'партий':>8}{'рейтинг':>9}{'потеря/ход':>12}{'сек/ход':>9}{'против слабых 300+':>20}{'плохих партий':>15}")
    for grp in sorted(rows):
        loss, sec, elo, weak, bad, n = [], [], [], 0, 0, 0
        for r in rows[grp]:
            for g in r["games"]:
                n += 1
                k, ev, clk = len(g["moves"].split()), g["ev"], g["clk"]
                if len(ev) < k - 1 or len(clk) < k - 1:
                    bad += 1
                    continue
                elo.append(g["elo"])
                weak += g["elo"] - g["opp"] >= 300
                side = 0 if g["c"] == "w" else 1
                s = 1 if side == 0 else -1
                xs = []
                for i in range(16 + side, min(k, len(ev)), 2):     # после 8-го хода, позиция ещё не решена
                    a, b = cp(ev[i - 1]), cp(ev[i])
                    if a is not None and b is not None and abs(a) <= 300:
                        xs.append(min(300, max(0, (a - b) * s)))
                if len(xs) >= 8:
                    loss.append(sum(xs) / len(xs))
                t = [(clk[i - 2] - clk[i]) / 100 + g["inc"] for i in range(16 + side, min(k, len(clk)), 2)]
                if t:
                    sec.append(sum(t) / len(t))
        m = lambda x: median(x) if x else 0
        print(f"{grp:18}{len(rows[grp]):8}{n:8}{m(elo):9.0f}{m(loss):12.0f}{m(sec):9.1f}{weak:20}{bad:15}")


if __name__ == "__main__":
    main()
