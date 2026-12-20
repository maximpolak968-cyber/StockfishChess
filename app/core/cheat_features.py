"""Признаки партии для новой модели античита (этап 4). Чистый Python: одинаково считает при обучении и на сервере.

Ход: {n — номер, cpl, ev — оценка до хода с его стороны, legal, ms, rec — забрал в ответ, cap — взятие, pieces}.
Рейтинг игрока сюда не входит намеренно: гроссмейстер с рейтингом новичка не должен выглядеть хуже.
"""
import gzip
import json
import math
from statistics import fmean, median, pstdev
from typing import Dict, List, Optional

from app.core.anticheat_rules import CPL_CAP, DECIDED_CP, FORCED_LEGAL, OPENING_SKIP

MIN_MOVES = 8          # значимых ходов в партии
MIN_GAMES = 5          # партий на игрока, меньше — не оцениваем
FLOOR = 1.5            # секунд: на Lichess есть предходы, у нас нет — всё быстрее считаем одинаково быстрым

STYLE = ["op_loss", "op_t", "cvf", "medt", "quick", "top", "rec", "think"]
ACCURACY = ["acpl", "match", "near", "err50", "err150", "wl", "streak", "quiet", "fast_loss", "slow_loss", "behind", "ahead",
            "late", "low_time", "halves", "err_time", "time_loss", "calm_time", "after_err"]


NORM_EV = 600          # в норме ходов: дальше позиция решена
NORM_FEATURES = 11


def move_rows(ms: List[Dict], base: int, inc: int) -> List[List[float]]:
    """Ходы для «нормы позиции»: описание позиции и времени (11 чисел) + класс ошибки: 0 — точно, 1 — до 50, 2 — до 150, 3 — больше."""
    budget = base / 40 + inc
    out, left, prev = [], float(base), None
    for m in ms:
        sec, ev, cpl = max(FLOOR, m["ms"] / 1000), m["ev"], m["cpl"]
        if m["n"] > OPENING_SKIP and m["legal"] > FORCED_LEGAL and abs(ev) <= NORM_EV:
            out.append([math.log(budget), m["n"], ev, abs(ev), m["legal"], float(m["rec"]), float(m["cap"]), m["pieces"], float(m.get("check") or 0),
                        math.log(sec / budget), left / max(base, 60), 0.0 if prev is None else max(-300.0, min(300.0, ev - prev)),
                        0 if cpl <= 5 else 1 if cpl < 50 else 2 if cpl < 150 else 3])
        prev = ev - cpl
        left += inc - m["ms"] / 1000
    return out


def _mean3(xs) -> Optional[float]:
    return fmean(xs) if len(xs) >= 3 else None


def _win(cp: float) -> float:
    return 100 / (1 + math.exp(-0.00368208 * max(-1000, min(1000, cp))))


def _loss(ms) -> Optional[float]:
    """Средняя потеря (логарифм), None — если ходов мало."""
    return math.log(fmean(min(m["cpl"], CPL_CAP) for m in ms) + 5) if len(ms) >= 4 else None


def _corr(a, b) -> Optional[float]:
    sa, sb = pstdev(a), pstdev(b)
    if not sa or not sb:
        return None
    ma, mb = fmean(a), fmean(b)
    return fmean((x - ma) * (y - mb) for x, y in zip(a, b)) / (sa * sb)


