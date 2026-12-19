"""
Админские операции, общие для бота и Mini App.

Каждая функция возвращает словарь: {"ok": True, ...} или {"ok": False, "error": код}.
Проверка, что вызывающий — админ, делается снаружи (бот: _is_admin, Mini App: admin_user).
"""
import json
import uuid
from typing import Optional

from app.core.database import db_connect, db_release, set_rating, normalize_tg_id
from app.core.wallet import wallet_adjust, _to_usd
from app.instances import bot

ELO_MIN, ELO_MAX = 100, 3500
MAX_ADJUST_CENTS = 1_000_000  # $10 000 за одну операцию

_PLAYER_COLS = ("tg_id, username, elo, is_banned, suspicion_score, temp_ban_count, "
                "temp_banned_until, balance_cents, locked_cents, ban_reason")


def _iso(ts) -> Optional[str]:
    return ts.isoformat() if ts else None


def _player(r) -> dict:
    return {
        "id": r["tg_id"], "name": r["username"] or f"ID {r['tg_id']}", "elo": int(r["elo"] or 0),
        "banned": int(r["is_banned"] or 0) == 1, "suspicion": int(r["suspicion_score"] or 0),
        "ban_reason": r["ban_reason"] if "ban_reason" in r.keys() else None,
        "temp_bans": int(r["temp_ban_count"] or 0), "temp_banned_until": _iso(r["temp_banned_until"]),
        "balance_cents": int(r["balance_cents"] or 0), "locked_cents": int(r["locked_cents"] or 0),
    }


async def _with_badges(items):
    from app.core import trust
    b = await trust.badges([i["id"] for i in items])
    for i in items:
        i["badge"] = b.get(i["id"])
    return items


def _norm(tg_id) -> Optional[str]:
    try:
        return normalize_tg_id(str(tg_id).strip())
    except (ValueError, TypeError):
        return None


async def _notify(tg_id: str, text: str):
    try:
        await bot.send_message(int(tg_id), text)
    except Exception as e:
        print(f"[Admin] Не удалось уведомить {tg_id}: {e}")


# ---------------------------------------------------------------- обзор и списки

async def overview() -> dict:
    conn = await db_connect()
    try:
        row = await conn.fetchrow(
            """SELECT
                 (SELECT COUNT(*) FROM users) AS players,
                 (SELECT COUNT(*) FROM users WHERE is_banned = 1) AS banned,
                 (SELECT COUNT(*) FROM users WHERE is_banned = 0 AND suspicion_score > 0) AS suspicious,
                 (SELECT COUNT(*) FROM wallet_tx WHERE status = 'pending' AND kind IN ('deposit','withdraw')) AS pending,
                 (SELECT COALESCE(SUM(balance_cents),0) FROM users) AS balances,
                 (SELECT COALESCE(SUM(locked_cents),0) FROM users) AS locked,
                 (SELECT COUNT(*) FROM games WHERE ts_start > NOW() - INTERVAL '24 hours') AS games_24h,
                 (SELECT COUNT(*) FROM support_tickets WHERE status = 'open') AS support_open,
                 (SELECT COUNT(*) FROM reports WHERE status = 'open') AS reports_open"""
        )
        from app.core import analysis
        queue = await analysis.queue_stats(conn)
        from app.core import backup
        bk = await backup.status(conn)
    finally:
        await db_release(conn)
    return {"ok": True, **{k: int(row[k]) for k in row.keys()}, "analysis": queue, "backup": bk}


async def find_players(q: str = "", limit: int = 20) -> dict:
    q = (q or "").strip()
    conn = await db_connect()
    try:
        if q:
            rows = await conn.fetch(
                f"SELECT {_PLAYER_COLS} FROM users WHERE tg_id = $1 OR username ILIKE $2 ORDER BY elo DESC LIMIT $3",
                q, f"%{q}%", limit)
        else:
            rows = await conn.fetch(f"SELECT {_PLAYER_COLS} FROM users ORDER BY elo DESC LIMIT $1", limit)
    finally:
        await db_release(conn)
    return {"ok": True, "items": await _with_badges([_player(r) for r in rows])}


