"""
Оценка одной партии игрока на предмет помощи движка. Чистые функции без базы — их легко проверять.

Почему правила устроены так (в старой версии честных игроков банило):
• Очки начисляются за партию, а не за каждый точный ход. Одна отличная партия — это ещё не чит.
• Не учитываются дебют (первые OPENING_SKIP ходов — их играют по памяти), позиции, где всё уже решено
  (|оценка| > DECIDED_CP), и вынужденные ходы (≤ FORCED_LEGAL легальных ходов).
• Точность сравнивается с ожидаемой для рейтинга и контроля времени: сильный игрок играет точнее — это норма.
• Время хода, уход со вкладки и мышь — только усилители, когда точность уже подозрительна.
  Отсутствие ухода со вкладки — обычное поведение честного игрока и очков не даёт.
• Чистая партия уменьшает счётчик подозрений (очки не копятся годами).
• Автобан — только когда подозрительных партий несколько (см. should_autoban), а не по сумме очков.
• «Точечный» чит: средняя точность нормальная, но в ключевых моментах — там, где спасает только один
  непростой ход (analysis.hard_only_move) — игрок находит его почти всегда, и часто быстрее, чем думает
  над обычными ходами. Человек в таких позициях ошибается чаще и думает дольше.
"""
import math
from statistics import fmean, pstdev
from typing import Dict, List, Optional

OPENING_SKIP = 8          # ходов каждой стороны без оценки
DECIDED_CP = 300          # позиция решена — точность не важна
FORCED_LEGAL = 3          # вынужденный ход
CPL_CAP = 300             # одна грубая ошибка не должна «перевешивать» всю партию
MIN_CRITICAL = 12         # меньше — партию не оцениваем
CONFIDENT_CRITICAL = 20   # меньше — уровень подозрения снижается на 1

# Пороги уровней: (средний CPL / ожидаемый, доля первой линии движка)
L3_ACPL, L3_MATCH = 12, 0.80
L2_RATIO, L2_MATCH = 0.30, 0.70
L1_RATIO, L1_MATCH = 0.45, 0.60

LEVEL_POINTS = {0: 0, 1: 4, 2: 8, 3: 14}
BOOST_POINTS = 2          # за каждый усилитель
MAX_BOOSTS = 3
CLEAN_DECAY = 3           # чистая партия уменьшает счётчик
HUMAN_DECAY = 5           # партия с грубыми ошибками уменьшает сильнее

REVIEW_SCORE = 25         # от этого счёта админ получает «на проверку»
BAN_SCORE = 45
BAN_MIN_GAMES = 5         # партий всего
BAN_MIN_FLAGGED = 3       # партий с уровнем ≥ 2 среди последних BAN_WINDOW оценок
BAN_WINDOW = 10

# Ожидаемый средний CPL (по Stockfish ~1–2 с на позицию) для рейтинга в классике.
_EXPECTED = [(800, 110), (1000, 95), (1200, 80), (1400, 66), (1600, 54), (1800, 44),
             (2000, 35), (2200, 28), (2400, 22), (2600, 17), (2800, 14)]

