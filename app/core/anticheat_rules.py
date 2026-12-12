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
"""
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

LEVEL_TEXT = {0: "чисто", 1: "немного точнее обычного", 2: "подозрительно точно", 3: "точность уровня движка"}


def expected_acpl(rating: int, base_sec: int) -> float:
    r = max(_EXPECTED[0][0], min(_EXPECTED[-1][0], int(rating or 1200)))
    for (r1, c1), (r2, c2) in zip(_EXPECTED, _EXPECTED[1:]):
        if r1 <= r <= r2:
            base = c1 + (c2 - c1) * (r - r1) / (r2 - r1)
            break
    tc = 1.6 if base_sec <= 60 else 1.3 if base_sec <= 300 else 1.1 if base_sec <= 900 else 1.0
    return base * tc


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
    if len(critical) < MIN_CRITICAL:
        out["reasons"].append(f"мало значимых ходов ({len(critical)})")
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

    if level == 0:
        out["decay"] = HUMAN_DECAY if blunders >= 2 else CLEAN_DECAY
        out["reasons"].insert(0, f"точность в норме: CPL {acpl:.0f} при ожидаемом {exp:.0f}")
        return out

    out["reasons"].insert(0, f"{LEVEL_TEXT[level]}: CPL {acpl:.0f} при ожидаемом {exp:.0f}, "
                             f"первая линия движка {match:.0%}")
    boosts = []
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
