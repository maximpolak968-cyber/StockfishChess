"""
Наказание за читы: бан, деньги — пострадавшим, остаток — конфискация.

Порядок (всё, что касается денег, — одной транзакцией):
1. Заявки читера на вывод, которые ещё не ушли, отклоняются (сумма возвращается на его баланс,
   чтобы пойти пострадавшим). Перевод «в пути» не трогаем — он попадёт в отчёт.
2. Его выигрыши, которые ещё на проверке, не выплачиваются: проигравшим возвращаются ставки целиком.
3. Уже выплаченные ему выигрыши за последние DAYS дней возвращаются соперникам из его баланса
   (от новых к старым, пока хватает денег); комиссию с этих партий возвращает приложение.
4. Остаток баланса — конфискация в пользу приложения (house_ledger: cheat_confiscated).
5. Соперникам возвращается рейтинг, проигранный ему за эти дни.
6. Бан навсегда с причиной «читы» (видна в профиле).
Сначала админ видит план (preview), потом подтверждает (execute).
"""
import json
import uuid
from typing import Dict, List, Optional

from app.core.database import db_connect, db_release

DAYS = 30


async def _plan(conn, uid: str, days: int, lock: bool = False) -> Optional[Dict]:
    u = await conn.fetchrow(
        "SELECT tg_id, username, balance_cents, locked_cents, is_banned, ban_reason FROM users WHERE tg_id = $1"
        + (" FOR UPDATE" if lock else ""), uid)
    if not u:
        return None
    open_holds = await conn.fetch(
        "SELECT * FROM payout_holds WHERE winner = $1 AND status IN ('held', 'review') ORDER BY created_at"
        + (" FOR UPDATE" if lock else ""), uid)
    paid = await conn.fetch(
        """SELECT * FROM payout_holds WHERE winner = $1 AND kind = 'game' AND status = 'released' AND loser IS NOT NULL
           AND created_at > NOW() - make_interval(days => $2) ORDER BY created_at DESC""" + (" FOR UPDATE" if lock else ""),
        uid, days)
    elo = await conn.fetch(
        """SELECT match_id, CASE WHEN white_tg_id = $1 THEN black_tg_id ELSE white_tg_id END AS victim,
                  CASE WHEN white_tg_id = $1 THEN black_elo_delta ELSE white_elo_delta END AS d
           FROM games WHERE (white_tg_id = $1 OR black_tg_id = $1) AND COALESCE(is_bot_game, FALSE) = FALSE
             AND ((result = 'white' AND white_tg_id = $1) OR (result = 'black' AND black_tg_id = $1))
             AND COALESCE(ts_end, ts_start) > NOW() - make_interval(days => $2)""", uid, days)
    pending_wd = await conn.fetch(
        "SELECT id, amount_cents, status FROM wallet_tx WHERE tg_id = $1 AND kind = 'withdraw' AND status IN ('pending', 'processing')", uid)

    left = int(u["balance_cents"] or 0)
    victims: Dict[str, Dict] = {}

    def vic(v):
        return victims.setdefault(v, {"id": v, "cents": 0, "games": 0, "elo": 0, "held": 0})

    alloc = []
    for h in paid:
        from_cheater = min(int(h["amount_cents"]), left)
        left -= from_cheater
        fee = int(h["fee_cents"] or 0)
        alloc.append((h, from_cheater, fee))
        v = vic(h["loser"]); v["cents"] += from_cheater + fee; v["games"] += 1
    for h in open_holds:
        if h["kind"] == "game" and h["loser"]:
            v = vic(h["loser"]); v["cents"] += int(h["stake_cents"]); v["held"] += 1
    for g in elo:
        if g["victim"] and g["d"] is not None and int(g["d"]) < 0:
            vic(g["victim"])["elo"] += -int(g["d"])
    names = {}
    if victims:
        for r in await conn.fetch("SELECT tg_id, username FROM users WHERE tg_id = ANY($1::text[])", list(victims)):
            names[r["tg_id"]] = r["username"] or r["tg_id"]
    vlist = sorted(victims.values(), key=lambda v: -v["cents"])
    for v in vlist:
        v["name"] = names.get(v["id"], v["id"])
    return {
        "user": u, "open_holds": open_holds, "alloc": alloc, "elo": elo, "victims": vlist,
        "summary": {
            "id": uid, "name": u["username"] or uid, "days": days,
            "balance_cents": int(u["balance_cents"] or 0), "locked_cents": int(u["locked_cents"] or 0),
            "withdraw_pending_cents": sum(int(w["amount_cents"]) for w in pending_wd),
            "held_count": len(open_holds), "held_cents": sum(int(h["amount_cents"]) for h in open_holds),
            "paid_games": len(paid), "paid_cents": sum(int(h["amount_cents"]) for h in paid),
            "to_victims_from_balance": sum(a[1] for a in alloc), "fees_refunded": sum(a[2] for a in alloc),
            "confiscated_cents": left,
            "victims": [{k: v[k] for k in ("id", "name", "cents", "games", "held", "elo")} for v in vlist],
            "already": bool(u["is_banned"]) and u["ban_reason"] == "cheat",
        },
    }


async def preview(uid: str, days: int = DAYS) -> Dict:
    conn = await db_connect()
    try:
        p = await _plan(conn, uid, days)
    finally:
        await db_release(conn)
    if not p:
        return {"ok": False, "error": "not_found"}
    s = p["summary"]
    # заявки на вывод будут отклонены и пойдут пострадавшим — показываем это заранее
    s["note_withdraw"] = s["withdraw_pending_cents"] > 0
    return {"ok": True, **s}


