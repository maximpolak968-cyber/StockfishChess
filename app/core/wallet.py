from app.core.database import db_release
import uuid
# ❗️ ИЗМЕНЕНИЕ: Импортируем наш асинхронный db_connect
from app.core.database import db_connect 

def _to_usd(cents:int)->str:
    """(Без изменений) Конвертирует центы в строку $0.00"""
    return f"${cents/100:.2f}"

async def get_balance(tg_id:str)->(int,int):
    """❗️ ИЗМЕНЕНИЕ: Асинхронно Возвращает (balance_cents, locked_cents) для пользователя."""
    conn = await db_connect()
    row = None
    try:
        row = await conn.fetchrow("SELECT balance_cents, locked_cents FROM users WHERE tg_id=$1", tg_id)
    except Exception as e:
        print(f"[WALLET] Ошибка get_balance: {e}")
    finally:
        # ❗️ ИЗМЕНЕНИЕ: .close() возвращает соединение в пул
        await db_release(conn)

    if not row: return 0,0
    return int(row['balance_cents']), int(row['locked_cents'])

async def wallet_adjust(tg_id:str, delta_cents:int, kind:str, comment:str="", match_id:str=None):
    """❗️ ИЗМЕНЕНИЕ: Асинхронно изменяет баланс (зачисление/списание) и создает транзакцию."""
    conn = await db_connect()
    txid = uuid.uuid4().hex

    # ❗️ ИЗМЕНЕНИЕ: Оборачиваем в транзакцию для атомарности
    try:
        async with conn.transaction():
            row = await conn.fetchrow("SELECT balance_cents FROM users WHERE tg_id=$1 FOR UPDATE", tg_id)
            if not row:
                raise RuntimeError("user_not_found")

            new_balance = int(row['balance_cents']) + delta_cents
            if new_balance < 0:
                raise RuntimeError("insufficient_funds")

            # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1, $2'
            await conn.execute("UPDATE users SET balance_cents=$1 WHERE tg_id=$2", new_balance, tg_id)

            # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$N'
            await conn.execute(
                """INSERT INTO wallet_tx(id,tg_id,kind,amount_cents,status,comment,match_id)
                   VALUES($1,$2,$3,$4,$5,$6,$7)""", 
                txid, tg_id, kind, abs(delta_cents), 'completed', comment, match_id
            )
    except Exception as e:
        # await db_release(conn) не нужен, 'async with' сам вернет соединение
        print(f"[WALLET] Ошибка wallet_adjust: {e}")
        # Передаем ошибку (insufficient_funds или user_not_found) дальше
        raise e 
    finally:
        await db_release(conn) # ❗️ ИЗМЕНЕНИЕ: Всегда возвращаем соединение

    return txid

async def wallet_lock(tg_id:str, amount_cents:int, match_id:str, comment:str="stake_lock"):
    """❗️ ИЗМЕНЕНИЕ: Асинхронно переводит деньги с 'balance' на 'locked'."""
    if amount_cents<=0: return None
    
    # ✅ НОВОЕ: Валидация максимальной ставки
    MAX_STAKE_CENTS = 1000000  # $10,000 максимум
    if amount_cents > MAX_STAKE_CENTS:
        raise ValueError(f"Ставка слишком высока: {amount_cents} центов (макс: {MAX_STAKE_CENTS})")
    
    # ✅ ЗАЩИТА: Проверка дублирования блокировки для одного матча
    conn = await db_connect()
    try:
        existing_lock = await conn.fetchval(
            "SELECT id FROM wallet_tx WHERE tg_id=$1 AND match_id=$2 AND kind='stake_lock' AND status='completed' LIMIT 1",
            tg_id, match_id
        )
        if existing_lock:
            print(f"[WALLET SECURITY] Попытка двойной блокировки для {tg_id} в матче {match_id}")
            raise RuntimeError("stake_already_locked")
    finally:
        await db_release(conn)
    
    conn = await db_connect()
    txid = uuid.uuid4().hex

    # ❗️ ИЗМЕНЕНИЕ: Оборачиваем в транзакцию для атомарности
    try:
        async with conn.transaction():
            row = await conn.fetchrow("SELECT balance_cents, locked_cents FROM users WHERE tg_id=$1 FOR UPDATE NOWAIT", tg_id)
            if not row: 
                raise RuntimeError("user_not_found")

            bal=int(row['balance_cents']); locked=int(row['locked_cents'])
            if bal<amount_cents: 
                raise RuntimeError("insufficient_funds")

            bal-=amount_cents; locked+=amount_cents
            await conn.execute("UPDATE users SET balance_cents=$1, locked_cents=$2 WHERE tg_id=$3", bal, locked, tg_id)

            await conn.execute(
                """INSERT INTO wallet_tx(id,tg_id,kind,amount_cents,status,match_id,comment)
                   VALUES($1,$2,$3,$4,$5,$6,$7)""", 
                txid, tg_id, 'stake_lock', amount_cents, 'completed', match_id, comment
            )
    except Exception as e:
        print(f"[WALLET] Ошибка wallet_lock: {e}")
        raise e
    finally:
        await db_release(conn)

    return txid

