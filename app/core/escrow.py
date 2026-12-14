"""
Выигрыш в партиях на деньги — сначала «на проверке», и поиск сговора.

Как работает:
1. Партия на ставку закончилась победой → проигравший теряет ставку как обычно, победителю возвращается его ставка,
   а чистый выигрыш (банк минус комиссия минус своя ставка) не зачисляется сразу, а встаёт на проверку (payout_holds).
2. Когда Stockfish разобрал партию (или её и не нужно разбирать — короткая), проверка решает:
   • всё чисто → выигрыш зачисляется сам, обычно через пару минут;
   • есть причины (античит, сговор) → ждёт решения админа: «Выплатить» или «Вернуть проигравшему».
3. Без разбора Stockfish выигрыш сам не выплачивается никогда. Если разбор не готов за HOLD_MAX_MIN минут
   (большая очередь) или не удался — выигрыш уходит на ручную проверку, админ получает сообщение.

Сговор («слив» денег одному аккаунту) ищется по паре игроков за 30 дней:
• деньги текут в одну сторону: из 3+ партий на ставку один выиграл 80%+, перешло от $5;
• проигравший 2+ раза быстро сдаётся/проигрывает именно этому сопернику (меньше 10 своих ходов);
• против этого соперника проигравший играет вдвое хуже своего обычного уровня (по разбору Stockfish);
• больше половины партий на деньги у победителя — с этим соперником;
• проигравший сдался в выигранной позиции (после своего хода был впереди на 3+ пешки);
• победитель и проигравший заходят с одного телефона (app/core/links.py) — сразу на проверку;
  одна сеть (IP) — только вместе с другими признаками: дома в одной Wi-Fi играет и честная семья.
"""
import asyncio
import json
from typing import Dict, List, Optional

from app.core.database import db_connect, db_release

HOLD_MAX_MIN = 60          # разбор не готов дольше — на ручную проверку (сам выигрыш без разбора не уходит)
SLOW_PREFIX = "разбор Stockfish не готов"   # такая проверка решится сама, когда разбор будет готов
DAYS = 30
FLOW_MIN_GAMES = 3
FLOW_SHARE = 0.8
FLOW_MIN_CENTS = 500
QUICK_MOVES = 10
QUICK_MIN = 2
CPL_FACTOR = 2.0
CPL_MIN = 80
LINKED_MIN_GAMES = 4
LINKED_SHARE = 0.5
THROW_CP = 300             # сдался, будучи впереди на столько (после своего последнего хода)


async def ensure_schema(conn):
    await conn.execute("""CREATE TABLE IF NOT EXISTS payout_holds (
        match_id TEXT PRIMARY KEY, winner TEXT NOT NULL, loser TEXT NOT NULL, stake_cents INTEGER NOT NULL,
        amount_cents INTEGER NOT NULL, tx_id TEXT, status TEXT NOT NULL DEFAULT 'held', reasons JSONB,
        created_at TIMESTAMPTZ DEFAULT NOW(), decided_at TIMESTAMPTZ, decided_by TEXT)""")
    await conn.execute("CREATE INDEX IF NOT EXISTS payout_holds_status ON payout_holds (status)")
    # призы турниров тоже проходят проверку: у них нет проигравшего
    await conn.execute("ALTER TABLE payout_holds ALTER COLUMN loser DROP NOT NULL")
    await conn.execute("ALTER TABLE payout_holds ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'game'")
    await conn.execute("ALTER TABLE payout_holds ADD COLUMN IF NOT EXISTS tournament_id INTEGER")
    await conn.execute("ALTER TABLE payout_holds ADD COLUMN IF NOT EXISTS fee_cents INTEGER NOT NULL DEFAULT 0")
    # доход приложения: комиссии партий и турниров (и возвраты комиссии)
    await conn.execute("""CREATE TABLE IF NOT EXISTS house_ledger (
        id BIGSERIAL PRIMARY KEY, kind TEXT NOT NULL, amount_cents INTEGER NOT NULL, ref TEXT,
        created_at TIMESTAMPTZ DEFAULT NOW())""")
    # копия состояния идущей партии (если Redis потеряет данные)
    await conn.execute("ALTER TABLE games ADD COLUMN IF NOT EXISTS live_state JSONB")