def game_features(ms: List[Dict], base: int, inc: int) -> Optional[Dict[str, Optional[float]]]:
    op = [m for m in ms if m["n"] <= OPENING_SKIP]
    mid = [m for m in ms if m["n"] > OPENING_SKIP]
    crit = [m for m in mid if m["legal"] > FORCED_LEGAL and abs(m["ev"]) <= DECIDED_CP]
    if len(crit) < MIN_MOVES or not op:
        return None
    sec = lambda m: max(FLOOR, m["ms"] / 1000)
    budget = base / 40 + inc
    t = [sec(m) for m in crit]
    mt, md = fmean(t), median(t)
    cpl = [min(m["cpl"], CPL_CAP) for m in crit]
    ll = [math.log(c + 5) for c in cpl]
    run = best = 0
    for c in cpl:
        run = run + 1 if c <= 25 else 0
        best = max(best, run)
    left, low = float(base), []
    for m in ms:
        if left < base * 0.15 and m in crit:
            low.append(m)
        left += inc - m["ms"] / 1000
    h = len(crit) // 2
    rec, oth = [sec(m) for m in mid if m["rec"]], [sec(m) for m in crit if not m["rec"]]
    bad = [sec(m) for m, c in zip(crit, cpl) if c >= 50]
    calm = [sec(m) for m in crit if m["cap"] or m["legal"] <= 10]
    free = [sec(m) for m in crit if not m["cap"] and m["legal"] > 25]
    after = [crit[i + 1] for i in range(len(crit) - 1) if cpl[i] >= 80]
    a, b = _loss(crit[:h]), _loss(crit[h:])
    return {
        "op_loss": math.log(fmean(min(m["cpl"], CPL_CAP) for m in op) + 3), "op_t": math.log(fmean(sec(m) for m in op) / budget),
        "cvf": pstdev(t) / mt, "medt": md / mt, "quick": sum(x <= budget / 4 for x in t) / len(t), "top": math.log(max(t) / mt),
        "rec": fmean(rec) / fmean(oth) if len(rec) >= 2 and oth else None, "think": math.log(mt / budget),
        "acpl": math.log(fmean(cpl) + 5), "match": sum(c <= 5 for c in cpl) / len(cpl), "near": sum(c <= 20 for c in cpl) / len(cpl),
        "err50": math.sqrt(sum(c >= 50 for c in cpl) / len(cpl)), "err150": math.sqrt(sum(c >= 150 for c in cpl) / len(cpl)),
        "wl": math.log(fmean(max(0.0, _win(m["ev"]) - _win(m["ev"] - m["cpl"])) for m in mid) + .5), "streak": best / len(cpl),
        "quiet": _loss([m for m in crit if not m["cap"] and m["legal"] > 25]),
        "fast_loss": _loss([m for m, x in zip(crit, t) if x <= md]), "slow_loss": _loss([m for m, x in zip(crit, t) if x > md]),
        "behind": _loss([m for m in crit if m["ev"] <= -80]), "ahead": _loss([m for m in crit if m["ev"] >= 80]),
        "late": _loss([m for m in crit if m["pieces"] <= 14]), "low_time": _loss(low),
        "halves": abs(a - b) if a is not None and b is not None else None,
        "err_time": math.log(fmean(bad) / mt) if len(bad) >= 2 else None, "time_loss": _corr([math.log(x) for x in t], ll),
        "calm_time": math.log(fmean(calm) / fmean(free)) if len(calm) >= 3 and len(free) >= 3 else None, "after_err": _loss(after),
    }


