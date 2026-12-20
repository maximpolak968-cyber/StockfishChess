"""Этап 2, шаг 3: сильный против слабого и «гроссмейстер, начавший с 1200».

python tools/strong_vs_weak.py ПАПКА
"""
import collections
import math
import sys
from statistics import fmean, median

import human_norms as hn

NEW = 1500            # наш новичок 1200 — это около 1500 на Lichess


def main():
    sys.argv = [sys.argv[0], sys.argv[1]]
    import contextlib
    import io
    with contextlib.redirect_stdout(io.StringIO()):
        N, honest, marked = hn.main()
    print("1. Тот же игрок против слабых: отличие от его же партий с равными (±100), медиана по игрокам")
    for lo, hi, name in ((1400, 1800, "любители"), (1800, 2200, "сильные"), (2200, 9999, "мастера+")):
        row = []
        for a, b in ((100, 200), (200, 300), (300, 450), (450, 600), (600, 3000)):
            d, dm, dc = [], [], []
            for p in honest:
                for c in hn.CONTROLS:
                    g = [x for x in p["games"] if x["n"] >= hn.MIN_N and hn.control(x) == c and x["cv"]]
                    eq = [x for x in g if abs(x["elo"] - x["opp"]) <= 100]
                    wk = [x for x in g if a <= x["elo"] - x["opp"] < b]
                    if len(eq) >= 2 and len(wk) >= 2 and lo <= median(x["elo"] for x in g) < hi:
                        m = lambda k, s: fmean(x[k] for x in s)
                        d.append(m("acpl", wk) / m("acpl", eq) - 1), dm.append(m("match", wk) - m("match", eq))
                        dc.append(m("cv", wk) - m("cv", eq))
            if len(d) >= 15:
                row.append(f"+{a}: ошибка {100 * median(d):+.0f}%, точных {100 * median(dm):+.0f}пп, ритм {median(dc):+.2f} ({len(d)})")
        print(" ", name, "\n     " + "\n     ".join(row))

    print(f"\n2. Доля игроков, чья серия 5+ партий — «редкость» для рейтинга {NEW} (он же новичок у нас)")
    for m in ("acpl", "match", "errors", "cv"):
        side = hn.METRICS[m][1]
        n = {c: N[m][c]["серия"] for c in hn.CONTROLS}
        b = collections.defaultdict(list)
        for who, ps in (("честные", honest), ("помеченные", marked)):
            for c in hn.CONTROLS:
                for e, v in hn.points(ps, m, c)["серия"]:
                    key = ("честные %d" % min(2500, max(1200, e // 300 * 300 + (100 if e >= 2500 else 0)))) if who == "честные" else who
                    b[key].append(hn.is_rare(n[c], NEW, v, side))
        print(f"  {m:7}" + "  ".join(f"{k}: {100 * fmean(v):.0f}% ({len(v)})" for k, v in sorted(b.items())))

    print("\n3. Партии против слабых (300+): доля за границей редкого при СВОЁМ рейтинге, по ошибке за ход")
    for c in hn.CONTROLS:
        b = collections.defaultdict(list)
        for p in honest:
            for g in p["games"]:
                if g["n"] >= hn.MIN_N and hn.control(g) == c:
                    k = min(600, max(0, (g["elo"] - g["opp"]) // 150 * 150))
                    b[k].append(hn.is_rare(N["acpl"][c]["партия"], g["elo"], math.log(g["acpl"] + 5), -1))
        print(" ", c, "  ".join(f"+{k}: {100 * fmean(v):.1f}% ({len(v)})" for k, v in sorted(b.items())))

    print(f"\n4. Одинаково точные серии (редкость для {NEW}): мастера 2300+ и помеченные до 2000")
    for base, inc in ((0, 0), (180, 2), (300, 0), (600, 0)):          # 0 — все контроли вместе
        def pick(ps, lo, hi):
            out = []
            for p in ps:
                for c in hn.CONTROLS:
                    g = [x for x in p["games"] if x["n"] >= hn.MIN_N and hn.control(x) == c and x["cv"]
                         and (not base or (x["base"], x["inc"]) == (base, inc))]
                    if len(g) >= hn.SERIES and lo <= median(x["elo"] for x in g) < hi and hn.is_rare(
                            N["acpl"][c]["серия"], NEW, fmean(math.log(x["acpl"] + 5) for x in g), -1):
                        out.append((fmean(x["cv"] for x in g), sum(x["fast"] for x in g) / sum(x["n_times"] for x in g)))
            return out
        h, m = pick(honest, 2300, 9999), pick(marked, 0, 2000)
        auc = lambda i: fmean((a[i] < b[i]) + .5 * (a[i] == b[i]) for a in m for b in h)
        print(f"  {'все' if not base else f'{base}+{inc}'}: мастеров {len(h)}, помеченных {len(m)}; ритм разделяет {auc(0):.2f}, ходы быстрее 1 с {auc(1):.2f}")


if __name__ == "__main__":
    main()
