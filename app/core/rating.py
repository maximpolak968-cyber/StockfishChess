"""
Рейтинг как на FACEIT: уровни 1–10, сезоны по 3 месяца, калибровка, мягкий сброс, защита от накрутки.

Уровни (пороги FACEIT): 1: 100–500, 2: 501–750, 3: 751–900, 4: 901–1050, 5: 1051–1200,
6: 1201–1350, 7: 1351–1530, 8: 1531–1750, 9: 1751–2000, 10: 2001+. Новый игрок начинает с 1000.

Начисление за партию (только с людьми; партии с ботом рейтинг не меняют):
• ±25 с равным соперником (K = 50 в формуле Эло), с сильным — больше, со слабым — меньше;
• калибровка — первые 10 партий сезона: вдвое больше, но не больше ±60;
• сильный новичок: от 5 партий, 80% побед в последних 10 и сила по дебюту и ритму заметно выше рейтинга —
  победа даёт до +150 (в сутки до +600), пока рейтинг не подойдёт к его силе. Любое подозрение античита это отключает;
• тот же соперник за сутки: 2-я партия — 50%, 3-я — 25%, дальше 0 (накрутка со «вторым аккаунтом»);
• партия короче двух ходов каждого — без рейтинга;
• не больше +150 ELO в сутки после калибровки (до 10-го уровня — не быстрее недели).

Сезон (3 месяца) в конце: итоги и значки топ-3 и топ-10, затем мягкий сброс к 1000:
сохраняется 75% расстояния до 1000, ±10% по форме за последние 50 партий; кто сыграл меньше 20 партий
за сезон — 50%; часть выше 2000 дополнительно сжимается вдвое. Потом снова 10 калибровочных партий.
"""
import json
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from app.core.database import db_connect, db_release

START_ELO = 1000
MEAN_ELO = 1000
MIN_ELO = 100
K = 50
PLACEMENT_GAMES = 10
PLACEMENT_MULT = 2
PLACEMENT_CAP = 60
DAILY_GAIN_CAP = 150
# Сильный игрок с низким рейтингом: чтобы не обыгрывал новичков десятками партий
CLIMB_MULT = 4
CLIMB_CAP = 150            # за одну победу
CLIMB_DAILY_CAP = 600
CLIMB_GAP = 150            # до цели должно быть не меньше
CLIMB_MARGIN = 150         # цель ниже оценки силы на её погрешность
CLIMB_MIN_GAMES = 5
CLIMB_MIN_OPPONENTS = 3    # иначе рейтинг накрутят со вторым аккаунтом
CLIMB_WINRATE = 0.8
CLIMB_NOTE = "вы играете сильнее своего рейтинга — он растёт быстрее"
SAME_OPPONENT = [1.0, 0.5, 0.25]   # 1-я, 2-я, 3-я партия за сутки с тем же соперником, дальше 0
MIN_PLIES = 4
SEASON_MONTHS = 3
RESET_KEEP = 0.75
RESET_KEEP_INACTIVE = 0.50
RESET_ACTIVE_GAMES = 20
RESET_FORM_SPAN = 0.10
TOP_COMPRESS_FROM = 2000
TOP_COMPRESS = 0.5
SEASON_MIN_GAMES = 10   # чтобы попасть в итоги сезона

LEVELS = [(1, 100, 500), (2, 501, 750), (3, 751, 900), (4, 901, 1050), (5, 1051, 1200),
          (6, 1201, 1350), (7, 1351, 1530), (8, 1531, 1750), (9, 1751, 2000), (10, 2001, None)]


def level_of(elo: int) -> int:
    for lv, lo, hi in LEVELS:
        if hi is None or elo <= hi:
            return lv
    return 10


def level_info(elo: int) -> dict:
    lv = level_of(int(elo))
    _, lo, hi = LEVELS[lv - 1]
    nxt = LEVELS[lv][1] if lv < 10 else None
    span = (hi - lo) if hi else 400
    return {"level": lv, "elo": int(elo), "from": lo, "to": hi, "next_at": nxt,
            "to_next": (nxt - int(elo)) if nxt else None,
            "progress": round(min(1.0, max(0.0, (int(elo) - lo) / span)), 3) if lv > 1 else round(min(1.0, max(0.0, int(elo) / 500)), 3)}