# «Единственные ходы»: как часто человек находит непростой единственный ход (примерно, по рейтингу)
_ONLY_NORM = [(800, 0.30), (1200, 0.42), (1600, 0.55), (2000, 0.68), (2400, 0.80), (2800, 0.88)]
SPOT_MIN_ONLY = 6         # меньше таких позиций в партии — признак не считаем
SPOT_OVER_NORM = 0.35     # находит на столько чаще нормы — подозрительно
SPOT_STRONG_RATE = 0.9    # и почти всегда (и быстро) — сильный признак
FAST_SHARE = 0.5          # доля найденных единственных ходов, сделанных быстрее обычного
TOP3_RATE = 0.97          # почти все ходы — из трёх лучших у движка (маскировка вторым-третьим ходом)
STREAK = 12               # столько лучших ходов подряд в непростых позициях
# Потеря шансов на победу (как «точность» на Lichess): работает и в выигранных позициях, где CPL не считаем.
# Замер на 1317 партиях Lichess (669 игроков, tools/fp_bench.py): по серии из 3+ партий честные игроки
# теряют не меньше 1,4% шансов за ход, полный читер — 0,25–0,35%. В одной партии честный тоже бывает
# почти безупречен (соперник быстро зевнул), поэтому одна партия — только слабая отметка.
WL_GAME_MOVES = 15        # ходов после дебюта, чтобы судить об одной партии
WL_GAME_MAX = 0.2         # средняя потеря шансов за ход (%) — «почти без потерь»
WL_GAME_BIG = 5.0         # и ни одного хода, теряющего столько шансов
WL_SERIES_GAMES = 3
WL_SERIES_MOVES = 50
WL_SERIES_STRONG = 0.6    # по серии партий — так честные не играют
WL_SERIES_WEAK = 0.9
# «Ушёл из игры — вернулся — сразу сходил» (app/core/fairplay_live.py): ход движка после переключения
SWITCH_AWAY_MS = 3000
SWITCH_BACK_MS = 3000
SWITCH_MIN = 3            # меньше таких ходов — признак не считаем
SWITCH_BEST = 0.8         # доля лучших ходов движка среди них
SWITCH_STRONG = 5         # столько и больше — сильный признак

LEVEL_TEXT = {0: "чисто", 1: "немного точнее обычного", 2: "подозрительно точно", 3: "точность уровня движка"}


def expected_acpl(rating: int, base_sec: int) -> float:
    r = max(_EXPECTED[0][0], min(_EXPECTED[-1][0], int(rating or 1200)))
    for (r1, c1), (r2, c2) in zip(_EXPECTED, _EXPECTED[1:]):
        if r1 <= r <= r2:
            base = c1 + (c2 - c1) * (r - r1) / (r2 - r1)
            break
    tc = 1.6 if base_sec <= 60 else 1.3 if base_sec <= 300 else 1.1 if base_sec <= 900 else 1.0
    return base * tc


def only_norm(rating: int) -> float:
    r = max(_ONLY_NORM[0][0], min(_ONLY_NORM[-1][0], int(rating or 1200)))
    for (r1, v1), (r2, v2) in zip(_ONLY_NORM, _ONLY_NORM[1:]):
        if r1 <= r <= r2:
            return v1 + (v2 - v1) * (r - r1) / (r2 - r1)
    return _ONLY_NORM[-1][1]