async def ledger(conn, kind: str, cents: int, ref: str):
    if cents:
        await conn.execute("INSERT INTO house_ledger (kind, amount_cents, ref) VALUES ($1, $2, $3)", kind, int(cents), str(ref))


# ---------------------------------------------------------------- удержание

async def hold_in(conn, match_id: str, winner: str, loser: str, stake_cents: int, amount_cents: int,
                  kind: str = "game", tournament_id: Optional[int] = None, comment: Optional[str] = None):
    """Внутри уже открытой транзакции: выигрыш (или приз) — «на проверке», в истории кошелька — строка со статусом pending."""
    import uuid
    txid = uuid.uuid4().hex
    fee = int(stake_cents) - int(amount_cents) if kind == "game" else 0
    done = await conn.fetchval(
        "INSERT INTO payout_holds (match_id, winner, loser, stake_cents, amount_cents, tx_id, kind, tournament_id, fee_cents) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9) ON CONFLICT (match_id) DO NOTHING RETURNING match_id",
        match_id, winner, loser, int(stake_cents), int(amount_cents), txid, kind, tournament_id, fee)
    if done:
        await conn.execute(
            "INSERT INTO wallet_tx (id, tg_id, kind, amount_cents, status, comment, match_id) VALUES ($1, $2, $3, $4, 'pending', $5, $6)",
            txid, winner, "game_win" if kind == "game" else "tournament_prize", int(amount_cents),
            comment or f"win {match_id} — на проверке", match_id if kind == "game" else f"tour{tournament_id}")
        print(f"[Escrow] {match_id}: {amount_cents}c игрока {winner} на проверке")


async def hold(match_id: str, winner: str, loser: str, stake_cents: int, amount_cents: int):
    conn = await db_connect()
    try:
        async with conn.transaction():
            await hold_in(conn, match_id, winner, loser, stake_cents, amount_cents)
    finally:
        await db_release(conn)


async def held_cents(uid: str) -> int:
    conn = await db_connect()
    try:
        return int(await conn.fetchval(
            "SELECT COALESCE(SUM(amount_cents), 0) FROM payout_holds WHERE winner = $1 AND status IN ('held', 'review')", str(uid)) or 0)
    finally:
        await db_release(conn)


async def _pay(conn, h, by: Optional[str]):
    await conn.execute("UPDATE users SET balance_cents = balance_cents + $1 WHERE tg_id = $2", int(h["amount_cents"]), h["winner"])
    await conn.execute("UPDATE wallet_tx SET status = 'completed' WHERE id = $1", h["tx_id"])
    await conn.execute("UPDATE payout_holds SET status = 'released', decided_at = NOW(), decided_by = $2 WHERE match_id = $1",
                       h["match_id"], by)


async def _refund(conn, h, by: Optional[str]):
    """Выигрыш не выплачивается; проигравшему возвращается вся его ставка (комиссию тоже возвращаем).
    Приз турнира: не выплачивается и остаётся у приложения (админ может распорядиться им вручную)."""
    import uuid
    await conn.execute("UPDATE wallet_tx SET status = 'cancelled' WHERE id = $1", h["tx_id"])
    if h["kind"] == "tournament":
        await ledger(conn, "prize_withheld", int(h["amount_cents"]), h["match_id"])
        await conn.execute("UPDATE payout_holds SET status = 'refunded', decided_at = NOW(), decided_by = $2 WHERE match_id = $1",
                           h["match_id"], by)
        return
    await ledger(conn, "fee_refund", -int(h["fee_cents"] or 0), h["match_id"])
    await conn.execute("UPDATE users SET balance_cents = balance_cents + $1 WHERE tg_id = $2", int(h["stake_cents"]), h["loser"])
    await conn.execute(
        "INSERT INTO wallet_tx (id, tg_id, kind, amount_cents, status, comment, match_id) VALUES ($1, $2, 'stake_refund', $3, 'completed', $4, $5)",
        uuid.uuid4().hex, h["loser"], int(h["stake_cents"]), f"Возврат ставки: соперник нарушил правила ({h['match_id']})", h["match_id"])
    await conn.execute("UPDATE payout_holds SET status = 'refunded', decided_at = NOW(), decided_by = $2 WHERE match_id = $1",
                       h["match_id"], by)


