"""
Карточка проверки игрока для админа, который сам не разбирается в шахматах.

Берём оценки античита по последним партиям (anticheat_events: точность, совпадение с движком,
ошибки, время ходов, уходы со вкладки) и переводим их в понятные признаки:
«как играет этот игрок» против «как обычно играют люди его уровня» и против его же прошлого.
Итог — балл 0–10 и светофор: 🟢 честный, 🟡 неясно, 🔴 скорее всего читер, ⚪️ мало данных.
Решение остаётся за админом; карточка только подсказывает.
"""
import json
from statistics import fmean
from typing import Dict, List, Optional

from app.core.database import db_connect, db_release

WINDOW = 20          # сколько последних проверенных партий смотрим
MIN_GAMES = 3        # меньше — «мало данных»
STRENGTH_MARGIN = 150  # погрешность оценки силы по почерку
RECENT = 5           # «последние партии» для сравнения с прошлым

# Как часто обычный человек делает первый ход движка в значимых позициях (примерно, по рейтингу).
_MATCH_NORM = [(800, 0.30), (1200, 0.36), (1600, 0.42), (2000, 0.50), (2400, 0.57), (2800, 0.62)]


def match_norm(rating: int) -> float:
    r = max(_MATCH_NORM[0][0], min(_MATCH_NORM[-1][0], int(rating or 1200)))
    for (r1, m1), (r2, m2) in zip(_MATCH_NORM, _MATCH_NORM[1:]):
        if r1 <= r <= r2:
            return m1 + (m2 - m1) * (r - r1) / (r2 - r1)
    return _MATCH_NORM[-1][1]


def _sig(key, title, bad, strength, text, you=None, norm=None, unit=""):
    """bad: True — признак против игрока; strength: 2 сильный, 1 слабый, 0 в норме."""
    return {"key": key, "title": title, "bad": bad, "strength": strength if bad else 0, "text": text,
            "you": you, "norm": norm, "unit": unit}


def _pct(x) -> int:
    return int(round(float(x) * 100))


def _wl_signal(events: List[Dict]):
    """Потеря шансов на победу за ход по последним партиям (считается и там, где точность не оценивали)."""
    from app.core.anticheat_rules import series_wl, WL_SERIES_GAMES, WL_SERIES_MOVES, WL_SERIES_STRONG, WL_SERIES_WEAK
    pooled, games, moves = series_wl([e.get("metrics") or {} for e in events[:10]])
    if pooled is None or games < WL_SERIES_GAMES or moves < WL_SERIES_MOVES:
        return None, 0, games
    pts = 3 if pooled <= WL_SERIES_STRONG else 2 if pooled <= WL_SERIES_WEAK else 1 if pooled <= 1.2 else 0
    if pts:
        txt = (f"Почти не теряет шансов на победу: в среднем {pooled:.2f}% за ход в {games} последних партиях, "
               f"включая уже выигранные позиции. У честных игроков по серии партий — не меньше 1,4% "
               f"(замер на 669 игроках Lichess), обычно 3–5%.")
    else:
        txt = f"Теряет {pooled:.1f}% шансов на победу за ход — как обычные игроки (обычно 3–5%)."
    return _sig("wl", "Почти без потерь", pts > 0, 2 if pts >= 2 else 1, txt,
                round(pooled, 2), 1.4, "% шансов за ход"), pts, games