def expected(r1: int, r2: int) -> float:
    return 1.0 / (1.0 + 10 ** ((r2 - r1) / 400))


def raw_delta(r_me: int, r_opp: int, score: float) -> float:
    return K * (score - expected(r_me, r_opp))


def adjust(delta: float, *, placement: bool, repeat_index: int, gained_today: int) -> Tuple[int, List[str]]:
    """Итоговое изменение для одного игрока и причины, если оно урезано."""
    notes = []
    if placement:
        delta *= PLACEMENT_MULT
        delta = max(-PLACEMENT_CAP, min(PLACEMENT_CAP, delta))
    mult = SAME_OPPONENT[repeat_index] if repeat_index < len(SAME_OPPONENT) else 0.0
    if mult < 1.0:
        delta *= mult
        notes.append("повторная партия с тем же соперником за сутки" + (" — без рейтинга" if mult == 0 else f" — {int(mult * 100)}%"))
    d = int(round(delta))
    if d > 0 and not placement and gained_today + d > DAILY_GAIN_CAP:
        d = max(0, DAILY_GAIN_CAP - gained_today)
        notes.append(f"дневной предел +{DAILY_GAIN_CAP} ELO")
    return d, notes


def climb(raw: float, *, elo: int, strength: Optional[int], suspicion: int, form: List[Tuple[str, float]],
          repeat_index: int, gained_today: int) -> int:
    """Прибавка сильному новичку за победу (0 — обычный расчёт). form — последние партии до этой: (соперник, очки)."""
    from app.core.anticheat_rules import REVIEW_SCORE
    if strength is None or suspicion >= REVIEW_SCORE or len(form) < CLIMB_MIN_GAMES:
        return 0
    target = strength - CLIMB_MARGIN
    if target < elo + CLIMB_GAP or len({o for o, _ in form}) < CLIMB_MIN_OPPONENTS:
        return 0
    if sum(s for _, s in form) / len(form) < CLIMB_WINRATE:
        return 0
    mult = SAME_OPPONENT[repeat_index] if repeat_index < len(SAME_OPPONENT) else 0.0
    return max(0, int(min(min(CLIMB_CAP, raw * CLIMB_MULT) * mult, CLIMB_DAILY_CAP - gained_today, target - elo)))


def soft_reset(elo: int, season_games: int, winrate: Optional[float]) -> int:
    keep = RESET_KEEP if season_games >= RESET_ACTIVE_GAMES else RESET_KEEP_INACTIVE
    if winrate is not None and season_games >= RESET_ACTIVE_GAMES:
        keep += max(-RESET_FORM_SPAN, min(RESET_FORM_SPAN, (winrate - 0.5) * 2 * RESET_FORM_SPAN))
    top = max(0, elo - TOP_COMPRESS_FROM)
    base = min(elo, TOP_COMPRESS_FROM) + top * TOP_COMPRESS
    return max(MIN_ELO, int(round(MEAN_ELO + (base - MEAN_ELO) * keep)))


# ---------------------------------------------------------------- применение к партии