async def decide(match_id: str, action: str, admin_id: str) -> dict:
    conn = await db_connect()
    try:
        async with conn.transaction():
            h = await conn.fetchrow("SELECT * FROM payout_holds WHERE match_id = $1 FOR UPDATE", match_id)
            if not h:
                return {"ok": False, "error": "not_found"}
            if h["status"] not in ("held", "review"):
                return {"ok": False, "error": "already_decided"}
            if action == "pay":
                await _pay(conn, h, admin_id)
            elif action == "refund":
                await _refund(conn, h, admin_id)
            else:
                return {"ok": False, "error": "bad_action"}
    finally:
        await db_release(conn)
    await _tell_players(h, action)
    return {"ok": True}


async def _tell_players(h, action: str):
    try:
        from app.instances import bot
        amount, stake = int(h["amount_cents"]) / 100, int(h["stake_cents"]) / 100
        if h["kind"] == "tournament":
            await bot.send_message(int(h["winner"]), f"✅ Приз турнира проверен: +${amount:.2f} зачислено на баланс." if action == "pay"
                                   else "❌ Приз турнира не выплачен: проверка нашла нарушение правил.")
            return
        if action == "pay":
            await bot.send_message(int(h["winner"]), f"✅ Партия проверена: выигрыш +${amount:.2f} зачислен на баланс.")
        else:
            await bot.send_message(int(h["winner"]), "❌ Выигрыш за партию не выплачен: проверка нашла нарушение правил.")
            await bot.send_message(int(h["loser"]), f"↩️ Ставка ${stake:.2f} возвращена: соперник в этой партии нарушил правила.")
    except Exception as e:
        print(f"[Escrow] Не удалось уведомить игроков {h['match_id']}: {e}")


# ---------------------------------------------------------------- сговор

async def pair_flags(conn, winner: str, loser: str) -> List[str]:
    """Признаки сговора между двумя игроками (победитель последней партии и проигравший)."""
    games = await conn.fetch(
        f"""SELECT g.match_id, g.white_tg_id, g.result, g.stake_cents,
                   (SELECT COUNT(*) FROM game_moves m WHERE m.match_id = g.match_id AND m.tg_id = $2) AS loser_moves,
                   (SELECT AVG(m.cpl) FROM game_moves m WHERE m.match_id = g.match_id AND m.tg_id = $2 AND m.cpl IS NOT NULL) AS loser_cpl
            FROM games g
            WHERE g.stake_cents > 0 AND g.result IN ('white', 'black', 'draw')
              AND COALESCE(g.ts_end, g.ts_start) > NOW() - INTERVAL '{DAYS} days'
              AND ((g.white_tg_id = $1 AND g.black_tg_id = $2) OR (g.white_tg_id = $2 AND g.black_tg_id = $1))""", winner, loser)
    out = []
    def won_by(g):
        if g["result"] == "draw":
            return None
        black = loser if g["white_tg_id"] == winner else winner
        return g["white_tg_id"] if g["result"] == "white" else black
    n = len(games)
    w_wins = [g for g in games if won_by(g) == winner]
    l_wins = [g for g in games if won_by(g) == loser]
    flow = sum(int(g["stake_cents"]) for g in w_wins) - sum(int(g["stake_cents"]) for g in l_wins)
    if n >= FLOW_MIN_GAMES and len(w_wins) / n >= FLOW_SHARE and flow >= FLOW_MIN_CENTS:
        out.append(f"деньги текут в одну сторону: из {n} партий на ставку с этим соперником выиграно {len(w_wins)}, перешло ${flow / 100:.2f} за {DAYS} дней")
    quick = [g for g in w_wins if int(g["loser_moves"] or 0) < QUICK_MOVES]
    if len(quick) >= QUICK_MIN:
        out.append(f"соперник {len(quick)} раз проиграл ему меньше чем за {QUICK_MOVES} своих ходов")
    cpls = [float(g["loser_cpl"]) for g in w_wins if g["loser_cpl"] is not None]
    if len(cpls) >= 2:
        usual = await conn.fetchval(
            """SELECT AVG(m.cpl) FROM game_moves m JOIN games g ON g.match_id = m.match_id
               WHERE m.tg_id = $1 AND m.cpl IS NOT NULL AND NOT (g.white_tg_id = $2 OR g.black_tg_id = $2)""", loser, winner)
        here = sum(cpls) / len(cpls)
        if usual and here >= CPL_MIN and here >= CPL_FACTOR * float(usual):
            out.append(f"против него соперник играет намного хуже обычного: ошибка {here:.0f} против своих {float(usual):.0f}")
    opps = await conn.fetch(
        f"""SELECT CASE WHEN white_tg_id = $1 THEN black_tg_id ELSE white_tg_id END AS opp, COUNT(*) AS n
            FROM games WHERE (white_tg_id = $1 OR black_tg_id = $1) AND stake_cents > 0 AND result IN ('white','black','draw')
              AND COALESCE(ts_end, ts_start) > NOW() - INTERVAL '{DAYS} days' GROUP BY 1""", winner)
    total = sum(int(r["n"]) for r in opps)
    with_him = sum(int(r["n"]) for r in opps if r["opp"] == loser)
    if total >= LINKED_MIN_GAMES and with_him / total > LINKED_SHARE:
        out.append(f"{with_him} из {total} его партий на деньги — с этим соперником")
    # Сдался в выигранной позиции: честный игрок так не делает, а «слив» денег — делает
    thrown = 0
    for g in w_wins:
        if await conn.fetchval("SELECT end_reason FROM games WHERE match_id = $1", g["match_id"]) != "resign":
            continue
        last = await conn.fetchrow(
            """SELECT eval_before, cpl FROM game_moves WHERE match_id = $1 AND tg_id = $2 AND eval_before IS NOT NULL
               ORDER BY move_number DESC LIMIT 1""", g["match_id"], loser)
        if last and int(last["eval_before"]) - int(last["cpl"] or 0) >= THROW_CP:
            thrown += 1
    if thrown:
        out.append(f"соперник сдался в выигранной позиции ({thrown} раз{'а' if 2 <= thrown <= 4 else ''}) — "
                   f"после своего хода он был впереди на 3+ пешки")
    from app.core import links
    if await links.same_device(conn, winner, loser):
        out.insert(0, "победитель и проигравший заходят с одного телефона — похоже на второй аккаунт")
    elif out and await links.same_network(conn, winner, loser):
        out.append("оба заходят из одной сети (IP)")
    return out