async def execute(uid: str, admin_id: str, days: int = DAYS) -> Dict:
    from app.core import cryptopay, escrow
    conn = await db_connect()
    try:
        u = await conn.fetchrow("SELECT is_banned, ban_reason FROM users WHERE tg_id = $1", uid)
        wds = await conn.fetch("SELECT id FROM wallet_tx WHERE tg_id = $1 AND kind = 'withdraw' AND status IN ('pending', 'processing')", uid)
    finally:
        await db_release(conn)
    if not u:
        return {"ok": False, "error": "not_found"}
    if u["is_banned"] and u["ban_reason"] == "cheat":
        return {"ok": False, "error": "already_punished"}

    # 0. сразу бан: пока считаем, читер не должен успеть вывести или сыграть
    conn = await db_connect()
    try:
        await conn.execute("UPDATE users SET is_banned = 1 WHERE tg_id = $1", uid)
    finally:
        await db_release(conn)
    # 1. заявки на вывод — назад на баланс (с проверкой в Crypto Pay, что перевод не ушёл)
    skipped = []
    for w in wds:
        try:
            await cryptopay.reject_withdraw(w["id"])
        except cryptopay.CryptoPayError as e:
            skipped.append({"id": w["id"], "why": e.name})
        except Exception as e:
            skipped.append({"id": w["id"], "why": str(e)})

    conn = await db_connect()
    try:
        async with conn.transaction():
            p = await _plan(conn, uid, days, lock=True)
            # 2. выигрыши на проверке — не выплачивать, ставки проигравшим
            for h in p["open_holds"]:
                await escrow._refund(conn, h, admin_id)
            # 3. уже выплаченные выигрыши — соперникам
            for h, from_cheater, fee in p["alloc"]:
                back = from_cheater + fee
                if back <= 0:
                    continue
                await conn.execute("UPDATE users SET balance_cents = balance_cents + $1 WHERE tg_id = $2", back, h["loser"])
                await conn.execute(
                    "INSERT INTO wallet_tx (id, tg_id, kind, amount_cents, status, comment, match_id) "
                    "VALUES ($1, $2, 'stake_refund', $3, 'completed', $4, $5)",
                    uuid.uuid4().hex, h["loser"], back, f"Возврат: соперник наказан за читы ({h['match_id']})", h["match_id"])
                if fee:
                    await escrow.ledger(conn, "fee_refund", -fee, h["match_id"])
                await conn.execute("UPDATE payout_holds SET status = 'clawed_back', decided_at = NOW(), decided_by = $2 "
                                   "WHERE match_id = $1", h["match_id"], admin_id)
            # 4. остаток — конфискация; баланс читера — в ноль
            taken = p["summary"]["to_victims_from_balance"] + p["summary"]["confiscated_cents"]
            if taken:
                await conn.execute("UPDATE users SET balance_cents = balance_cents - $1 WHERE tg_id = $2", taken, uid)
                await conn.execute(
                    "INSERT INTO wallet_tx (id, tg_id, kind, amount_cents, status, comment) VALUES ($1, $2, 'cheat_penalty', $3, 'completed', $4)",
                    uuid.uuid4().hex, uid, taken, "Нечестная игра: баланс изъят, выигрыши возвращены соперникам")
            await escrow.ledger(conn, "cheat_confiscated", p["summary"]["confiscated_cents"], f"cheat:{uid}")
            # 5. рейтинг — пострадавшим
            for v in p["victims"]:
                if v["elo"]:
                    await conn.execute("UPDATE users SET elo = elo + $1 WHERE tg_id = $2", v["elo"], v["id"])
            # 6. бан с причиной
            await conn.execute("UPDATE users SET is_banned = 1, ban_reason = 'cheat', banned_at = NOW() WHERE tg_id = $1", uid)
    finally:
        await db_release(conn)
    try:
        from app.core.game_store import delete_cached_rating
        for v in p["victims"]:
            if v["elo"]:
                await delete_cached_rating(v["id"])
    except Exception as e:
        print(f"[Punish] Кэш рейтинга: {e}")
    s = p["summary"]
    await _notify_all(uid, s)
    print(f"[Punish] {uid} наказан админом {admin_id}: пострадавшим {sum(v['cents'] for v in s['victims'])}c, "
          f"конфисковано {s['confiscated_cents']}c")
    return {"ok": True, **s, "skipped_withdrawals": skipped}


async def _notify_all(uid: str, s: Dict):
    try:
        from app.instances import bot
    except Exception:
        return
    async def send(to, text):
        try:
            await bot.send_message(int(to), text)
        except Exception as e:
            print(f"[Punish] Не удалось уведомить {to}: {e}")
    await send(uid, "⛔️ Ваш аккаунт заблокирован за нечестную игру (помощь программы во время партий). "
                    "Выигрыши возвращены соперникам, баланс изъят. Если считаете это ошибкой — напишите в поддержку.")
    for v in s["victims"]:
        parts = []
        if v["cents"]:
            parts.append(f"на баланс вернулось ${v['cents'] / 100:.2f}")
        if v["elo"]:
            parts.append(f"рейтинг +{v['elo']}")
        if parts:
            await send(v["id"], f"🛡 Ваш соперник наказан за нечестную игру: {', '.join(parts)}. Спасибо, что играете честно!")