async def banned_players(q: str = "", limit: int = 50) -> dict:
    q = (q or "").strip()
    conn = await db_connect()
    try:
        rows = await conn.fetch(
            f"""SELECT {_PLAYER_COLS} FROM users
                WHERE is_banned = 1 AND ($1 = '' OR tg_id = $1 OR username ILIKE $2)
                ORDER BY suspicion_score DESC, tg_id LIMIT $3""",
            q, f"%{q}%", limit)
    finally:
        await db_release(conn)
    return {"ok": True, "items": await _with_badges([_player(r) for r in rows])}


async def suspicious_players(limit: int = 20) -> dict:
    conn = await db_connect()
    try:
        rows = await conn.fetch(
            f"""SELECT {_PLAYER_COLS} FROM users
                WHERE is_banned = 0 AND suspicion_score > 0
                ORDER BY suspicion_score DESC LIMIT $1""", limit)
    finally:
        await db_release(conn)
    return {"ok": True, "items": await _with_badges([_player(r) for r in rows])}


# ---------------------------------------------------------------- досье

async def player_dossier(tg_id) -> dict:
    uid = _norm(tg_id)
    if not uid:
        return {"ok": False, "error": "bad_id"}
    conn = await db_connect()
    try:
        r = await conn.fetchrow(f"SELECT {_PLAYER_COLS} FROM users WHERE tg_id = $1", uid)
        if not r:
            return {"ok": False, "error": "not_found"}
        stats = await conn.fetchrow(
            """SELECT
                 COUNT(*) FILTER (WHERE result IN ('white','black','draw')) AS games,
                 COUNT(*) FILTER (WHERE (result = 'white' AND white_tg_id = $1) OR (result = 'black' AND black_tg_id = $1)) AS wins,
                 COUNT(*) FILTER (WHERE result = 'draw') AS draws
               FROM games
               WHERE (white_tg_id = $1 OR black_tg_id = $1) AND COALESCE(is_bot_game, FALSE) = FALSE""", uid)
        cpl = await conn.fetchrow(
            """SELECT AVG(c) AS avg_cpl, COUNT(*) AS n FROM (
                 SELECT a.white_cpl AS c FROM games g JOIN analysis_queue a ON a.match_id = g.match_id
                   WHERE g.white_tg_id = $1 AND a.status = 'done' AND a.white_cpl IS NOT NULL
                 UNION ALL
                 SELECT a.black_cpl FROM games g JOIN analysis_queue a ON a.match_id = g.match_id
                   WHERE g.black_tg_id = $1 AND a.status = 'done' AND a.black_cpl IS NOT NULL) t""", uid)
        games = await conn.fetch(
            """SELECT g.match_id, g.result, g.white_tg_id, g.black_tg_id, g.stake_cents, g.base_sec, g.inc_sec,
                      g.ts_start, COALESCE(g.is_bot_game, FALSE) AS is_bot,
                      CASE WHEN g.white_tg_id = $1 THEN g.black_tg_id ELSE g.white_tg_id END AS opp_id,
                      u.username AS opp_name, a.status AS analysis,
                      CASE WHEN g.white_tg_id = $1 THEN a.white_cpl ELSE a.black_cpl END AS cpl
               FROM games g
               LEFT JOIN users u ON u.tg_id = CASE WHEN g.white_tg_id = $1 THEN g.black_tg_id ELSE g.white_tg_id END
               LEFT JOIN analysis_queue a ON a.match_id = g.match_id
               WHERE g.white_tg_id = $1 OR g.black_tg_id = $1
               ORDER BY g.ts_start DESC NULLS LAST LIMIT 10""", uid)
        txs = await conn.fetch(
            """SELECT id, kind, amount_cents, status, comment, created_at FROM wallet_tx
               WHERE tg_id = $1 ORDER BY created_at DESC LIMIT 10""", uid)
    finally:
        await db_release(conn)

    conn = await db_connect()
    try:
        events = await conn.fetch(
            """SELECT match_id, level, points, decay, score_after, details, created_at FROM anticheat_events
               WHERE tg_id = $1 ORDER BY created_at DESC LIMIT 10""", uid)
        rep = await conn.fetchrow(
            """SELECT COUNT(*) AS against, COUNT(*) FILTER (WHERE status = 'open') AS open,
                      COUNT(*) FILTER (WHERE status = 'confirmed') AS confirmed
               FROM reports WHERE accused_tg_id = $1""", uid)
    finally:
        await db_release(conn)
    try:
        from app.core.ml_anticheat import detector
        ml = await detector.assess(uid)
    except Exception as e:
        print(f"[Admin] ML-оценка {uid} не удалась: {e}")
        ml = {"available": False, "reason": "ошибка оценки"}
    try:
        from app.core import verdict
        card = await verdict.player_verdict(uid, ml)
    except Exception as e:
        print(f"[Admin] Карточка проверки {uid} не собрана: {e}")
        card = None

    def outcome(g):
        if g["result"] in (None, "", "aborted"):
            return g["result"] or "live"
        if g["result"] == "draw":
            return "draw"
        mine = "white" if g["white_tg_id"] == uid else "black"
        return "win" if g["result"] == mine else "loss"

    n = int(stats["games"] or 0)
    wins = int(stats["wins"] or 0)
    draws = int(stats["draws"] or 0)
    conn = await db_connect()
    try:
        from app.core import links as links_mod
        linked = await links_mod.linked(conn, uid)
        banned_link = await links_mod.banned_link(conn, uid)
        cleared = bool(await conn.fetchval("SELECT links_cleared FROM users WHERE tg_id = $1", uid))
    except Exception as e:
        print(f"[Admin] Связи {uid}: {e}")
        linked, banned_link, cleared = [], None, False
    finally:
        await db_release(conn)
    return {
        "links": {"items": linked, "banned_link": banned_link, "cleared": cleared},
        "ok": True, "player": (await _with_badges([_player(r)]))[0],
        "stats": {"games": n, "wins": wins, "draws": draws, "losses": n - wins - draws,
                  "avg_cpl": round(float(cpl["avg_cpl"]), 1) if cpl["avg_cpl"] is not None else None,
                  "analyzed": int(cpl["n"] or 0)},
        "games": [{
            "match_id": g["match_id"], "outcome": outcome(g), "is_bot": bool(g["is_bot"]),
            "opponent": "Stockfish" if g["is_bot"] else (g["opp_name"] or (g["opp_id"] or "—")),
            "stake_cents": int(g["stake_cents"] or 0), "tc": f"{(g['base_sec'] or 0) // 60}+{g['inc_sec'] or 0}",
            "at": _iso(g["ts_start"]), "analysis": g["analysis"],
            "cpl": round(float(g["cpl"]), 1) if g["cpl"] is not None else None,
        } for g in games],
        "reports": {k: int(rep[k] or 0) for k in ("against", "open", "confirmed")},
        "trust": await _trust(uid),
        "anticheat": [_event(e) for e in events],
        "ml": ml,
        "verdict": card,
        "tx": [{"id": t["id"], "kind": t["kind"], "amount_cents": int(t["amount_cents"]), "status": t["status"],
                "comment": t["comment"], "at": _iso(t["created_at"])} for t in txs],
    }


