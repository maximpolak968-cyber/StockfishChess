# ❌ ФАЙЛ УДАЛЕН - дублирует логику database.py
# Если нужен - используйте database.py
from datetime import datetime
from typing import Optional, Dict, Any

# ----------------------
# SQL для создания схемы
# ----------------------

CREATE_USERS = """
CREATE TABLE IF NOT EXISTS users (
    tg_id           BIGINT PRIMARY KEY,
    username        TEXT,
    elo             INTEGER NOT NULL DEFAULT 1200,
    balance_cents   BIGINT NOT NULL DEFAULT 0,
    locked_cents    BIGINT NOT NULL DEFAULT 0,
    games_played    INTEGER NOT NULL DEFAULT 0,
    games_won       INTEGER NOT NULL DEFAULT 0,
    games_lost      INTEGER NOT NULL DEFAULT 0,
    games_drawn     INTEGER NOT NULL DEFAULT 0,
    created_at      TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
);
"""

CREATE_GAMES = """
CREATE TABLE IF NOT EXISTS games (
    game_id         UUID PRIMARY KEY,
    white_tg_id     BIGINT NOT NULL REFERENCES users(tg_id),
    black_tg_id     BIGINT NOT NULL REFERENCES users(tg_id),
    stake_cents     BIGINT NOT NULL DEFAULT 0,
    base_time       INTEGER NOT NULL,
    increment       INTEGER NOT NULL,
    result          TEXT,
    pgn             TEXT,
    fen             TEXT,
    created_at      TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
    settled         BOOLEAN NOT NULL DEFAULT FALSE,
    white_token     TEXT,
    black_token     TEXT,
    total_blur_sec_w INTEGER NOT NULL DEFAULT 0,
    total_blur_sec_b INTEGER NOT NULL DEFAULT 0
);
"""

CREATE_WALLET_TX = """
CREATE TABLE IF NOT EXISTS wallet_tx (
    id              BIGSERIAL PRIMARY KEY,
    tg_id           BIGINT NOT NULL REFERENCES users(tg_id),
    change_cents    BIGINT NOT NULL,
    kind            TEXT NOT NULL,
    comment         TEXT,
    created_at      TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
);
"""

# -----------------------
# Функция инициализации
# -----------------------