async def wallet_locked_deduct(tg_id:str, amount_cents:int, match_id:str, comment:str="stake_loss"):
    """
    ✅ НОВОЕ: Вычитает деньги напрямую из locked_cents (для проигравшего в игре).
    Не переводит на balance, а просто уменьшает locked_cents.
    """
    if amount_cents <= 0:
        return None

    conn = await db_connect()
    txid = uuid.uuid4().hex


    try:
        async with conn.transaction():
            row = await conn.fetchrow("SELECT balance_cents, locked_cents FROM users WHERE tg_id=$1 FOR UPDATE", tg_id)
            if not row:
                raise RuntimeError("user_not_found")

            locked = int(row['locked_cents'])
            if locked < amount_cents:
                error_msg = f"Недостаточно заблокированных средств. Locked: {locked}, Need: {amount_cents}"
                print(f"!!! [WALLET CRITICAL] {error_msg} для {tg_id} в матче {match_id}")
                raise RuntimeError(error_msg)
            locked -= amount_cents

            await conn.execute("UPDATE users SET locked_cents=$1 WHERE tg_id=$2", locked, tg_id)

            await conn.execute(
                """INSERT INTO wallet_tx(id,tg_id,kind,amount_cents,status,match_id,comment)
                   VALUES($1,$2,$3,$4,$5,$6,$7)""",
                txid, tg_id, 'stake_loss', amount_cents, 'completed', match_id, comment
            )
    except Exception as e:
        print(f"[WALLET] Ошибка wallet_locked_deduct: {e}")
        raise e
    finally:
        await db_release(conn)

    return txid

async def wallet_unlock(tg_id:str, amount_cents:int, match_id:str, comment:str="stake_release"):
    """❗️ ИЗМЕНЕНИЕ: Асинхронно возвращает деньги с 'locked' на 'balance'."""
    if amount_cents<=0: return None
    conn = await db_connect()
    txid = uuid.uuid4().hex


    # ❗️ ИЗМЕНЕНИЕ: Оборачиваем в транзакцию для атомарности
    try:
        async with conn.transaction():
            row = await conn.fetchrow("SELECT balance_cents, locked_cents FROM users WHERE tg_id=$1 FOR UPDATE", tg_id)
            if not row: 
                raise RuntimeError("user_not_found")

            bal=int(row['balance_cents']); locked=int(row['locked_cents'])
            if locked<amount_cents:
                # Заморожено меньше, чем возвращаем: деньги из воздуха не создаём
                print(f"!!! [WALLET CRITICAL] locked_underflow для {tg_id} в матче {match_id}. Locked: {locked}, Need: {amount_cents}")
                raise RuntimeError("locked_underflow")
            locked -= amount_cents

            bal += amount_cents
            await conn.execute("UPDATE users SET balance_cents=$1, locked_cents=$2 WHERE tg_id=$3", bal, locked, tg_id)

            await conn.execute(
                """INSERT INTO wallet_tx(id,tg_id,kind,amount_cents,status,match_id,comment)
                   VALUES($1,$2,$3,$4,$5,$6,$7)""", 
                txid, tg_id, 'stake_release', amount_cents, 'completed', match_id, comment
            )
    except Exception as e:
        print(f"[WALLET] Ошибка wallet_unlock: {e}")
        raise e
    finally:
        await db_release(conn)

    return txid