async def apply_game(match_id: str, white: str, black: str, result: str, plies: int) -> dict:
    """Начисляет ELO обоим игрокам после партии с людьми. Возвращает изменения и причины."""
    score_w = {"white": 1.0, "black": 0.0}.get(result, 0.5)
    conn = await db_connect()
    try:
        async with conn.transaction():
            rows = {r["tg_id"]: r for r in await conn.fetch(
                "SELECT tg_id, elo, placement_left, style_strength, COALESCE(suspicion_score, 0) AS suspicion "
                "FROM users WHERE tg_id = ANY($1::text[]) FOR UPDATE", [white, black])}
            if white not in rows or black not in rows:
                return {"ok": False}
            done = await conn.fetchrow("SELECT white_elo_delta, black_elo_delta FROM games WHERE match_id = $1", match_id)
            if done and done["white_elo_delta"] is not None:   # уже начислено (повторное завершение)
                return {"ok": True, "white": done["white_elo_delta"], "black": done["black_elo_delta"], "notes": []}
            if plies < MIN_PLIES:
                await conn.execute("UPDATE games SET white_elo_delta = 0, black_elo_delta = 0, elo_note = $2 WHERE match_id = $1",
                                   match_id, "меньше двух ходов — без рейтинга")
                return {"ok": True, "white": 0, "black": 0, "notes": ["меньше двух ходов — без рейтинга"]}
            repeat = await conn.fetchval(
                """SELECT COUNT(*) FROM games WHERE match_id <> $1 AND COALESCE(is_bot_game, FALSE) = FALSE
                   AND result IN ('white','black','draw') AND COALESCE(ts_end, ts_start) > NOW() - INTERVAL '24 hours'
                   AND ((white_tg_id = $2 AND black_tg_id = $3) OR (white_tg_id = $3 AND black_tg_id = $2))
                   AND (white_elo_delta IS NOT NULL)""", match_id, white, black)
            out, notes, climbed = {}, [], []
            rw, rb = int(rows[white]["elo"]), int(rows[black]["elo"])
            for uid, me, opp, score in ((white, rw, rb, score_w), (black, rb, rw, 1.0 - score_w)):
                gained = int(await conn.fetchval(
                    """SELECT COALESCE(SUM(CASE WHEN white_tg_id = $1 THEN white_elo_delta ELSE black_elo_delta END), 0)
                       FROM games WHERE (white_tg_id = $1 OR black_tg_id = $1) AND COALESCE(ts_end, ts_start) > NOW() - INTERVAL '24 hours'
                         AND match_id <> $2""", uid, match_id) or 0)
                placement = int(rows[uid]["placement_left"] or 0) > 0
                raw = raw_delta(me, opp, score)
                d, n = adjust(raw, placement=placement, repeat_index=int(repeat or 0), gained_today=max(0, gained))
                if score == 1.0 and rows[uid]["style_strength"] is not None:
                    up = climb(raw, elo=me, strength=rows[uid]["style_strength"], suspicion=int(rows[uid]["suspicion"]),
                               form=await _form(conn, uid, match_id), repeat_index=int(repeat or 0), gained_today=max(0, gained))
                    if up > d:
                        d, n = up, [x for x in n if not x.startswith("дневной предел")]
                        climbed.append(uid)
                out[uid] = d
                notes += [x for x in n if x not in notes]
                win = 1 if score == 1.0 else 0
                await conn.execute(
                    """UPDATE users SET elo = GREATEST($2, elo + $3),
                         placement_left = GREATEST(0, COALESCE(placement_left, 0) - 1),
                         calibrated_once = calibrated_once OR COALESCE(placement_left, 0) <= 1,
                         season_games = COALESCE(season_games, 0) + 1, season_wins = COALESCE(season_wins, 0) + $4,
                         season_peak = GREATEST(COALESCE(season_peak, 0), elo + $3)
                       WHERE tg_id = $1""", uid, MIN_ELO, d, win)
            await conn.execute("UPDATE games SET white_elo_delta = $2, black_elo_delta = $3, elo_note = $4 WHERE match_id = $1",
                               match_id, out[white], out[black], "; ".join(notes) or None)
    finally:
        await db_release(conn)
    try:
        from app.core.game_store import delete_cached_rating
        for uid in (white, black):
            await delete_cached_rating(uid)
    except Exception:
        pass
    return {"ok": True, "white": out[white], "black": out[black], "notes": notes,
            "white_notes": notes + [CLIMB_NOTE] * (white in climbed), "black_notes": notes + [CLIMB_NOTE] * (black in climbed)}


async def _form(conn, uid: str, match_id: str) -> List[Tuple[str, float]]:
    """Последние 10 рейтинговых партий игрока до этой: (соперник, очки)."""
    rows = await conn.fetch(
        """SELECT CASE WHEN white_tg_id = $1 THEN black_tg_id ELSE white_tg_id END AS opp,
                  CASE WHEN result = 'draw' THEN 0.5 WHEN (result = 'white') = (white_tg_id = $1) THEN 1.0 ELSE 0.0 END AS s
           FROM games WHERE (white_tg_id = $1 OR black_tg_id = $1) AND match_id <> $2 AND result IN ('white', 'black', 'draw')
             AND COALESCE(is_bot_game, FALSE) = FALSE AND white_elo_delta IS NOT NULL
           ORDER BY COALESCE(ts_end, ts_start) DESC LIMIT 10""", uid, match_id)
    return [(r["opp"], float(r["s"])) for r in rows]


