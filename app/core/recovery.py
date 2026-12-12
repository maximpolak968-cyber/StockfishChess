"""
Брошенные партии на деньги: возврат замороженных ставок.

Партия может остаться без хозяина: сервер перезапустился (обновление на Render, сбой), а игроки так и не вернулись.
Тогда никто не запустит её таймер, и ставки остались бы замороженными навсегда.

Раз в RECOVERY_EVERY_SEC проверяем партии на деньги без результата, у которых есть заблокированные ставки:
• партия сейчас идёт в памяти сервера — не трогаем (её ведут обычные таймеры);
• иначе, если в ней ничего не происходило STALE_MIN минут (считая и время после запуска сервера), —
  отменяем: каждому игроку возвращается то, что ещё заморожено по этой партии, результат — aborted.
"""
import asyncio
import json
import os
import time
import uuid

from app.core.database import db_connect, db_release

STALE_MIN = float(os.getenv("RECOVERY_STALE_MIN", "10"))
RECOVERY_EVERY_SEC = int(os.getenv("RECOVERY_EVERY_SEC", "120"))


async def sweep(now: float = None) -> list:
    from app.core.game_store import SERVER_STARTED_AT
    from app.handlers.web_handlers import ACTIVE_MATCHES_IN_MEMORY
    now = now or time.time()
    conn = await db_connect()
    try:
        rows = await conn.fetch(
            """SELECT g.match_id, g.white_tg_id, g.black_tg_id, g.stake_cents, g.live_state,
                      EXTRACT(EPOCH FROM g.ts_start) AS started
               FROM games g
               WHERE g.result IS NULL AND g.stake_cents > 0 AND g.tournament_id IS NULL
                 AND EXISTS (SELECT 1 FROM wallet_tx t WHERE t.match_id = g.match_id AND t.kind = 'stake_lock' AND t.status = 'completed')""")
    finally:
        await db_release(conn)
    done = []
    for g in rows:
        m = ACTIVE_MATCHES_IN_MEMORY.get(g["match_id"])
        if m is not None and not m.ended:
            continue
        st = g["live_state"]
        st = json.loads(st) if isinstance(st, str) else (dict(st) if st else {})
        last = max(float(st.get("last_move_ts") or 0), float(g["started"] or 0), SERVER_STARTED_AT)
        if now - last < STALE_MIN * 60:
            continue
        if await abandon(g["match_id"]):
            done.append(g["match_id"])
    return done


async def abandon(match_id: str) -> bool:
    """Отменяет партию и возвращает каждому игроку то, что по ней ещё заморожено. Один раз."""
    conn = await db_connect()
    try:
        async with conn.transaction():
            g = await conn.fetchrow("SELECT result, settled, white_tg_id, black_tg_id FROM games WHERE match_id = $1 FOR UPDATE", match_id)
            if not g or g["result"] is not None or int(g["settled"] or 0):
                return False
            back = {}
            for r in await conn.fetch(
                    """SELECT tg_id, SUM(CASE WHEN kind = 'stake_lock' THEN amount_cents ELSE -amount_cents END) AS left
                       FROM wallet_tx WHERE match_id = $1 AND status = 'completed' AND kind IN ('stake_lock', 'stake_release', 'stake_loss')
                       GROUP BY tg_id""", match_id):
                if int(r["left"] or 0) > 0:
                    back[r["tg_id"]] = int(r["left"])
            for uid, cents in sorted(back.items()):
                res = await conn.execute(
                    "UPDATE users SET locked_cents = locked_cents - $1, balance_cents = balance_cents + $1 WHERE tg_id = $2 AND locked_cents >= $1",
                    cents, uid)
                if not res.endswith(" 1"):
                    raise RuntimeError(f"locked_underflow:{uid}")
                await conn.execute(
                    "INSERT INTO wallet_tx (id, tg_id, kind, amount_cents, status, match_id, comment) VALUES ($1, $2, 'stake_release', $3, 'completed', $4, $5)",
                    uuid.uuid4().hex, uid, cents, match_id, "stake_release_abandoned")
            await conn.execute("UPDATE games SET result = 'aborted', settled = 1, ts_end = NOW(), live_state = NULL WHERE match_id = $1", match_id)
    except Exception as e:
        print(f"[Recovery] !!! Не удалось отменить брошенную партию {match_id}: {e}")
        return False
    finally:
        await db_release(conn)
    print(f"[Recovery] Брошенная партия {match_id} отменена, ставки возвращены: {back}")
    try:
        from app.core.game_store import delete_game_state
        await delete_game_state(match_id)
    except Exception:
        pass
    try:
        from app.instances import bot
        for uid, cents in back.items():
            await bot.send_message(int(uid), f"↩️ Партия {match_id} прервалась (сервер перезапускался), и в неё никто не вернулся. "
                                             f"Она отменена, ставка ${cents / 100:.2f} возвращена на баланс.")
    except Exception as e:
        print(f"[Recovery] Уведомление: {e}")
    return True


async def loop():
    await asyncio.sleep(30)
    while True:
        try:
            await sweep()
        except Exception as e:
            print(f"[Recovery] Ошибка проверки брошенных партий: {e}")
        await asyncio.sleep(RECOVERY_EVERY_SEC)