async def init_db(pool: asyncpg.Pool):
    """
    Создаёт все необходимые таблицы, если их нет,
    и выполняет миграции (ALTER TABLE ... ADD COLUMN IF NOT EXISTS).
    """
    async with pool.acquire() as conn:
        # создаём базовые таблицы
        await conn.execute(CREATE_USERS)
        await conn.execute(CREATE_GAMES)
        await conn.execute(CREATE_WALLET_TX)

        # таблица для очереди анализа в Stockfish
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS analysis_queue (
                id                BIGSERIAL PRIMARY KEY,
                game_id           UUID NOT NULL,
                tg_id             BIGINT NOT NULL,
                position_fen      TEXT NOT NULL,
                requested_at      TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
                processed         BOOLEAN NOT NULL DEFAULT FALSE,
                result_json       JSONB,
                processed_at      TIMESTAMP WITH TIME ZONE
            );
            """
        )
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_analysis_queue_unprocessed ON analysis_queue(processed) WHERE processed = FALSE;"
        )

        # миграции для таблицы games
        # (пример — если раньше не было этих колонок)
        await conn.execute("ALTER TABLE games ADD COLUMN IF NOT EXISTS settled BOOLEAN NOT NULL DEFAULT FALSE;")
        await conn.execute("ALTER TABLE games ADD COLUMN IF NOT EXISTS white_token TEXT;")
        await conn.execute("ALTER TABLE games ADD COLUMN IF NOT EXISTS black_token TEXT;")
        await conn.execute("ALTER TABLE games ADD COLUMN IF NOT EXISTS total_blur_sec_w INTEGER NOT NULL DEFAULT 0;")
        await conn.execute("ALTER TABLE games ADD COLUMN IF NOT EXISTS total_blur_sec_b INTEGER NOT NULL DEFAULT 0;")

        print("[DB Migration] Все таблицы созданы/мигрированы.")

# ---------------------------------
# Утилиты работы с пользователем и кошельком
# ---------------------------------

async def get_or_create_user(pool: asyncpg.Pool, tg_id: int, username: Optional[str] = None) -> Dict[str, Any]:
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM users WHERE tg_id = $1;", tg_id)
        if row:
            return dict(row)
        # создаём нового пользователя
        record = await conn.fetchrow(
            "INSERT INTO users (tg_id, username) VALUES ($1, $2) RETURNING *;",
            tg_id, username
        )
        return dict(record)

async def wallet_lock(pool: asyncpg.Pool, tg_id: int, cents: int) -> bool:
    """
    Премещает с баланса в locked, если достаточно средств.
    Возвращает True, если список успешно заблокированы.
    """
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow("SELECT balance_cents, locked_cents FROM users WHERE tg_id = $1 FOR UPDATE;", tg_id)
            if not row or row["balance_cents"] < cents:
                return False
            new_balance = row["balance_cents"] - cents
            new_locked = row["locked_cents"] + cents
            await conn.execute(
                "UPDATE users SET balance_cents = $1, locked_cents = $2 WHERE tg_id = $3;",
                new_balance, new_locked, tg_id
            )
            return True

async def wallet_unlock(pool: asyncpg.Pool, tg_id: int, cents: int) -> None:
    """
    Возвращает заблокированные средства обратно на баланс.
    """
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "UPDATE users SET balance_cents = balance_cents + $1, locked_cents = locked_cents - $1 WHERE tg_id = $2;",
                cents, tg_id
            )

async def wallet_locked_deduct(pool: asyncpg.Pool, tg_id: int, cents: int) -> None:
    """
    Списывает заблокированные средства (после завершения игры).
    """
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "UPDATE users SET locked_cents = locked_cents - $1 WHERE tg_id = $2;",
                cents, tg_id
            )

async def wallet_add(pool: asyncpg.Pool, tg_id: int, cents: int, kind: str, comment: str) -> None:
    """
    Добавляет средства на баланс и записывает транзакцию.
    """
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "UPDATE users SET balance_cents = balance_cents + $1 WHERE tg_id = $2;",
                cents, tg_id
            )
            await conn.execute(
                "INSERT INTO wallet_tx (tg_id, change_cents, kind, comment) VALUES ($1, $2, $3, $4);",
                tg_id, cents, kind, comment
            )

# ---------------------------------
# Утилиты для записи игры
# ---------------------------------

async def record_game(
    pool: asyncpg.Pool,
    white_tg_id: int,
    black_tg_id: int,
    stake_cents: int,
    white_elo_before: int,
    black_elo_before: int,
    white_elo_after: int,
    black_elo_after: int,
    result: str,
    pgn: str,
    fen: str,
    settled: bool = True
) -> None:
    """
    Записывает завершённую игру в таблицу games.
    """
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE games
            SET result = $1,
                pgn = $2,
                fen = $3,
                settled = $4
            WHERE game_id = $5;
            """,
            result, pgn, fen, settled, pool  # <-- pool ошибочный, надо game_id
        )
        # корректируем статистику игроков
        await conn.execute(
            "UPDATE users SET games_played = games_played + 1 WHERE tg_id IN ($1, $2);",
            white_tg_id, black_tg_id
        )
        # учёт побед/поражений/ничьи
        if result == "white_wins":
            await conn.execute("UPDATE users SET games_won = games_won + 1 WHERE tg_id = $1;", white_tg_id)
            await conn.execute("UPDATE users SET games_lost = games_lost + 1 WHERE tg_id = $1;", black_tg_id)
        elif result == "black_wins":
            await conn.execute("UPDATE users SET games_lost = games_lost + 1 WHERE tg_id = $1;", white_tg_id)
            await conn.execute("UPDATE users SET games_won = games_won + 1 WHERE tg_id = $1;", black_tg_id)
        elif result == "draw":
            await conn.execute("UPDATE users SET games_drawn = games_drawn + 1 WHERE tg_id IN ($1, $2);",
                               white_tg_id, black_tg_id)