# ---------------------------------------------------------------- игры на деньги
# Деньги — только между игроками близкой силы и только после калибровки, чтобы профи не обыгрывал новичков.
STAKE_ELO_DIFF = 150        # обычная допустимая разница ELO в игре на ставку
STAKE_ELO_DIFF_WAIT = 250   # после минуты ожидания в поиске — не больше этого, дальше не расширяется
STAKE_WAIT_SEC = 60


def stake_elo_limit(wait_sec: float) -> int:
    return STAKE_ELO_DIFF if wait_sec < STAKE_WAIT_SEC else STAKE_ELO_DIFF_WAIT


async def calibration_left(uid: str) -> int:
    """Сколько калибровочных партий осталось до игры на деньги. Только для новичков: кто хоть раз прошёл
    калибровку, после сброса сезона перекалибровывается, но на деньги играть может."""
    conn = await db_connect()
    try:
        return int(await conn.fetchval(
            "SELECT CASE WHEN calibrated_once THEN 0 ELSE COALESCE(placement_left, 0) END FROM users WHERE tg_id = $1", str(uid)) or 0)
    finally:
        await db_release(conn)


async def stake_block(a: str, b: str) -> Optional[str]:
    """Почему этим двоим нельзя играть на деньги: 'calibration' — или None, если можно.
    Разница в силе здесь не проверяется: с другом (вызов, реванш) можно играть при любом ELO —
    близкую силу требует только поиск незнакомого соперника (см. stake_elo_limit)."""
    conn = await db_connect()
    try:
        rows = {r["tg_id"]: r for r in await conn.fetch(
            "SELECT tg_id, elo, CASE WHEN calibrated_once THEN 0 ELSE COALESCE(placement_left, 0) END AS pl "
            "FROM users WHERE tg_id = ANY($1::text[])", [str(a), str(b)])}
    finally:
        await db_release(conn)
    if str(a) not in rows or str(b) not in rows:
        return "calibration"
    if rows[str(a)]["pl"] > 0 or rows[str(b)]["pl"] > 0:
        return "calibration"
    return None


# ---------------------------------------------------------------- метки для интерфейса

async def marks(uids) -> Dict[str, dict]:
    """Для списков: уровень, ELO и калибровка (уровень скрыт, пока не сыграны 10 партий сезона)."""
    ids = [str(u) for u in uids if u and str(u) != "BOT"]
    if not ids:
        return {}
    conn = await db_connect()
    try:
        rows = await conn.fetch("SELECT tg_id, elo, placement_left FROM users WHERE tg_id = ANY($1::text[])", ids)
    finally:
        await db_release(conn)
    out = {}
    for r in rows:
        left = int(r["placement_left"] or 0)
        out[r["tg_id"]] = {"level": None if left else level_of(int(r["elo"])), "cal": (PLACEMENT_GAMES - left) if left else None}
    return out


async def profile(conn, uid: str, elo: int) -> dict:
    """Уровень, калибровка, текущий сезон, награды и прошлые сезоны — для профиля."""
    season = await current_season(conn)
    srow = await conn.fetchrow(
        """SELECT COALESCE(placement_left, 0) AS pl, COALESCE(season_games, 0) AS g, COALESCE(season_wins, 0) AS w,
                  COALESCE(season_peak, elo) AS peak, calibrated_once AS once FROM users WHERE tg_id = $1""", uid)
    awards = await conn.fetch("SELECT code, title, season_number FROM user_awards WHERE tg_id = $1 ORDER BY created_at DESC", uid)
    history = await conn.fetch(
        """SELECT s.number, r.place, r.elo_end, r.level_end, r.peak_elo, r.games, r.wins FROM season_results r
           JOIN seasons s ON s.id = r.season_id WHERE r.tg_id = $1 ORDER BY s.number DESC LIMIT 12""", uid)
    left = int(srow["pl"]) if srow else 0
    return {
        "level": level_info(elo),
        "calibration": {"played": PLACEMENT_GAMES - left, "of": PLACEMENT_GAMES} if left > 0 else None,
        # на деньги закрыто только новичкам (калибровка ещё ни разу не пройдена)
        "money_calibration": {"played": PLACEMENT_GAMES - left, "of": PLACEMENT_GAMES} if left > 0 and srow and not srow["once"] else None,
        "season": {**season, "games": int(srow["g"]) if srow else 0, "wins": int(srow["w"]) if srow else 0,
                   "peak": int(srow["peak"] or elo) if srow else elo},
        "awards": [{"code": a["code"], "title": a["title"], "season": a["season_number"]} for a in awards],
        "season_history": [dict(h) for h in history],
    }


