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
                # ❗️ ВАЖНО: Это критическая ошибка, которой не должно быть
                print(f"!!! [WALLET CRITICAL] locked_underflow для {tg_id} в матче {match_id}. Locked: {locked}, Need: {amount_cents}")
                # Мы все равно возвращаем деньги, чтобы не злить игрока, но сообщаем об ошибке
                locked = 0 
            else:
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