class StyleModel:
    """Модель из JSON: почерк → сила игрока → отличия от честных такой же силы → деревья. Возвращает 0..1.

    Деревьев два набора: первый учился на помеченных Lichess, второй (caught) — на партиях с подставленными ходами
    движка. Тревога — от любого: шкала второго (map) сдвинута так, что пороги у них общие."""

    KEYS = STYLE + ACCURACY
    EXTRA = list(map(KEYS.index, ("acpl", "match", "wl", "cvf")))

    def __init__(self, d: Dict):
        self.d = d

    @classmethod
    def load(cls, path: str) -> "StyleModel":
        with gzip.open(path, "rt", encoding="utf-8") as f:
            return cls(json.load(f))

    def strength(self, rows, tcs) -> float:
        """Сила по почерку в шкале Lichess."""
        d, n = self.d, len(rows)
        s = [fmean(d["med"][j] if r[j] is None else r[j] for r in rows) for j in range(len(STYLE))]
        t, inc = fmean(x[0] for x in tcs), fmean(x[1] for x in tcs)
        x = s + [t, inc, t * t] + [v * t for v in s]
        return sum((v - m) / sd * w for v, m, sd, w in zip(x, *d["ridge"][:3])) + d["ridge"][3]

    @staticmethod
    def _tcs(games):
        return [(math.log(g["base"] + 40 * g["inc"]), min(g["inc"], 10) / 10) for g in games]

    def player_strength(self, games: List[Dict]) -> float:
        return self.strength([[g["f"][k] for k in self.KEYS] for g in games], self._tcs(games))

    def _basis(self, t, tc):
        kn = self.d["knots"]
        c, hats = max(kn[0], min(kn[-1], t)), [0.0] * len(kn)
        for i in range(len(kn) - 1):
            if kn[i] <= c <= kn[i + 1]:
                w = (c - kn[i]) / (kn[i + 1] - kn[i])
                hats[i], hats[i + 1] = 1 - w, w
                break
        a = tc[0] - 6
        return hats + [a, a * a, tc[1], a * (t - 1800) / 400]

    def vector(self, games: List[Dict]) -> List[float]:
        """games: [{f: признаки партии, base, inc}]"""
        rows = [[g["f"][k] for k in self.KEYS] for g in games]
        tcs = self._tcs(games)
        t, C, Z = self.strength(rows, tcs), self.d["coef"], []
        for r, tc in zip(rows, tcs):
            b = self._basis(t, tc)
            Z.append([None if v is None else (v - sum(x * y for x, y in zip(b, C[j]))) / self.d["sd"][j] for j, v in enumerate(r)])
        out = []
        for j in range(len(self.KEYS)):
            xs = [z[j] for z in Z if z[j] is not None]
            out.append(sum(xs) / (len(xs) + 1))
        cols, q = [sorted(z[j] for z in Z) for j in self.EXTRA], max(1, len(Z) // 4)
        return out + [fmean(c[:q]) for c in cols] + [fmean(c[-q:]) for c in cols] + [pstdev(c) for c in cols]

    def predict(self, games: List[Dict]) -> Optional[float]:
        if len(games) < MIN_GAMES:
            return None
        x = self.vector(games)
        if self.d.get("norm"):
            x += self.norm_vector(games)
        p = self._trees(self.d["boosters"], x)
        two = self.d.get("caught")
        if two:
            q, mp = self._trees(two["boosters"], x), two["map"]
            for (a, fa), (b, fb) in zip(mp, mp[1:]):
                if q <= b:
                    return max(p, fa + (fb - fa) * (q - a) / (b - a))
        return p

    def _norm_game(self, t: float, rows: List[List[float]]) -> List[Optional[float]]:
        """Насколько ходы партии точнее, чем ждут от человека силы t в таких же позициях за такое же время."""
        nm, R = self.d["norm"], []
        for r in rows:
            x, raw = [t] + r[:-1], list(nm["base"])
            for k, (f, thr, left, right, val) in nm["trees"]:
                i = 0
                while left[i]:
                    i = left[i] if x[f[i]] <= thr[i] else right[i]
                raw[k] += val[i]
            top = max(raw)
            e = [math.exp(v - top) for v in raw]
            q, c = [v / sum(e) for v in e], r[-1]
            R.append((q[0], (c == 0) - q[0], math.log(.5 * nm["engine"][c] / q[c] + .5), math.log(.2 * nm["engine"][c] / q[c] + .8),
                      (c >= 2) - (q[2] + q[3]), r[9], r[2] <= -80))
        md = median(x[5] for x in R) if R else 0
        pick = lambda j, ok=lambda x: True: _mean3([x[j] for x in R if ok(x)])
        hard, slow, behind = (lambda x: x[0] < .3), (lambda x: x[5] > md), (lambda x: x[6])
        return [pick(1), pick(2), pick(3), pick(4), pick(1, hard), pick(4, slow), pick(1, slow), pick(2, slow), pick(2, behind),
                pick(2, lambda x: not x[6]), pick(4, behind)]

    def norm_vector(self, games: List[Dict]) -> List[float]:
        """games: ещё и mv — строки move_rows."""
        t = float(round(self.player_strength(games)))     # целое: иначе границы деревьев зависят от округления
        Z = [self._norm_game(t, g["mv"]) for g in games]
        out = []
        for j in range(NORM_FEATURES):
            xs = [z[j] for z in Z if z[j] is not None]
            out.append(sum(xs) / (len(xs) + 1))
        cols, q = [sorted(z[j] or 0.0 for z in Z) for j in range(4)], max(1, len(Z) // 4)
        return (out + [fmean(c[:q]) for c in cols] + [fmean(c[-q:]) for c in cols] + [pstdev(c) for c in cols]
                + [fmean(z[1] or 0.0 for z in Z) * math.sqrt(len(Z))])

    @staticmethod
    def _trees(boosters, x) -> float:
        ps = []
        for m in boosters:
            s = m["base"]
            for f, thr, left, right, val in m["trees"]:
                i = 0
                while left[i]:                        # 0 — лист: корень ничьим ребёнком не бывает
                    i = left[i] if x[f[i]] <= thr[i] else right[i]
                s += val[i]
            ps.append(1 / (1 + math.exp(-s)))
        return fmean(ps)