# ---------------------------------------------------------------- сезоны

async def current_season(conn=None) -> dict:
    own = conn is None
    conn = conn or await db_connect()
    try:
        s = await conn.fetchrow("SELECT * FROM seasons WHERE status = 'active' ORDER BY number DESC LIMIT 1")
        if not s:
            now = datetime.now(timezone.utc)
            num = int(await conn.fetchval("SELECT COALESCE(MAX(number), 0) FROM seasons")) + 1
            # два запроса одновременно не должны создать два сезона (номер уникален)
            await conn.execute(
                "INSERT INTO seasons (number, starts_at, ends_at, status) VALUES ($1, $2, $3, 'active') ON CONFLICT (number) DO NOTHING",
                num, now, _add_months(now, SEASON_MONTHS))
            s = await conn.fetchrow("SELECT * FROM seasons WHERE status = 'active' ORDER BY number DESC LIMIT 1")
    finally:
        if own:
            await db_release(conn)
    left = s["ends_at"] - datetime.now(timezone.utc)
    return {"number": s["number"], "id": s["id"], "starts_at": s["starts_at"].isoformat(), "ends_at": s["ends_at"].isoformat(),
            "days_left": max(0, left.days)}


def _add_months(dt: datetime, months: int) -> datetime:
    m = dt.month - 1 + months
    y, m = dt.year + m // 12, m % 12 + 1
    day = min(dt.day, [31, 29 if y % 4 == 0 and (y % 100 or y % 400 == 0) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1])
    return dt.replace(year=y, month=m, day=day)


AWARDS = {1: ("season_champion", "🥇 Чемпион сезона"), 2: ("season_silver", "🥈 Серебро сезона"),
          3: ("season_bronze", "🥉 Бронза сезона")}