def spot_metrics(critical: List[Dict], rating: int) -> Dict:
    """Признаки «точечного» чита по значимым ходам одной партии."""
    only = [m for m in critical if m.get("only_move")]
    found = [m for m in only if m.get("best_match")]
    out = {"only_n": len(only), "only_found": len(found), "only_norm": round(only_norm(rating), 2)}
    times = sorted(float(m["duration_ms"]) for m in critical if m.get("duration_ms"))
    if len(times) >= MIN_CRITICAL and found:
        med = times[len(times) // 2]
        ft = [float(m["duration_ms"]) for m in found if m.get("duration_ms")]
        if ft:
            out["fast_only"] = round(sum(1 for t in ft if t < 0.6 * med) / len(ft), 2)
    t3 = [m["top3"] for m in critical if m.get("top3") is not None]
    if len(t3) >= len(critical) // 2 and t3:
        out["top3"] = round(sum(1 for x in t3 if x) / len(t3), 2)
    run = best = 0
    for m in critical:
        run = run + 1 if m.get("best_match") else 0
        best = max(best, run)
    out["streak"] = best
    return out


def win_chance(cp: float) -> float:
    """Шансы на победу (%) по оценке в сантипешках — формула Lichess."""
    cp = max(-1000.0, min(1000.0, float(cp)))
    return 50 + 50 * (2 / (1 + math.exp(-0.00368208 * cp)) - 1)


def wl_metrics(moves: List[Dict]) -> Dict:
    """Средняя потеря шансов на победу за ход после дебюта (вынужденные ходы не считаем)."""
    xs = []
    for m in moves:
        if int(m.get("move_number") or 0) <= OPENING_SKIP or m.get("cpl") is None or m.get("eval_before") is None:
            continue
        if m.get("legal") is not None and m["legal"] <= FORCED_LEGAL:
            continue
        e = float(m["eval_before"])
        xs.append(max(0.0, win_chance(e) - win_chance(e - min(float(m["cpl"]), 2000.0))))
    if not xs:
        return {"wl": None, "wl_n": 0, "wl_max": None}
    return {"wl": round(fmean(xs), 3), "wl_n": len(xs), "wl_max": round(max(xs), 1)}


def series_wl(metrics: List[Dict]):
    """Средняя потеря шансов за ход по нескольким партиям: (значение, партий, ходов)."""
    ms = [m for m in metrics if m and m.get("wl") is not None and (m.get("wl_n") or 0) >= 10]
    n = sum(int(m["wl_n"]) for m in ms)
    if not n:
        return None, 0, 0
    return sum(float(m["wl"]) * int(m["wl_n"]) for m in ms) / n, len(ms), n


def apply_series(res: Dict, previous: List[Dict]) -> Dict:
    """Серия партий почти без потерь шансов — уровень 2 (выплата на проверку, очки к автобану).
    previous — metrics прошлых партий игрока, от новых к старым."""
    cur = res.get("metrics") or {}
    pooled, games, moves = series_wl([cur] + list(previous[:9]))
    res["metrics"].update(wl_series=round(pooled, 3) if pooled is not None else None, wl_series_games=games)
    if (pooled is None or games < WL_SERIES_GAMES or moves < WL_SERIES_MOVES or pooled > WL_SERIES_STRONG
            or cur.get("wl") is None or (cur.get("wl_n") or 0) < 10 or cur["wl"] > WL_SERIES_STRONG * 1.5):
        return res
    old = res["level"] if res.get("assessed") else 0
    text = (f"{games} партий подряд почти без потерь: теряет {pooled:.2f}% шансов на победу за ход, "
            f"а честные игроки по серии партий — не меньше 1,4%")
    if old >= 2:
        if len(res["reasons"]) < 1 + MAX_BOOSTS:
            res["reasons"].append(text)
            res["points"] += BOOST_POINTS
        return res
    res.update(assessed=True, level=2, decay=0, points=res.get("points", 0) - LEVEL_POINTS[old] + LEVEL_POINTS[2])
    res["reasons"] = [text] + [r for r in res["reasons"] if not r.startswith(("точность в норме", "мало значимых"))]
    return res


def switch_metrics(moves: List[Dict]) -> Dict:
    """Ходы, сделанные сразу после возвращения в игру, и сколько из них — лучший ход движка.
    Дебют, вынужденные ходы и уже решённые позиции не считаем: там лучший ход очевиден и честному игроку."""
    sw = [m for m in moves
          if (m.get("away_ms") or 0) >= SWITCH_AWAY_MS and m.get("back_ms") is not None and m["back_ms"] <= SWITCH_BACK_MS
          and m.get("cpl") is not None
          and int(m.get("move_number") or 0) > OPENING_SKIP
          and (m.get("legal") is None or m["legal"] > FORCED_LEGAL)
          and (m.get("eval_before") is None or abs(m["eval_before"]) <= DECIDED_CP)]
    best = sum(1 for m in sw if m.get("best_match") or (m.get("best_match") is None and float(m["cpl"]) <= 5))
    return {"switch_n": len(sw), "switch_best": best}


def assess_game(moves: List[Dict], *, rating: int, base_sec: int, blur_sec: float = 0.0,
                mouse: Optional[Dict] = None) -> Dict:
    """moves: [{move_number, cpl, duration_ms, legal, eval_before, best_match}] — ходы одного игрока.
    eval_before — оценка позиции до хода с его стороны (сантипешки), legal — число легальных ходов,
    best_match — сыграл ли он первый ход движка (None, если неизвестно).

    Возвращает {"assessed", "level", "points", "decay", "metrics", "reasons"}."""
    critical = [m for m in moves
                if m.get("cpl") is not None
                and int(m.get("move_number") or 0) > OPENING_SKIP
                and (m.get("legal") is None or m["legal"] > FORCED_LEGAL)
                and (m.get("eval_before") is None or abs(m["eval_before"]) <= DECIDED_CP)]
    out = {"assessed": False, "level": 0, "points": 0, "decay": 0, "metrics": {"critical": len(critical)}, "reasons": []}
    sw = switch_metrics(moves)
    out["metrics"].update(sw)
    wl = wl_metrics(moves)
    out["metrics"].update(wl)
    wl_text = None
    if (wl["wl_n"] >= WL_GAME_MOVES and wl["wl"] <= WL_GAME_MAX and wl["wl_max"] < WL_GAME_BIG):
        wl_text = (f"почти без потерь: {wl['wl_n']} ходов после дебюта, теряет {wl['wl']:.2f}% шансов на победу за ход "
                   f"(у людей обычно 3–5%)")
    switch_text = None
    if sw["switch_n"] >= SWITCH_MIN and sw["switch_best"] / sw["switch_n"] >= SWITCH_BEST:
        switch_text = (f"выходил из игры во время своего хода и сразу после возвращения делал лучший ход движка — "
                       f"{sw['switch_best']} из {sw['switch_n']} таких ходов")
    if len(critical) < MIN_CRITICAL:
        if not switch_text and wl_text:
            # позиция быстро стала выигранной — CPL не судит, но потеря шансов видна
            out.update(assessed=True, level=1, points=LEVEL_POINTS[1], reasons=[wl_text])
            return out
        if not switch_text:
            out["reasons"].append(f"мало значимых ходов ({len(critical)})")
            return out
        # короткая партия, но подсказки после переключения видны и без общей точности
        level = 2 if sw["switch_n"] >= SWITCH_STRONG else 1
        out.update(assessed=True, level=level, points=LEVEL_POINTS[level],
                   reasons=[f"подсказки с того же телефона: {switch_text}"])
        return out

    cpls = [min(float(m["cpl"]), CPL_CAP) for m in critical]
    acpl = fmean(cpls)
    known = [m["best_match"] for m in critical if m.get("best_match") is not None]
    match = (sum(1 for x in known if x) / len(known)) if len(known) >= len(critical) // 2 else \
        sum(1 for c in cpls if c <= 5) / len(cpls)
    blunders = sum(1 for c in cpls if c >= 150)
    exp = expected_acpl(rating, base_sec)
    ratio = acpl / exp
    out["assessed"] = True
    out["metrics"].update(acpl=round(acpl, 1), expected=round(exp, 1), ratio=round(ratio, 2),
                          match=round(match, 2), blunders=blunders)

    level = 0
    if acpl <= L3_ACPL and match >= L3_MATCH and blunders == 0:
        level = 3
    elif ratio < L2_RATIO and match >= L2_MATCH and blunders == 0:
        level = 2
    elif ratio < L1_RATIO and match >= L1_MATCH:
        level = 1
    if level and len(critical) < CONFIDENT_CRITICAL:
        level -= 1
        out["reasons"].append("короткая партия — уровень снижен")

    # «Точечный» чит: единственные ходы в ключевых моментах
    sp = spot_metrics(critical, rating)
    out["metrics"].update(sp)
    spot_text, spot_strong = None, False
    if sp["only_n"] >= SPOT_MIN_ONLY:
        rate = sp["only_found"] / sp["only_n"]
        if rate >= min(0.95, sp["only_norm"] + SPOT_OVER_NORM):
            fast = sp.get("fast_only")
            spot_strong = rate >= SPOT_STRONG_RATE and fast is not None and fast >= FAST_SHARE
            spot_text = (f"в ключевых моментах находит единственный ход в {sp['only_found']} из {sp['only_n']} "
                         f"(у людей его уровня около {sp['only_norm']:.0%})"
                         + (f", причём быстрее, чем думает над обычными ходами" if fast is not None and fast >= FAST_SHARE else ""))
    spot_main = False
    if level == 0 and spot_text:
        level, spot_main = (2 if spot_strong else 1), True
    switch_main = False
    if level == 0 and switch_text:
        level, switch_main = (2 if sw["switch_n"] >= SWITCH_STRONG else 1), True
    wl_main = False
    if level == 0 and wl_text:
        level, wl_main = 1, True

    if level == 0:
        out["decay"] = HUMAN_DECAY if blunders >= 2 else CLEAN_DECAY
        out["reasons"].insert(0, f"точность в норме: CPL {acpl:.0f} при ожидаемом {exp:.0f}")
        return out

    if wl_main:
        out["reasons"].insert(0, f"{wl_text}; CPL {acpl:.0f} при ожидаемом {exp:.0f}")
    elif switch_main:
        out["reasons"].insert(0, f"подсказки с того же телефона: {switch_text}; в остальном CPL {acpl:.0f} при ожидаемом {exp:.0f}")
    elif spot_main:
        out["reasons"].insert(0, f"точечная помощь движка: {spot_text}; в остальном CPL {acpl:.0f} при ожидаемом {exp:.0f}")
    else:
        out["reasons"].insert(0, f"{LEVEL_TEXT[level]}: CPL {acpl:.0f} при ожидаемом {exp:.0f}, "
                                 f"первая линия движка {match:.0%}")
    boosts = []
    if switch_text and not switch_main:
        boosts.append(switch_text)
    if spot_text and not spot_main:
        boosts.append(spot_text)
    if sp.get("top3") is not None and sp["top3"] >= TOP3_RATE and len(critical) >= CONFIDENT_CRITICAL:
        boosts.append(f"почти все ходы — из трёх лучших у движка ({sp['top3']:.0%})")
    if sp["streak"] >= STREAK:
        boosts.append(f"{sp['streak']} лучших ходов движка подряд в непростых позициях")
    times = [float(m["duration_ms"]) for m in critical if m.get("duration_ms")]
    if len(times) >= MIN_CRITICAL:
        mean_t = fmean(times)
        cv = pstdev(times) / mean_t if mean_t else 1.0
        out["metrics"].update(time_mean_ms=round(mean_t), time_cv=round(cv, 2))
        if mean_t >= 1500 and cv < 0.25:
            boosts.append(f"очень ровное время ходов ({mean_t / 1000:.1f} с ± {cv:.0%})")
    blur_per_move = (blur_sec or 0.0) / len(critical)
    out["metrics"]["blur_per_move"] = round(blur_per_move, 2)
    if blur_per_move >= 2.5:
        boosts.append(f"часто уходит со вкладки ({blur_per_move:.1f} с на ход)")
    if mouse and (mouse.get("total_movements") or 0) >= 100:
        if (mouse.get("linearity_score") or 0) > 0.9 and (mouse.get("micro_jitter_score") or 1) < 0.03:
            boosts.append("мышь движется как программа (прямо и без дрожания)")
    if wl_text and not wl_main:          # последним: не вытесняет более конкретные признаки
        boosts.append(wl_text)
    boosts = boosts[:MAX_BOOSTS]
    out["reasons"] += boosts
    out["level"] = level
    out["points"] = LEVEL_POINTS[level] + BOOST_POINTS * len(boosts)
    return out


def next_score(current: int, result: Dict, *, new_player: bool) -> int:
    """Новый счётчик подозрений после партии. Новичкам (мало партий) — не выше 15."""
    score = max(0, int(current or 0) + result["points"] - result["decay"])
    return min(score, 15) if new_player else score


def should_autoban(score: int, total_games: int, recent_levels: List[int]) -> bool:
    """Автобан только при устойчивой картине: высокий счёт, достаточно партий и несколько
    подозрительных партий подряд по времени (уровень ≥ 2), из них хотя бы одна — уровня движка,
    либо четыре подозрительных."""
    window = recent_levels[:BAN_WINDOW]
    flagged = sum(1 for lv in window if lv >= 2)
    strong = sum(1 for lv in window if lv >= 3)
    return (score >= BAN_SCORE and total_games >= BAN_MIN_GAMES and flagged >= BAN_MIN_FLAGGED
            and (strong >= 1 or flagged >= 4))