async def scan_pairs(limit: int = 30) -> List[dict]:
    """Для админки: пары игроков с признаками сговора за 30 дней."""
    conn = await db_connect()
    try:
        pairs = await conn.fetch(
            f"""SELECT LEAST(white_tg_id, black_tg_id) AS a, GREATEST(white_tg_id, black_tg_id) AS b, COUNT(*) AS n
                FROM games WHERE stake_cents > 0 AND result IN ('white','black','draw')
                  AND COALESCE(ts_end, ts_start) > NOW() - INTERVAL '{DAYS} days'
                GROUP BY 1, 2 HAVING COUNT(*) >= 2 ORDER BY COUNT(*) DESC LIMIT 200""")
        out = []
        for p in pairs:
            for w, l in ((p["a"], p["b"]), (p["b"], p["a"])):
                flags = await pair_flags(conn, w, l)
                if flags:
                    names = {r["tg_id"]: r["username"] for r in await conn.fetch(
                        "SELECT tg_id, username FROM users WHERE tg_id = ANY($1::text[])", [w, l])}
                    out.append({"winner": {"id": w, "name": names.get(w) or w}, "loser": {"id": l, "name": names.get(l) or l},
                                "games": int(p["n"]), "flags": flags})
            if len(out) >= limit:
                break
        return out
    finally:
        await db_release(conn)


# ---------------------------------------------------------------- проверка

async def _reasons(conn, h) -> List[str]:
    from app.core import anticheat_rules as rules
    out = []
    u = await conn.fetchrow("SELECT is_banned, suspicion_score FROM users WHERE tg_id = $1", h["winner"])
    if u and int(u["is_banned"] or 0):
        out.append("победитель заблокирован")
    ev = await conn.fetchrow("SELECT level, details FROM anticheat_events WHERE match_id = $1 AND tg_id = $2", h["match_id"], h["winner"])
    if ev and ev["level"] is not None and int(ev["level"]) >= 2:
        det = ev["details"]
        det = json.loads(det) if isinstance(det, str) else (det or {})
        out.append("античит в этой партии: " + ((det.get("reasons") or ["подозрительно точная игра"])[0]))
    if u and int(u["suspicion_score"] or 0) >= rules.REVIEW_SCORE:
        out.append(f"высокий счёт подозрений у победителя ({u['suspicion_score']})")
    if h["kind"] == "tournament":   # античит по всем партиям игрока в этом турнире
        n = await conn.fetchval(
            """SELECT COUNT(*) FROM anticheat_events e JOIN games g ON g.match_id = e.match_id
               WHERE g.tournament_id = $1 AND e.tg_id = $2 AND e.level >= 2""", h["tournament_id"], h["winner"])
        if n:
            out.append(f"античит: подозрительно точная игра в {n} партиях турнира")
        return out
    out += await pair_flags(conn, h["winner"], h["loser"])
    return out