async def _trust(uid):
    try:
        from app.core import trust
        st = await trust.status(uid)
        return {k: st.get(k) for k in ("tier", "tier_name", "badge", "phone_verified", "withdrawable_cents", "wager_left_cents", "checklist")}
    except Exception as e:
        print(f"[Admin] trust {uid}: {e}")
        return None


def _event(e) -> dict:
    import json
    d = e["details"]
    d = json.loads(d) if isinstance(d, str) else (d or {})
    return {"match_id": e["match_id"], "level": e["level"], "points": int(e["points"] or 0),
            "decay": int(e["decay"] or 0), "score_after": int(e["score_after"] or 0),
            "reasons": d.get("reasons", []), "metrics": d.get("metrics", {}), "at": _iso(e["created_at"])}


# ---------------------------------------------------------------- действия над игроком

async def clear_suspicion(tg_id) -> dict:
    """Обнулить счётчик подозрений (админ проверил игрока и считает его честным)."""
    uid = _norm(tg_id)
    if not uid:
        return {"ok": False, "error": "bad_id"}
    conn = await db_connect()
    try:
        res = await conn.execute("UPDATE users SET suspicion_score = 0 WHERE tg_id = $1", uid)
    finally:
        await db_release(conn)
    return {"ok": True} if res.endswith(" 1") else {"ok": False, "error": "user_not_found"}


async def set_player_elo(tg_id, elo) -> dict:
    uid = _norm(tg_id)
    if not uid:
        return {"ok": False, "error": "bad_id"}
    try:
        elo = int(elo)
    except (TypeError, ValueError):
        return {"ok": False, "error": "bad_elo"}
    if not ELO_MIN <= elo <= ELO_MAX:
        return {"ok": False, "error": "bad_elo"}
    conn = await db_connect()
    try:
        exists = await conn.fetchval("SELECT 1 FROM users WHERE tg_id = $1", uid)
    finally:
        await db_release(conn)
    if not exists:
        return {"ok": False, "error": "not_found"}
    await set_rating(uid, elo)
    return {"ok": True, "elo": elo}