async def create_tx(tg_id:str, kind:str, amount_cents:int, status:str='pending', match_id:str=None, comment:str=""):
    """❗️ ИЗМЕНЕНИЕ: Асинхронно создает новую 'pending' транзакцию (для депозита/вывода)."""
    txid = uuid.uuid4().hex
    conn = await db_connect()

    try:
        # ❗️ SQL ИЗМЕНЕНИЕ: tg_id должен быть int
        await conn.execute(
            """INSERT INTO wallet_tx(id,tg_id,kind,amount_cents,status,match_id,comment)
               VALUES($1,$2,$3,$4,$5,$6,$7)""", 
            txid, tg_id, kind, amount_cents, status, match_id, comment
        )
    except Exception as e:
        print(f"[WALLET] Ошибка create_tx: {e}")
    finally:
        await db_release(conn)

    return txid

async def settle_match(match_id: str, white: str, black: str, result: str, stake: int, fee: int) -> bool:
    """Расчёт ставок партии одной транзакцией: всё или ничего, и только один раз (games.settled).
    Победа: победителю — своя ставка, выигрыш (банк − комиссия − своя ставка) — на проверку (escrow),
    ставка проигравшего списывается, комиссия — в house_ledger. Ничья: обоим — их ставки.
    Возвращает True, если рассчитали сейчас."""
    from app.core import escrow, trust
    conn = await db_connect()
    try:
        async with conn.transaction():
            g = await conn.fetchrow("SELECT settled FROM games WHERE match_id = $1 FOR UPDATE", match_id)
            if not g or int(g["settled"] or 0):
                return False
            users = {r["tg_id"]: r for r in await conn.fetch(
                "SELECT tg_id, locked_cents FROM users WHERE tg_id = ANY($1::text[]) ORDER BY tg_id FOR UPDATE", [white, black])}
            for uid in (white, black):
                if uid not in users or int(users[uid]["locked_cents"]) < stake:
                    raise RuntimeError(f"locked_underflow:{uid}")

            async def tx(uid, kind, cents, comment):
                await conn.execute(
                    "INSERT INTO wallet_tx (id, tg_id, kind, amount_cents, status, match_id, comment) VALUES ($1, $2, $3, $4, 'completed', $5, $6)",
                    uuid.uuid4().hex, uid, kind, cents, match_id, comment)

            if result in ("white", "black"):
                win, lose = (white, black) if result == "white" else (black, white)
                await conn.execute("UPDATE users SET locked_cents = locked_cents - $1, balance_cents = balance_cents + $1 WHERE tg_id = $2", stake, win)
                await tx(win, "stake_release", stake, "stake_release_winner")
                await conn.execute("UPDATE users SET locked_cents = locked_cents - $1 WHERE tg_id = $2", stake, lose)
                await tx(lose, "stake_loss", stake, f"loss {match_id}")
                await escrow.hold_in(conn, match_id, win, lose, stake, stake - fee)
                await escrow.ledger(conn, "game_fee", fee, match_id)
            else:
                for uid in (white, black):
                    await conn.execute("UPDATE users SET locked_cents = locked_cents - $1, balance_cents = balance_cents + $1 WHERE tg_id = $2", stake, uid)
                    await tx(uid, "stake_release", stake, "stake_release_draw")
            await conn.execute("UPDATE games SET settled = 1 WHERE match_id = $1", match_id)
            await trust.add_wagered(conn, [white, black], stake)
    finally:
        await db_release(conn)
    return True