def build(events: List[Dict], *, rating: int, elo_gain_recent: Optional[int] = None,
          ml: Optional[Dict] = None, reports_confirmed: int = 0, reports_open: int = 0) -> Dict:
    """events — оценки партий от новых к старым: {"level", "metrics": {...}} (как в anticheat_events.details)."""
    assessed = [e for e in events if (e.get("metrics") or {}).get("acpl") is not None][:WINDOW]
    out = {"games": len(assessed), "score": 0, "light": "gray", "title": "Мало данных", "signals": [], "advice": ""}
    wl_sig, wl_pts, wl_games = _wl_signal(events)
    if len(assessed) < MIN_GAMES and wl_pts:
        strong = wl_pts >= 3 and wl_games >= 5
        out.update(games=wl_games, score=wl_pts * 2, signals=[wl_sig], strong=1 if wl_pts >= 2 else 0,
                   light="red" if strong else "yellow",
                   title="Скорее всего читер" if strong else "Неясно — нужно понаблюдать",
                   advice=("Партии быстро становятся выигранными, поэтому обычная проверка точности их пропускает, "
                           "но по потере шансов видно: так безошибочно люди не играют. " +
                           ("Решение по правилам: бан, выигрыши не выплачивать." if strong else
                            "Задержите выигрыш и посмотрите ещё несколько партий.")))
        return out
    if len(assessed) < MIN_GAMES:
        out["advice"] = (f"Проверено партий: {len(assessed)} из {MIN_GAMES} нужных. Если есть выигрыш на проверке — "
                         f"лучше подождать ещё несколько партий без денег.")
        return out

    M = [e["metrics"] for e in assessed]
    sig = []
    score = 0

    # Сильный человек с низким рейтингом: модель риска не видит, а ритм и дебют — как у игрока намного сильнее.
    # Сравниваем его с людьми его настоящей силы, с запасом на погрешность оценки.
    if ml and ml.get("available") and ml.get("verdict") == "обычный" and (ml.get("strength") or 0) - STRENGTH_MARGIN >= rating + 100:
        from app.core.anticheat_rules import expected_acpl
        fair = min(2500, ml["strength"] - STRENGTH_MARGIN)
        k = expected_acpl(fair, 600) / expected_acpl(rating, 600)
        M = [{**m, "expected": m["expected"] * k} if m.get("expected") else m for m in M]
        sig.append(_sig("strong", "Похоже, сильный игрок", False, 0,
                        f"Рейтинг {rating}, но дебют и ритм ходов — как у игрока около {ml['strength']}. Поэтому сравниваем его "
                        f"с людьми уровня {fair}, а не с новичками.", ml["strength"], rating, "ELO"))
        rating = fair

    # Точность и движок оцениваем по последним партиям, если они подозрительнее среднего:
    # иначе читер, начавший недавно, «разбавляется» своими старыми честными партиями
    def _ratio(ms):
        a = fmean(m["acpl"] for m in ms); e = fmean(m.get("expected") or m["acpl"] for m in ms)
        return a, e, (a / e if e else 1.0)
    A = M
    if len(M) > RECENT and _ratio(M[:RECENT])[2] < _ratio(M)[2] * 0.8:
        A = M[:RECENT]
    period = f" (в последних {len(A)} партиях)" if A is not M else ""

    # 1. Ошибки: средняя потеря (CPL) против ожидаемой для его рейтинга
    acpl, exp, ratio = _ratio(A)
    pts = 3 if ratio < 0.35 else 2 if ratio < 0.5 else 1 if ratio < 0.7 else 0
    score += pts
    if pts:
        txt = (f"Ошибок почти нет{period}: теряет в среднем {acpl:.0f}, а у людей его уровня обычно {exp:.0f}. "
               f"Он играет в {1 / ratio:.1f} раза точнее своего уровня.")
    else:
        txt = f"Ошибается как обычный игрок своего уровня: теряет {acpl:.0f}, обычно {exp:.0f}."
    sig.append(_sig("accuracy", "Точность", pts > 0, 2 if pts >= 2 else 1, txt, round(acpl), round(exp), "потеря за ход"))

    # 2. Совпадение с первым ходом движка
    known = [m["match"] for m in A if m.get("match") is not None]
    if known:
        match = fmean(known)
        norm = match_norm(rating)
        diff = match - norm
        pts = 2 if diff >= 0.25 else 1 if diff >= 0.15 else 0
        score += pts
        txt = (f"Ходит как движок в {_pct(match)}% сложных позиций{period}. У людей его уровня — около {_pct(norm)}%."
               if pts else f"С движком совпадает в {_pct(match)}% позиций — как у людей его уровня (около {_pct(norm)}%).")
        sig.append(_sig("match", "Совпадение с движком", pts > 0, pts, txt, _pct(match), _pct(norm), "%"))

    # 2б. Ключевые моменты: единственный непростой ход (ловит тех, кто подсматривает только иногда)
    on = sum(int(m.get("only_n") or 0) for m in A)
    of = sum(int(m.get("only_found") or 0) for m in A)
    if on >= 10:
        from app.core.anticheat_rules import only_norm
        rate, norm = of / on, only_norm(rating)
        fasts = [m["fast_only"] for m in A if m.get("fast_only") is not None]
        fast = fmean(fasts) if fasts else None
        pts = 2 if rate - norm >= 0.30 else 1 if rate - norm >= 0.20 else 0
        score += pts
        if pts:
            txt = (f"В ключевых моментах, где спасает только один непростой ход, находит его в {_pct(rate)}% случаев "
                   f"({of} из {on}){period}. Люди его уровня — около {_pct(norm)}%. Так играет тот, кто подсматривает "
                   f"в движок только в решающие моменты, а остальные ходы делает сам.")
            if fast is not None and fast >= 0.5:
                txt += " И такие ходы он делает быстрее, чем обычные, — человек над ними обычно думает дольше."
        else:
            txt = (f"В ключевых моментах находит единственный ход в {_pct(rate)}% случаев ({of} из {on}) — "
                   f"как люди его уровня (около {_pct(norm)}%).")
        sig.append(_sig("only", "Ключевые моменты", pts > 0, pts, txt, _pct(rate), _pct(norm), "%"))

    # 2в. Выходит из игры во время своего хода и возвращается с ходом движка (подсказка на том же телефоне)
    sn = sum(int(m.get("switch_n") or 0) for m in M)
    sb = sum(int(m.get("switch_best") or 0) for m in M)
    if sn >= 3:
        rate = sb / sn
        pts = 2 if sn >= 5 and rate >= 0.8 else 1 if rate >= 0.7 else 0
        score += pts
        if pts:
            txt = (f"{sn} раз выходил из игры во время своего хода и сходил сразу после возвращения — и {sb} из этих "
                   f"ходов лучшие у движка. Так выглядит подсказка из шахматной программы на том же телефоне.")
        else:
            txt = (f"Выходил из игры во время своего хода {sn} раз, но после возвращения обычно играл не как движок "
                   f"(лучший ход в {sb} из {sn}) — похоже, просто отвлекался.")
        sig.append(_sig("switch", "Выход из игры перед ходом", pts > 0, pts, txt, sb, sn, "ходов"))

    # 3. Сколько партий античит пометил как подозрительные
    flagged = sum(1 for e in assessed[:10] if (e.get("level") or 0) >= 2)
    engine = sum(1 for e in assessed[:10] if (e.get("level") or 0) >= 3)
    seen = min(10, len(assessed))
    share = flagged / seen
    pts = 2 if share >= 0.5 else 1 if share >= 0.3 else 0
    score += pts
    txt = (f"{flagged} из {seen} последних партий сыграны подозрительно точно"
           + (f", из них {engine} — с точностью движка." if engine else ".")) if pts else \
        f"Подозрительных партий: {flagged} из {seen} последних — это бывает и у честных игроков."
    sig.append(_sig("flagged", "Подозрительные партии", pts > 0, pts, txt, flagged, seen, "партий"))

    # 4. Время на ход: у людей оно скачет (простое — быстро, сложное — долго)
    cvs = [m["time_cv"] for m in M if m.get("time_cv") is not None and (m.get("time_mean_ms") or 0) >= 1500]
    if len(cvs) >= 3:
        flat = sum(1 for c in cvs if c < 0.3) / len(cvs)
        pts = 2 if flat >= 0.6 else 1 if flat >= 0.4 else 0
        score += pts
        mean_s = fmean((m.get("time_mean_ms") or 0) for m in M if m.get("time_cv") is not None) / 1000
        txt = (f"Время на ход почти всегда одинаковое (около {mean_s:.0f} с) и в простых, и в сложных позициях — "
               f"так бывает, когда ход подсказывает программа. Так в {_pct(flat)}% партий.") if pts else \
            "Время на ход меняется, как у живого человека: быстро в простых позициях, дольше в сложных."
        sig.append(_sig("time", "Время на ход", pts > 0, pts, txt, _pct(flat), 20, "% партий с ровным временем"))

    # 5. Скачок силы: сравнение последних партий с его же прошлыми
    if len(assessed) >= RECENT + 3:
        rec = [m["acpl"] / m["expected"] for m in M[:RECENT] if m.get("expected")]
        old = [m["acpl"] / m["expected"] for m in M[RECENT:] if m.get("expected")]
        if rec and old:
            r_now, r_old = fmean(rec), fmean(old)
            jump = r_old >= 0.8 and r_now <= 0.5
            pts = 2 if jump else 0
            score += pts
            txt = (f"Внезапно стал играть намного сильнее: раньше ошибался как обычный игрок, "
                   f"а в последних {len(rec)} партиях ошибок в {r_old / r_now:.1f} раза меньше.") if jump else \
                "Сила игры ровная: последние партии похожи на прошлые."
            sig.append(_sig("jump", "Скачок силы", jump, 2, txt, round(r_now, 2), round(r_old, 2), ""))
    # сильному новичку рейтинг быстрее поднимает сама игра (rating.climb) — это не признак против него
    climbing = bool(ml and ml.get("verdict") == "обычный" and (ml.get("strength") or 0) >= rating)
    if elo_gain_recent is not None and elo_gain_recent >= 150 and not climbing:
        score += 1
        sig.append(_sig("elo", "Рейтинг", True, 1,
                        f"За последние 10 партий рейтинг вырос на {elo_gain_recent}. Быстрый рост бывает и у честных, "
                        f"но вместе с другими признаками это важно.", elo_gain_recent, 50, "ELO"))

    # 6. Уходы со вкладки во время партии
    blur = [m.get("blur_per_move") for m in M if m.get("blur_per_move") is not None]
    if blur:
        b = fmean(blur)
        pts = 1 if b >= 2.5 else 0
        score += pts
        txt = (f"Во время партии часто уходит из игры: в среднем {b:.1f} с на каждый ход — "
               f"возможно, смотрит ход в другой программе.") if pts else "Во время партии из игры почти не уходит."
        sig.append(_sig("blur", "Уходы из игры", pts > 0, 1, txt, round(b, 1), 0.5, "с на ход"))

    # 6б. Потеря шансов на победу по серии партий (и в выигранных позициях)
    if wl_sig:
        score += wl_pts
        sig.append(wl_sig)

    # 7. ML-модель и жалобы
    if ml and ml.get("available") and ml.get("probability") is not None:
        p = float(ml["probability"])
        pts = {"высокий": 2, "повышенный": 1}.get(ml.get("verdict"), 0)
        score += pts
        sig.append(_sig("ml", "Модель античита", pts > 0, pts,
                        ("Играет точнее честных людей с таким же ритмом и дебютом. Риск " + ml["verdict"] + "." if pts else
                         "Точность подходит к его ритму и дебюту: модель помощи движка не видит."), _pct(p), 50, "%"))
    if reports_confirmed or reports_open:
        pts = 1 if reports_confirmed else 0
        score += pts
        sig.append(_sig("reports", "Жалобы", pts > 0, 1,
                        f"Жалоб: подтверждено {reports_confirmed}, ждут проверки {reports_open}.", reports_confirmed, 0, ""))

    # Модель уже просила админа посмотреть игрока: пока эти партии в окне, карточка не зелёная, даже если риск потом спал
    asked = any((e.get("metrics") or {}).get("ml_notice") for e in events)
    if asked:
        sig.append(_sig("ml_notice", "Письмо от модели", True, 1,
                        "Недавно модель просила вас посмотреть этого игрока. Карточка не станет зелёной, пока эти партии не выйдут из окна."))

    score = min(10, score)
    strong = sum(1 for s in sig if s["bad"] and s["strength"] >= 2)
    if (score >= 7 and strong >= 3) or (wl_pts >= 3 and wl_games >= 5):
        light, title = "red", "Скорее всего читер"
        advice = ("Признаки сильные и сходятся. Решение по правилам: бан, выигрыши не выплачивать, ставки вернуть соперникам. "
                  "Если сомневаетесь — задержите выплату и посмотрите ещё несколько партий.")
    elif score >= 4 or asked or (ml and ml.get("available") and ml.get("verdict") in ("высокий", "повышенный")):
        light, title = "yellow", "Неясно — нужно понаблюдать"
        advice = ("Есть подозрительные признаки, но их недостаточно для бана. Задержите выигрыш, дайте сыграть ещё "
                  "5 партий и посмотрите карточку снова. Честного игрока банить хуже, чем пропустить одного читера.")
    else:
        light, title = "green", "Похоже на честного игрока"
        advice = "Признаков читов нет или они слабые. Выигрыш можно выплачивать."
    sig.sort(key=lambda s: (-s["strength"], not s["bad"]))
    out.update(score=score, light=light, title=title, signals=sig, advice=advice, strong=strong)
    return out