async def close_season_if_due() -> Optional[dict]:
    """Закрывает сезон, если время вышло: итоги, значки, мягкий сброс, новый сезон."""
    conn = await db_connect()
    try:
        async with conn.transaction():
            s = await conn.fetchrow(
                "SELECT * FROM seasons WHERE status = 'active' AND ends_at <= NOW() ORDER BY number LIMIT 1 FOR UPDATE")
            if not s:
                return None
            players = await conn.fetch(
                """SELECT tg_id, elo, COALESCE(season_games, 0) AS g, COALESCE(season_wins, 0) AS w, COALESCE(season_peak, elo) AS peak
                   FROM users WHERE COALESCE(is_banned, 0) = 0 AND COALESCE(season_games, 0) >= $1 AND COALESCE(placement_left, 0) = 0
                   ORDER BY elo DESC, COALESCE(season_wins, 0) DESC, COALESCE(season_peak, elo) DESC, tg_id""", SEASON_MIN_GAMES)
            # Всё — пакетными запросами: при тысячах игроков закрытие занимает секунды,
            # а не минуты (пока идёт транзакция, рейтинг игроков заблокирован и партии ждут)
            await conn.executemany(
                """INSERT INTO season_results (season_id, tg_id, place, elo_end, level_end, peak_elo, games, wins)
                   VALUES ($1, $2, $3, $4, $5, $6, $7, $8) ON CONFLICT DO NOTHING""",
                [(s["id"], p["tg_id"], place, p["elo"], level_of(p["elo"]), p["peak"], p["g"], p["w"]) for place, p in enumerate(players, 1)])
            awards = []
            for place, p in enumerate(players[:10], 1):
                award = AWARDS.get(place) or ("season_top10", "🏅 Топ-10 сезона")
                awards.append((p["tg_id"], award[0], f"{award[1]} {s['number']}", s["number"]))
            await conn.executemany(
                "INSERT INTO user_awards (tg_id, code, title, season_number) VALUES ($1, $2, $3, $4) ON CONFLICT DO NOTHING", awards)
            # мягкий сброс всем: форма — доля побед в последних 50 партиях с людьми (одним запросом на всех)
            everyone = await conn.fetch(
                """WITH g AS (
                       SELECT white_tg_id AS uid, result = 'white' AS won, COALESCE(ts_end, ts_start) AS t FROM games
                        WHERE result IN ('white','black','draw') AND COALESCE(is_bot_game, FALSE) = FALSE AND white_tg_id IS NOT NULL
                       UNION ALL
                       SELECT black_tg_id, result = 'black', COALESCE(ts_end, ts_start) FROM games
                        WHERE result IN ('white','black','draw') AND COALESCE(is_bot_game, FALSE) = FALSE AND black_tg_id IS NOT NULL),
                     last AS (SELECT uid, won, ROW_NUMBER() OVER (PARTITION BY uid ORDER BY t DESC) AS rn FROM g),
                     form AS (SELECT uid, COUNT(*) AS n, COUNT(*) FILTER (WHERE won) AS w FROM last WHERE rn <= 50 GROUP BY uid)
                   SELECT u.tg_id, u.elo, COALESCE(u.season_games, 0) AS g, f.n, f.w
                   FROM users u LEFT JOIN form f ON f.uid = u.tg_id WHERE u.elo IS NOT NULL""")
            ids, elos = [], []
            for u in everyone:
                winrate = (int(u["w"]) / int(u["n"])) if u["n"] and int(u["n"]) >= 10 else None
                ids.append(u["tg_id"]); elos.append(soft_reset(int(u["elo"]), int(u["g"]), winrate))
            await conn.execute(
                """UPDATE users SET elo = x.elo, placement_left = $3, season_games = 0, season_wins = 0, season_peak = x.elo
                   FROM unnest($1::text[], $2::int[]) AS x(tg_id, elo) WHERE users.tg_id = x.tg_id""", ids, elos, PLACEMENT_GAMES)
            await conn.execute("UPDATE seasons SET status = 'finished' WHERE id = $1", s["id"])
            now = datetime.now(timezone.utc)
            await conn.execute("INSERT INTO seasons (number, starts_at, ends_at, status) VALUES ($1, $2, $3, 'active')",
                               s["number"] + 1, now, _add_months(now, SEASON_MONTHS))
            notify = [(p["tg_id"], place) for place, p in enumerate(players, 1)]
    finally:
        await db_release(conn)
    try:   # рейтинг кэшируется на 10 минут — после сброса кэш должен показать новый
        from app.core.game_store import delete_cached_rating
        for u in everyone:
            await delete_cached_rating(u["tg_id"])
    except Exception as e:
        print(f"[Season] Кэш рейтинга: {e}")
    import asyncio
    asyncio.create_task(_announce_season(s["number"], notify))   # тысячи сообщений — не задерживаем закрытие
    return {"closed": s["number"], "ranked": len(notify)}


async def _announce_season(number: int, ranked: List[Tuple[str, int]]):
    import asyncio
    from app.instances import bot
    from app.core.keyboard_policy import play_keyboard
    for uid, place in ranked:
        award = AWARDS.get(place)
        extra = f"\n{award[1]} {number} — значок уже в вашем профиле!" if award else ("\n🏅 Топ-10 сезона — значок в профиле!" if place <= 10 else "")
        try:
            await bot.send_message(int(uid), f"🏁 Сезон {number} завершён. Ваше место: {place}.{extra}\n\n"
                                             f"Начался сезон {number + 1}: рейтинг мягко сброшен, сыграйте 10 калибровочных партий.",
                                   reply_markup=play_keyboard("♟ Играть"))
        except Exception as e:
            print(f"[Season] Не удалось уведомить {uid}: {e}")
        await asyncio.sleep(0.05)


async def season_loop():
    import asyncio, os
    every = max(2, int(os.getenv("SEASON_CHECK_SEC", "600") or 600))
    await asyncio.sleep(min(15, every))
    while True:
        try:
            await current_season()
            res = await close_season_if_due()
            if res:
                print(f"[Season] Сезон {res['closed']} закрыт, в итогах {res['ranked']} игроков")
        except Exception as e:
            print(f"[Season] Ошибка: {e}")
        await asyncio.sleep(every)