async def set_ban(tg_id, banned: bool) -> dict:
    """Бан навсегда или полная разблокировка со сбросом счётчиков (как /ban и /unban)."""
    uid = _norm(tg_id)
    if not uid:
        return {"ok": False, "error": "bad_id"}
    conn = await db_connect()
    try:
        if banned:
            res = await conn.execute("UPDATE users SET is_banned = 1 WHERE tg_id = $1", uid)
        else:
            res = await conn.execute(
                "UPDATE users SET is_banned = 0, suspicion_score = 0, temp_ban_count = 0, temp_banned_until = NULL, "
                "ban_reason = NULL, banned_at = NULL WHERE tg_id = $1", uid)
    finally:
        await db_release(conn)
    if not res.endswith(" 1"):
        return {"ok": False, "error": "not_found"}
    return {"ok": True, "banned": banned}


async def adjust_balance(tg_id, cents, comment: str = "", admin_id: str = "") -> dict:
    """Зачислить (cents > 0) или списать (cents < 0) с доступного баланса игрока."""
    uid = _norm(tg_id)
    if not uid:
        return {"ok": False, "error": "bad_id"}
    try:
        cents = int(cents)
    except (TypeError, ValueError):
        return {"ok": False, "error": "bad_amount"}
    if cents == 0 or abs(cents) > MAX_ADJUST_CENTS:
        return {"ok": False, "error": "bad_amount"}
    note = (comment or "").strip()[:120]
    kind = "admin_credit" if cents > 0 else "admin_debit"
    try:
        txid = await wallet_adjust(uid, cents, kind, comment=f"admin:{admin_id} {note}".strip())
    except RuntimeError as e:
        return {"ok": False, "error": str(e)}  # user_not_found / insufficient_funds
    if cents > 0:
        await _notify(uid, f"💳 Администратор зачислил на ваш баланс {_to_usd(cents)}." + (f"\n{note}" if note else ""))
    else:
        await _notify(uid, f"💳 Администратор списал с вашего баланса {_to_usd(-cents)}." + (f"\n{note}" if note else ""))
    return {"ok": True, "txid": txid, "cents": cents}


async def re_analyze(match_id: str) -> dict:
    mid = (match_id or "").strip()
    if not mid:
        return {"ok": False, "error": "bad_match"}
    conn = await db_connect()
    try:
        res = await conn.execute("UPDATE analysis_queue SET status = 'pending' WHERE match_id = $1", mid)
    finally:
        await db_release(conn)
    if not res.endswith(" 1"):
        return {"ok": False, "error": "not_in_queue"}
    return {"ok": True, "match_id": mid}


# ---------------------------------------------------------------- заявки кошелька

async def pending_wallet(limit: int = 50) -> dict:
    conn = await db_connect()
    try:
        rows = await conn.fetch(
            """SELECT t.id, t.tg_id, t.kind, t.amount_cents, t.created_at, t.status, t.provider, t.meta, u.username, u.balance_cents
               FROM wallet_tx t LEFT JOIN users u ON u.tg_id = t.tg_id
               WHERE t.kind IN ('deposit','withdraw') AND (
                     (t.status = 'pending' AND COALESCE(t.provider, '') = '')                 -- ручные заявки
                  OR (t.kind = 'withdraw' AND t.provider IS NOT NULL AND t.status IN ('pending', 'processing')))  -- выводы на проверке
               ORDER BY t.created_at ASC LIMIT $1""", limit)
    finally:
        await db_release(conn)
    return {"ok": True, "items": [{
        "id": r["id"], "user_id": r["tg_id"], "name": r["username"] or f"ID {r['tg_id']}", "kind": r["kind"],
        "amount_cents": int(r["amount_cents"]), "at": _iso(r["created_at"]),
        "balance_cents": int(r["balance_cents"] or 0), "provider": r["provider"], "status": r["status"],
        "error": (json.loads(r["meta"]) if isinstance(r["meta"], str) else (r["meta"] or {})).get("error"),
    } for r in rows]}