async def _analysis_state(conn, h) -> str:
    """Разбор Stockfish партии (или партий турнира) победителя: 'pending' — ещё идёт,
    'error' — не удался ни с одной попытки, 'done' — готов или партия слишком короткая для разбора."""
    if h["kind"] == "tournament":
        rows = await conn.fetch(
            """SELECT q.status FROM analysis_queue q JOIN games g ON g.match_id = q.match_id
               WHERE g.tournament_id = $1 AND $2 IN (g.white_tg_id, g.black_tg_id)""", h["tournament_id"], h["winner"])
        st = {r["status"] for r in rows}
    else:
        st = {await conn.fetchval("SELECT status FROM analysis_queue WHERE match_id = $1", h["match_id"])}
    if st & {"pending", "processing"}:
        return "pending"
    return "error" if "error" in st else "done"


async def review_due():
    """Решает по всем выигрышам «на проверке», которые уже можно решить."""
    conn = await db_connect()
    try:
        rows = await conn.fetch(
            """SELECT h.*, EXTRACT(EPOCH FROM (NOW() - h.created_at)) / 60 AS age_min
               FROM payout_holds h
               WHERE h.status = 'held' OR (h.status = 'review' AND h.reasons->>0 LIKE $1)
               ORDER BY h.created_at LIMIT 50""", SLOW_PREFIX + "%")
        state = {h["match_id"]: await _analysis_state(conn, h) for h in rows}
        from app.core import analysis
        queue = await analysis.queue_stats(conn)
    finally:
        await db_release(conn)
    for h in rows:
        extra = []
        if state[h["match_id"]] == "pending":
            if float(h["age_min"]) < HOLD_MAX_MIN or h["status"] == "review":
                continue   # ждём разбор Stockfish (или уже ждёт у админа — повторно не пишем)
            extra = [f"{SLOW_PREFIX} за {HOLD_MAX_MIN} мин (в очереди {queue['total']}, на деньги {queue['money']}) — "
                     "откройте досье игрока или подождите разбор"]
        elif state[h["match_id"]] == "error":
            extra = ["разбор Stockfish не удался — проверьте партию вручную"]
        conn = await db_connect()
        paid = False
        try:
            async with conn.transaction():
                cur = await conn.fetchrow("SELECT * FROM payout_holds WHERE match_id = $1 FOR UPDATE", h["match_id"])
                if not cur or cur["status"] != h["status"]:
                    continue   # админ уже решил
                reasons = extra + await _reasons(conn, cur)
                if reasons and cur["status"] == "review":   # разбор пришёл, но есть причины — уточняем их, админ уже знает
                    await conn.execute("UPDATE payout_holds SET reasons = $2 WHERE match_id = $1",
                                       cur["match_id"], json.dumps(reasons, ensure_ascii=False))
                    continue
                if reasons:
                    await conn.execute("UPDATE payout_holds SET status = 'review', reasons = $2 WHERE match_id = $1",
                                       cur["match_id"], json.dumps(reasons, ensure_ascii=False))
                else:
                    await _pay(conn, cur, None)
                    paid = True
        finally:
            await db_release(conn)
        if paid:
            print(f"[Escrow] {h['match_id']}: проверено, выигрыш зачислен {h['winner']}")
            try:
                from app.instances import bot
                what = "Приз турнира проверен" if h["kind"] == "tournament" else "Партия проверена: выигрыш"
                await bot.send_message(int(h["winner"]), f"✅ {what} +${int(h['amount_cents']) / 100:.2f} зачислен на баланс.")
            except Exception:
                pass
        else:
            print(f"[Escrow] {h['match_id']}: на ручную проверку — {reasons}")
            await _tell_admin(h, reasons)