async def player_verdict(uid: str, ml: Optional[Dict] = None) -> Dict:
    conn = await db_connect()
    try:
        elo = await conn.fetchval("SELECT elo FROM users WHERE tg_id = $1", uid)
        rows = await conn.fetch(
            "SELECT level, details FROM anticheat_events WHERE tg_id = $1 ORDER BY created_at DESC LIMIT $2", uid, WINDOW * 2)
        gain = await conn.fetchval(
            """SELECT SUM(d) FROM (SELECT CASE WHEN white_tg_id = $1 THEN white_elo_delta ELSE black_elo_delta END AS d
                 FROM games WHERE (white_tg_id = $1 OR black_tg_id = $1) AND result IN ('white','black','draw')
                 AND COALESCE(is_bot_game, FALSE) = FALSE ORDER BY COALESCE(ts_end, ts_start) DESC LIMIT 10) x""", uid)
        rep = await conn.fetchrow(
            """SELECT COUNT(*) FILTER (WHERE status = 'confirmed') AS c, COUNT(*) FILTER (WHERE status = 'open') AS o
               FROM reports WHERE accused_tg_id = $1""", uid)
    finally:
        await db_release(conn)
    events = []
    for r in rows:
        d = r["details"]
        d = json.loads(d) if isinstance(d, str) else (d or {})
        events.append({"level": r["level"], "metrics": d.get("metrics") or {}})
    return build(events, rating=int(elo or 1200), elo_gain_recent=int(gain) if gain is not None else None, ml=ml,
                 reports_confirmed=int(rep["c"] or 0) if rep else 0, reports_open=int(rep["o"] or 0) if rep else 0)