async def resolve_wallet_tx(txid: str, approve: bool) -> dict:
    """
    Пополнение: одобрить — зачислить на баланс; отклонить — просто закрыть заявку.
    Вывод (сумма заморожена при заявке): одобрить — выплачено, заморозка снимается;
    отклонить — сумма возвращается из замороженных на баланс.
    Вывод через Crypto Pay: одобрить — перевести в @CryptoBot (повтор безопасен), отклонить — вернуть на баланс.
    """
    from app.core import cryptopay
    conn = await db_connect()
    try:
        prov = await conn.fetchrow("SELECT provider, kind, tg_id, amount_cents, status FROM wallet_tx WHERE id = $1", txid)
    finally:
        await db_release(conn)
    if prov and prov["provider"] == cryptopay.PROVIDER and prov["kind"] == "withdraw":
        if prov["status"] not in ("pending", "processing"):
            return {"ok": False, "error": "not_pending", "current": prov["status"]}
        if approve:
            if not cryptopay.enabled():
                return {"ok": False, "error": "payment_unavailable"}
            st = await cryptopay.payout(txid, retry=True)
            if st == "in_progress":
                return {"ok": False, "error": "in_progress"}
            if st != "completed":
                return {"ok": False, "error": "payout_failed", "status": st}
        else:
            try:
                if not await cryptopay.reject_withdraw(txid):
                    return {"ok": False, "error": "not_pending"}
            except cryptopay.CryptoPayError as e:
                # перевод уже прошёл — отклонять нельзя; или Crypto Pay не ответил — проверить нельзя
                return {"ok": False, "error": {"ALREADY_PAID": "already_paid", "IN_PROGRESS": "in_progress"}.get(e.name, "cannot_verify")}
        return {"ok": True, "kind": "withdraw", "user_id": prov["tg_id"], "cents": int(prov["amount_cents"]),
                "status": "completed" if approve else "rejected"}
    conn = await db_connect()
    try:
        async with conn.transaction():
            t = await conn.fetchrow(
                "SELECT tg_id, kind, amount_cents, status FROM wallet_tx WHERE id = $1 FOR UPDATE", txid)
            if not t or t["kind"] not in ("deposit", "withdraw"):
                return {"ok": False, "error": "not_found"}
            if t["status"] != "pending":
                return {"ok": False, "error": "not_pending", "current": t["status"]}
            uid, cents, kind = t["tg_id"], int(t["amount_cents"]), t["kind"]
            u = await conn.fetchrow("SELECT balance_cents, locked_cents FROM users WHERE tg_id = $1 FOR UPDATE", uid)
            if not u:
                return {"ok": False, "error": "user_not_found"}
            if kind == "deposit" and approve:
                await conn.execute("UPDATE users SET balance_cents = balance_cents + $1 WHERE tg_id = $2", cents, uid)
                from app.core import trust
                await trust.add_deposit(conn, uid, cents)
            elif kind == "withdraw":
                locked = int(u["locked_cents"])
                if locked < cents:
                    print(f"[Admin] Вывод {txid}: заморожено {locked}, заявка {cents}")
                new_locked = max(0, locked - cents)
                if approve:
                    await conn.execute("UPDATE users SET locked_cents = $1 WHERE tg_id = $2", new_locked, uid)
                else:
                    await conn.execute("UPDATE users SET locked_cents = $1, balance_cents = balance_cents + $2 WHERE tg_id = $3",
                                       new_locked, cents, uid)
                    await conn.execute(
                        """INSERT INTO wallet_tx(id, tg_id, kind, amount_cents, status, comment)
                           VALUES($1, $2, 'stake_release', $3, 'completed', 'withdraw_rejected')""",
                        uuid.uuid4().hex, uid, cents)
            status = "approved" if approve else "rejected"
            await conn.execute("UPDATE wallet_tx SET status = $1 WHERE id = $2", status, txid)
    finally:
        await db_release(conn)

    if kind == "deposit":
        await _notify(uid, f"💳 Пополнение {_to_usd(cents)} одобрено и зачислено." if approve else
                      f"⛔️ Запрос на пополнение {_to_usd(cents)} отклонён.\n\nОбратитесь к администратору для уточнения.")
    else:
        await _notify(uid, f"🏧 Вывод {_to_usd(cents)} выполнен." if approve else
                      f"⛔️ Вывод {_to_usd(cents)} отклонён, сумма вернулась на баланс.")
    return {"ok": True, "kind": kind, "user_id": uid, "cents": cents, "status": status}