async def _tell_admin(h, reasons):
    try:
        from app.core.config import ADMIN_TG_ID
        from app.instances import bot
        if ADMIN_TG_ID:
            await bot.send_message(int(ADMIN_TG_ID),
                (f"💰🔎 <b>Приз турнира на ручной проверке</b>\nТурнир {h['tournament_id']}: игрок {h['winner']}, приз ${int(h['amount_cents']) / 100:.2f}\n"
                 if h["kind"] == "tournament" else
                 f"💰🔎 <b>Выигрыш на ручной проверке</b>\nПартия {h['match_id']}: победитель {h['winner']}, ставка ${int(h['stake_cents']) / 100:.2f}\n")
                + "\n".join("• " + r for r in reasons) + "\n\nРешение — в админке, «Выплаты».")
        await bot.send_message(int(h["winner"]), ("🔎 Приз турнира" if h["kind"] == "tournament" else "🔎 Выигрыш за партию")
                               + " на дополнительной проверке у администратора. Обычно это занимает до суток.")
    except Exception as e:
        print(f"[Escrow] Уведомление: {e}")


async def list_review() -> dict:
    conn = await db_connect()
    try:
        rows = await conn.fetch(
            """SELECT h.*, uw.username AS wn, ul.username AS ln FROM payout_holds h
               LEFT JOIN users uw ON uw.tg_id = h.winner LEFT JOIN users ul ON ul.tg_id = h.loser
               WHERE h.status IN ('review', 'held') ORDER BY h.status DESC, h.created_at""")
        m = await conn.fetchrow(
            """SELECT (SELECT COALESCE(SUM(balance_cents), 0) FROM users) AS balances,
                      (SELECT COALESCE(SUM(locked_cents), 0) FROM users) AS locked,
                      (SELECT COALESCE(SUM(amount_cents), 0) FROM payout_holds WHERE status IN ('held', 'review')) AS held,
                      (SELECT COALESCE(SUM(amount_cents), 0) FROM house_ledger WHERE kind IN ('game_fee', 'fee_refund', 'tournament_fee', 'tournament_fee_refund')) AS fees,
                      (SELECT COALESCE(SUM(amount_cents), 0) FROM house_ledger WHERE kind IN ('game_fee', 'fee_refund', 'tournament_fee', 'tournament_fee_refund')
                         AND created_at > NOW() - INTERVAL '30 days') AS fees_30d,
                      (SELECT COALESCE(SUM(amount_cents), 0) FROM house_ledger WHERE kind = 'prize_withheld') AS withheld""")
    finally:
        await db_release(conn)
    money = {k: int(m[k]) for k in m.keys()}
    money["owed"] = money["balances"] + money["locked"] + money["held"]   # столько приложение должно игрокам
    def item(r):
        rs = r["reasons"]
        rs = json.loads(rs) if isinstance(rs, str) else (rs or [])
        return {"match_id": r["match_id"], "status": r["status"], "amount_cents": int(r["amount_cents"]), "stake_cents": int(r["stake_cents"]),
                "winner": {"id": r["winner"], "name": r["wn"] or r["winner"]},
                "loser": {"id": r["loser"], "name": r["ln"] or r["loser"]} if r["loser"] else None,
                "kind": r["kind"], "tournament_id": r["tournament_id"],
                "reasons": rs, "at": r["created_at"].isoformat() if r["created_at"] else None}
    items = [item(r) for r in rows]
    # Для выигрышей на ручной проверке — светофор карточки проверки победителя (подробно — в досье)
    from app.core import verdict
    cards = {}
    for it in items:
        w = it["winner"]["id"]
        if it["status"] == "review" and w not in cards:
            try:
                v = await verdict.player_verdict(w)
                cards[w] = {"light": v["light"], "title": v["title"], "score": v["score"], "games": v["games"]}
            except Exception as e:
                print(f"[Escrow] Карточка {w}: {e}")
        it["verdict"] = cards.get(w)
    return {"ok": True, "items": items, "money": money}


async def loop():
    await asyncio.sleep(10)
    while True:
        try:
            await review_due()
        except Exception as e:
            print(f"[Escrow] Ошибка проверки: {e}")
        await asyncio.sleep(15)
