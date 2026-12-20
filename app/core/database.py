import asyncpg # ❗️ НОВОЕ: Используем asyncpg
import math
import asyncio
from app.core.config import DATABASE_URL # ❗️ НОВОЕ: Импортируем DATABASE_URL

# ❗️ ИЗМЕНЕНИЕ: Кэш-функции перенесены сюда для удобства
from app.core.game_store import (
    get_cached_rating, set_cached_rating, delete_cached_rating
)

# ❗️ НОВОЕ: Создаем пул соединений
from typing import Optional, Union
_db_pool: Optional[asyncpg.Pool] = None

# !!! ВАЖНО: DEFAULT_ELO не определена в предоставленном коде, но используется в изменениях.
# Предполагается, что она должна быть определена где-то еще или должна быть добавлена.
# В данном случае, я добавлю ее как константу для корректной работы кода.
DEFAULT_ELO = 1000   # старт как на FACEIT — 4-й уровень

def normalize_tg_id(value: Union[str, int, None], allow_bot: bool = False) -> Optional[str]:
    """
    ✅ ОБНОВЛЕНО: Нормализует tg_id для использования в SQL запросах.

    Args:
        value: Значение tg_id (может быть строкой, числом или None)
        allow_bot: Разрешить специальное значение "BOT" (вернет None)

    Returns:
        str: Нормализованный tg_id (для PostgreSQL TEXT колонок)
        None: Если value пустое или "BOT" (при allow_bot=True)

    Raises:
        ValueError: Если значение невалидно
    """
    if value is None or value == "":
        return None

    # Специальный случай для бота
    if isinstance(value, str) and value.upper() == "BOT":
        if allow_bot:
            return None
        raise ValueError("'BOT' is not allowed here")

    # Если int - конвертируем в str
    if isinstance(value, int):
        return str(value)
    
    # Если str - валидируем и возвращаем
    try:
        int(value)  # Проверяем что это валидное число
        return str(value).strip()  # Возвращаем как строку
    except (ValueError, TypeError) as e:
        raise ValueError(f"Invalid tg_id value: {value}") from e

async def get_db_pool():
    """Инициализирует и возвращает пул соединений."""
    global _db_pool
    if _db_pool is None:
        try:
            _db_pool = await asyncpg.create_pool(
                DATABASE_URL,
                min_size=3,  # Минимум 3 соединения (оптимально для Replit)
                max_size=15,  # Максимум 15 соединений
                max_queries=50000,  # Макс запросов на соединение
                max_inactive_connection_lifetime=300,  # 5 минут неактивности
                command_timeout=30,  # Таймаут команды 30 сек (быстрее fail)
                timeout=10  # Таймаут на получение соединения из пула
            )
            print("[Database] Пул соединений PostgreSQL успешно создан (5-20 connections).")
        except Exception as e:
            print(f"[Database] !!! КРИТИЧЕСКАЯ ОШИБКА: Не удалось создать пул PostgreSQL: {e}")
            raise e
    return _db_pool

async def db_connect() -> asyncpg.Connection:
    """❗️ ИЗМЕНЕНИЕ: Берет соединение из пула."""
    pool = await get_db_pool()
    # ❗️ ИЗМЕНЕНИЕ: Мы "арендуем" соединение, а не создаем новое
    conn = await pool.acquire()
    return conn

async def db_release(conn: asyncpg.Connection):
    """✅ НОВОЕ: Правильно возвращает соединение в пул."""
    pool = await get_db_pool()
    await pool.release(conn)

class db_connection:
    """✅ Context manager для безопасной работы с БД соединениями."""
    def __init__(self):
        self.conn = None

    async def __aenter__(self) -> asyncpg.Connection:
        self.conn = await db_connect()
        return self.conn

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if self.conn:
            await db_release(self.conn)
        return False

async def close_db_pool():
    """❗️ НОВОЕ: Функция для закрытия пула при остановке приложения."""
    global _db_pool
    if _db_pool:
        await _db_pool.close()
        _db_pool = None
        print("[Database] Пул соединений PostgreSQL закрыт.")


async def init_db():
    """❗️ ИЗМЕНЕНИЕ: Асинхронная инициализация таблиц в Postgres."""
    conn = await db_connect()
    try:
        # ❗️ SQL ИЗМЕНЕНИЕ: 'DATETIME' -> 'TIMESTAMPTZ', 'INTEGER PRIMARY KEY AUTOINCREMENT' -> 'SERIAL PRIMARY KEY'
        # ❗️ SQL ИЗМЕНЕНИЕ: Все таблицы создаются с 'IF NOT EXISTS'

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                tg_id   TEXT PRIMARY KEY,
                username    TEXT,
                elo  INTEGER NOT NULL DEFAULT 1200,
                is_banned INTEGER DEFAULT 0,
                suspicion_score INTEGER DEFAULT 0,
                temp_ban_count INTEGER DEFAULT 0,
                temp_banned_until TIMESTAMPTZ DEFAULT NULL,
                balance_cents INTEGER NOT NULL DEFAULT 0,
                locked_cents INTEGER NOT NULL DEFAULT 0
            )
        """)

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS games (
                match_id TEXT PRIMARY KEY,
                white_tg_id TEXT,
                black_tg_id TEXT,
                pgn      TEXT,
                result   TEXT,
                base_sec INTEGER NOT NULL DEFAULT 600,
                inc_sec  INTEGER NOT NULL DEFAULT 0,
                ts_start TIMESTAMPTZ DEFAULT NOW(),
                ts_end   TIMESTAMPTZ,
                fen      TEXT DEFAULT 'startpos',
                white_token TEXT,
                black_token TEXT,
                stake_cents INTEGER NOT NULL DEFAULT 0,
                settled INTEGER NOT NULL DEFAULT 0,
                total_blur_sec_w REAL DEFAULT 0.0,
                total_blur_sec_b REAL DEFAULT 0.0,
                is_bot_game BOOLEAN DEFAULT FALSE
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS results (
                match_id TEXT PRIMARY KEY,
                white_tg_id TEXT NOT NULL,
                black_tg_id TEXT NOT NULL,
                result   TEXT NOT NULL,
                ts       TIMESTAMPTZ DEFAULT NOW()
            )
        """)

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS analysis_queue (
                match_id TEXT PRIMARY KEY,
                pgn      TEXT NOT NULL,
                status   TEXT NOT NULL DEFAULT 'pending',
                added_at TIMESTAMPTZ DEFAULT NOW(),
                white_cpl REAL,
                black_cpl REAL
            )
        """)

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS game_moves (
                move_id SERIAL PRIMARY KEY,
                match_id TEXT NOT NULL,
                tg_id TEXT NOT NULL,
                color TEXT NOT NULL,
                move_number INTEGER NOT NULL,
                move_san TEXT NOT NULL,
                duration_ms INTEGER NOT NULL,
                cpl REAL DEFAULT NULL,
                ts TIMESTAMPTZ DEFAULT NOW(),
                FOREIGN KEY(match_id) REFERENCES games(match_id) ON DELETE CASCADE
            )
        """)

        # ✅ НОВАЯ ТАБЛИЦА: Статистика движения мыши для античита
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS mouse_stats (
                id SERIAL PRIMARY KEY,
                match_id TEXT NOT NULL,
                tg_id TEXT NOT NULL,
                total_movements INTEGER NOT NULL DEFAULT 0,
                avg_speed REAL DEFAULT 0.0,
                linearity_score REAL DEFAULT 0.0,
                teleport_count INTEGER DEFAULT 0,
                micro_jitter_score REAL DEFAULT 0.0,
                avg_pause_duration REAL DEFAULT 0.0,
                recorded_at TIMESTAMPTZ DEFAULT NOW(),
                FOREIGN KEY(match_id) REFERENCES games(match_id) ON DELETE CASCADE
            )
        """)
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_mouse_stats_match ON mouse_stats(match_id)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_mouse_stats_tg ON mouse_stats(tg_id)")

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS wallet_tx (
                id TEXT PRIMARY KEY,
                tg_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                amount_cents INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                from_address TEXT,
                to_address TEXT,
                match_id TEXT,
                comment TEXT,
                created_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS security_log (
                id SERIAL PRIMARY KEY,
                tg_id TEXT,
                match_id TEXT,
                event_type TEXT NOT NULL,
                ip_address TEXT,
                user_agent TEXT,
                fingerprint TEXT,
                details TEXT,
                created_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_security_log_tg_id ON security_log(tg_id)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_security_log_event ON security_log(event_type)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_security_log_created ON security_log(created_at)")

        # ✅ НОВАЯ ТАБЛИЦА: Профили игроков (цифровой отпечаток)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS player_profiles (
                tg_id TEXT PRIMARY KEY,
                total_games INTEGER NOT NULL DEFAULT 0,
                avg_cpl REAL DEFAULT 50.0,
                avg_move_time_ms INTEGER DEFAULT 3000,
                avg_game_length INTEGER DEFAULT 40,
                opening_repertoire JSONB DEFAULT '[]',
                endgame_accuracy REAL DEFAULT 0.5,
                tactical_sharpness REAL DEFAULT 0.5,
                blunder_rate REAL DEFAULT 0.15,
                time_pressure_performance REAL DEFAULT 1.0,
                typical_blur_rate REAL DEFAULT 0.1,
                mouse_movement_pattern TEXT DEFAULT 'human',
                last_updated TIMESTAMPTZ DEFAULT NOW(),
                FOREIGN KEY(tg_id) REFERENCES users(tg_id) ON DELETE CASCADE
            )
        """)
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_player_profiles_updated ON player_profiles(last_updated)")

        # Жалобы игроков на партию (Mini App → раздел «Админ» → «Жалобы»)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS reports (
                id SERIAL PRIMARY KEY,
                reporter_tg_id TEXT NOT NULL,
                accused_tg_id TEXT,
                match_id TEXT NOT NULL,
                reason TEXT NOT NULL,
                details TEXT,
                status TEXT NOT NULL DEFAULT 'open',
                resolution TEXT,
                resolved_by TEXT,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                resolved_at TIMESTAMPTZ,
                UNIQUE (reporter_tg_id, match_id)
            )
        """)

        # Античит: оценка каждой партии каждого игрока — причины видны админу в досье
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS anticheat_events (
                id SERIAL PRIMARY KEY,
                match_id TEXT NOT NULL,
                tg_id TEXT NOT NULL,
                level INTEGER,
                points INTEGER NOT NULL DEFAULT 0,
                decay INTEGER NOT NULL DEFAULT 0,
                score_after INTEGER NOT NULL DEFAULT 0,
                details JSONB,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                UNIQUE (match_id, tg_id)
            )
        """)

        # Турниры (олимпийская система, платный вход) — app/core/tournaments.py
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS tournaments (
                id SERIAL PRIMARY KEY,
                title TEXT NOT NULL,
                tc TEXT NOT NULL,
                base_sec INTEGER NOT NULL,
                inc_sec INTEGER NOT NULL DEFAULT 0,
                entry_cents INTEGER NOT NULL,
                max_players INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'registration',
                round INTEGER NOT NULL DEFAULT 0,
                prize_pool_cents INTEGER NOT NULL DEFAULT 0,
                fee_cents INTEGER NOT NULL DEFAULT 0,
                winner_tg_id TEXT,
                start_at TIMESTAMPTZ NOT NULL,
                started_at TIMESTAMPTZ,
                finished_at TIMESTAMPTZ,
                created_by TEXT,
                created_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS tournament_players (
                tournament_id INTEGER NOT NULL REFERENCES tournaments(id) ON DELETE CASCADE,
                tg_id TEXT NOT NULL,
                seed INTEGER,
                status TEXT NOT NULL DEFAULT 'registered',
                out_round INTEGER,
                place INTEGER,
                prize_cents INTEGER NOT NULL DEFAULT 0,
                joined_at TIMESTAMPTZ DEFAULT NOW(),
                PRIMARY KEY (tournament_id, tg_id)
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS tournament_matches (
                id SERIAL PRIMARY KEY,
                tournament_id INTEGER NOT NULL REFERENCES tournaments(id) ON DELETE CASCADE,
                round INTEGER NOT NULL,
                slot INTEGER NOT NULL,
                player_a TEXT,
                player_b TEXT,
                match_id TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                winner_tg_id TEXT,
                games_played INTEGER NOT NULL DEFAULT 0,
                note TEXT,
                game_started_at TIMESTAMPTZ,
                UNIQUE (tournament_id, round, slot)
            )
        """)

        # Обученная ML-модель античита (одна строка на модель)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS ml_models (
                model_name TEXT PRIMARY KEY,
                model_data BYTEA NOT NULL,
                trained_at TIMESTAMPTZ DEFAULT NOW(),
                samples INTEGER DEFAULT 0,
                accuracy REAL
            )
        """)

        # Индексы создаются после всех таблиц: на пустой базе wallet_tx, game_moves и analysis_queue ещё не существуют выше
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_games_white_token ON games(white_token)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_games_black_token ON games(black_token)")

        # Индексы для частых запросов
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_games_result ON games(result) WHERE result IS NULL")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_games_players ON games(white_tg_id, black_tg_id)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_users_banned ON users(is_banned) WHERE is_banned = 1")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_wallet_tx_user ON wallet_tx(tg_id, created_at DESC)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_game_moves_match ON game_moves(match_id, move_number)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_analysis_queue_status ON analysis_queue(status) WHERE status = 'pending'")
        
        # ✅ КРИТИЧНЫЕ ИНДЕКСЫ для производительности
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_users_elo ON users(elo DESC)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_games_timestamp ON games(ts_start DESC)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_game_moves_tg_id ON game_moves(tg_id, match_id)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_wallet_tx_status ON wallet_tx(status) WHERE status = 'pending'")
        
        # ✅ НОВЫЕ ИНДЕКСЫ для оптимизации античита
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_game_moves_cpl ON game_moves(cpl) WHERE cpl IS NOT NULL")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_users_suspicion ON users(suspicion_score DESC) WHERE is_banned = 0")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_games_bot ON games(is_bot_game) WHERE is_bot_game = TRUE")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_reports_status ON reports(status, created_at)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_anticheat_events_tg ON anticheat_events(tg_id, created_at DESC)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_tournament_matches_match ON tournament_matches(match_id)")

        print("[Database] Инициализация таблиц (init_db) завершена.")
    except Exception as e:
        print(f"[Database] Ошибка init_db: {e}")
    finally:
        # ❗️ ИЗМЕНЕНИЕ: .close() теперь возвращает соединение в пул
        await db_release(conn)

async def _run_db_migration():
    """❗️ ИЗМЕНЕНИЕ: Асинхронно применяет миграции (синтаксис Postgres)."""
    print("[DB Migration] Проверяю миграции...")
    conn = await db_connect()

    async def column_exists(table, column):
        """Проверяет, существует ли колонка."""
        row = await conn.fetchrow(
            "SELECT 1 FROM information_schema.columns WHERE table_name=$1 AND column_name=$2",
            table, column
        )
        return bool(row)

    try:
        # --- Tаблица USERS ---
        # ✅ Миграция name → username
        if await column_exists('users', 'name') and not await column_exists('users', 'username'):
            print("[DB Migration] ... 🔄 Переименовываю users.name -> username")
            await conn.execute("ALTER TABLE users RENAME COLUMN name TO username")

        # ✅ Миграция rating → elo
        if await column_exists('users', 'rating') and not await column_exists('users', 'elo'):
            print("[DB Migration] ... 🔄 Переименовываю users.rating -> elo")
            await conn.execute("ALTER TABLE users RENAME COLUMN rating TO elo")

        if not await column_exists('users', 'is_banned'):
            print("[DB Migration] ... Добавляю 'is_banned'")
            await conn.execute("ALTER TABLE users ADD COLUMN is_banned INTEGER DEFAULT 0")

        if not await column_exists('users', 'suspicion_score'):
            print("[DB Migration] ... Добавляю 'suspicion_score'")
            await conn.execute("ALTER TABLE users ADD COLUMN suspicion_score INTEGER DEFAULT 0")

        if not await column_exists('users', 'temp_ban_count'):
            print("[DB Migration] ... Добавляю 'temp_ban_count'")
            await conn.execute("ALTER TABLE users ADD COLUMN temp_ban_count INTEGER DEFAULT 0")

        if not await column_exists('users', 'temp_banned_until'):
            print("[DB Migration] ... Добавляю 'temp_banned_until'")
            await conn.execute("ALTER TABLE users ADD COLUMN temp_banned_until TIMESTAMPTZ DEFAULT NULL")

        if not await column_exists('users', 'balance_cents'):
            print("[DB Migration] ... Добавляю 'balance_cents'")
            await conn.execute("ALTER TABLE users ADD COLUMN balance_cents INTEGER NOT NULL DEFAULT 0")

        if not await column_exists('users', 'locked_cents'):
            print("[DB Migration] ... Добавляю 'locked_cents'")
            await conn.execute("ALTER TABLE users ADD COLUMN locked_cents INTEGER NOT NULL DEFAULT 0")

        # --- Tаблица GAMES ---
        if not await column_exists('games', 'stake_cents'):
            print("[DB Migration] ... Добавляю 'stake_cents' в games")
            await conn.execute("ALTER TABLE games ADD COLUMN stake_cents INTEGER NOT NULL DEFAULT 0")

        if not await column_exists('games', 'settled'):
            print("[DB Migration] ... Добавляю 'settled' в games")
            await conn.execute("ALTER TABLE games ADD COLUMN settled INTEGER NOT NULL DEFAULT 0")

        if not await column_exists('games', 'white_token'):
            print("[DB Migration] ... 🔑 Добавляю 'white_token' в games")
            await conn.execute("ALTER TABLE games ADD COLUMN white_token TEXT")
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_games_white_token ON games(white_token)")

        if not await column_exists('games', 'black_token'):
            print("[DB Migration] ... 🔑 Добавляю 'black_token' в games")
            await conn.execute("ALTER TABLE games ADD COLUMN black_token TEXT")
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_games_black_token ON games(black_token)")

        if not await column_exists('games', 'total_blur_sec_w'):
            print("[DB Migration] ... 👁️ Добавляю 'total_blur_sec_w' в games")
            await conn.execute("ALTER TABLE games ADD COLUMN total_blur_sec_w REAL DEFAULT 0.0")

        if not await column_exists('games', 'total_blur_sec_b'):
            print("[DB Migration] ... 👁️ Добавляю 'total_blur_sec_b' в games")
            await conn.execute("ALTER TABLE games ADD COLUMN total_blur_sec_b REAL DEFAULT 0.0")

        # Античит: данные Stockfish по каждому ходу и штрафы за затягивание
        # top3 — ход из трёх лучших у движка; gap — насколько лучший ход лучше второго;
        # only_move — «единственный ход» в непростой позиции (см. analysis.hard_only_move)
        for col, ddl in (('eval_before', 'INTEGER'), ('legal_moves', 'INTEGER'), ('best_match', 'BOOLEAN'),
                         ('top3', 'BOOLEAN'), ('gap', 'INTEGER'), ('only_move', 'BOOLEAN')):
            if not await column_exists('game_moves', col):
                print(f"[DB Migration] ... ♟ Добавляю '{col}' в game_moves")
                await conn.execute(f"ALTER TABLE game_moves ADD COLUMN {col} {ddl}")
        # Платёжный провайдер (Crypto Pay): ссылка на счёт или перевод и подробности
        for col, ddl in (('provider', 'TEXT'), ('provider_ref', 'TEXT'), ('meta', 'JSONB')):
            if not await column_exists('wallet_tx', col):
                print(f"[DB Migration] ... 💳 Добавляю '{col}' в wallet_tx")
                await conn.execute(f"ALTER TABLE wallet_tx ADD COLUMN {col} {ddl}")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_wallet_tx_provider ON wallet_tx(provider, status) WHERE provider IS NOT NULL")

        # Доверие (app/core/trust.py): галочки, отыгрыш, самоограничение, настройки
        for col, ddl in (('phone_hash', 'TEXT'), ('phone_verified_at', 'TIMESTAMPTZ'), ('admin_verified', 'BOOLEAN DEFAULT FALSE'),
                         ('wager_left_cents', 'INTEGER DEFAULT 0'), ('self_deposit_limit_cents', 'INTEGER'),
                         ('self_limit_next_cents', 'INTEGER'), ('self_limit_next_at', 'TIMESTAMPTZ'), ('created_at', 'TIMESTAMPTZ')):
            if not await column_exists('users', col):
                print(f"[DB Migration] ... ✔ Добавляю '{col}' в users")
                await conn.execute(f"ALTER TABLE users ADD COLUMN {col} {ddl}")
        await conn.execute("""UPDATE users u SET created_at = COALESCE((SELECT MIN(g.ts_start) FROM games g
                                WHERE g.white_tg_id = u.tg_id OR g.black_tg_id = u.tg_id), NOW()) WHERE created_at IS NULL""")
        await conn.execute("ALTER TABLE users ALTER COLUMN created_at SET DEFAULT NOW()")
        await conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_phone_hash ON users(phone_hash) WHERE phone_hash IS NOT NULL")
        await conn.execute("CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, value JSONB)")
        if not await column_exists('games', 'bot_level'):
            await conn.execute("ALTER TABLE games ADD COLUMN bot_level INTEGER")
        # Рейтинг как на FACEIT: калибровка, сезоны, награды
        for col, ddl in (("placement_left", "INTEGER DEFAULT 0"), ("season_games", "INTEGER DEFAULT 0"),
                         ("season_wins", "INTEGER DEFAULT 0"), ("season_peak", "INTEGER")):
            if not await column_exists('users', col):
                await conn.execute(f"ALTER TABLE users ADD COLUMN {col} {ddl}")
        await conn.execute("ALTER TABLE users ALTER COLUMN placement_left SET DEFAULT 10")  # новые игроки калибруются
        # Причина бана («cheat» — наказан за читы: видно в профиле) и когда
        for col, ddl in (("ban_reason", "TEXT"), ("banned_at", "TIMESTAMPTZ")):
            if not await column_exists('users', col):
                await conn.execute(f"ALTER TABLE users ADD COLUMN {col} {ddl}")
        # Очередь разбора: сколько раз пробовали и когда взяли в работу (зависшие после перезапуска берутся заново)
        for col, ddl in (("attempts", "INTEGER NOT NULL DEFAULT 0"), ("started_at", "TIMESTAMPTZ")):
            if not await column_exists('analysis_queue', col):
                await conn.execute(f"ALTER TABLE analysis_queue ADD COLUMN {col} {ddl}")
        # Когда игрок принял правила честной игры (экран перед первой игрой на деньги)
        if not await column_exists('users', 'fairplay_ack_at'):
            await conn.execute("ALTER TABLE users ADD COLUMN fairplay_ack_at TIMESTAMPTZ")
        # Условия игры и возраст 18+ (app/core/terms.py): какую версию игрок подтвердил и когда
        for col, ddl in (("terms_version", "INTEGER NOT NULL DEFAULT 0"), ("terms_ack_at", "TIMESTAMPTZ")):
            if not await column_exists('users', col):
                await conn.execute(f"ALTER TABLE users ADD COLUMN {col} {ddl}")
        # Калибровка хоть раз пройдена: перекалибровка после сброса сезона не закрывает игру на деньги
        if not await column_exists('users', 'calibrated_once'):
            await conn.execute("ALTER TABLE users ADD COLUMN calibrated_once BOOLEAN NOT NULL DEFAULT FALSE")
            await conn.execute("UPDATE users SET calibrated_once = TRUE WHERE COALESCE(placement_left, 0) = 0")
        await conn.execute("ALTER TABLE users ALTER COLUMN elo SET DEFAULT 1000")
        for col, ddl in (("white_elo_delta", "INTEGER"), ("black_elo_delta", "INTEGER"), ("elo_note", "TEXT")):
            if not await column_exists('games', col):
                await conn.execute(f"ALTER TABLE games ADD COLUMN {col} {ddl}")
        await conn.execute("""CREATE TABLE IF NOT EXISTS seasons (
            id SERIAL PRIMARY KEY, number INTEGER UNIQUE NOT NULL, starts_at TIMESTAMPTZ NOT NULL,
            ends_at TIMESTAMPTZ NOT NULL, status TEXT NOT NULL DEFAULT 'active')""")
        await conn.execute("""CREATE TABLE IF NOT EXISTS season_results (
            season_id INTEGER NOT NULL, tg_id TEXT NOT NULL, place INTEGER, elo_end INTEGER, level_end INTEGER,
            peak_elo INTEGER, games INTEGER, wins INTEGER, PRIMARY KEY (season_id, tg_id))""")
        await conn.execute("""CREATE TABLE IF NOT EXISTS user_awards (
            tg_id TEXT NOT NULL, code TEXT NOT NULL, title TEXT, season_number INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMPTZ DEFAULT NOW(), PRIMARY KEY (tg_id, code, season_number))""")
        from app.core.escrow import ensure_schema as _escrow_schema
        await _escrow_schema(conn)
        from app.core.links import ensure_schema as _links_schema
        await _links_schema(conn)
        from app.core.history import ensure_schema as _history_schema
        await _history_schema(conn)
        from app.core.support import ensure_schema as _support_schema
        await _support_schema(conn)
        from app.core.puzzles import ensure_schema as _puzzles_schema
        await _puzzles_schema(conn)
        # Чем закончилась партия (resign, checkmate, timeout…): «сдался в выигранной позиции» — признак сговора
        if not await column_exists('games', 'end_reason'):
            await conn.execute("ALTER TABLE games ADD COLUMN end_reason TEXT")
        # Проверка во время партии: сколько своего хода игрок был вне игры и как быстро сходил после возвращения
        if not await column_exists('game_moves', 'away_ms'):
            await conn.execute("ALTER TABLE game_moves ADD COLUMN away_ms INTEGER")
        if not await column_exists('game_moves', 'back_ms'):
            await conn.execute("ALTER TABLE game_moves ADD COLUMN back_ms INTEGER")
        if not await column_exists('tournaments', 'league'):
            await conn.execute("ALTER TABLE tournaments ADD COLUMN league TEXT")
        if not await column_exists('tournaments', 'verified_only'):
            await conn.execute("ALTER TABLE tournaments ADD COLUMN verified_only BOOLEAN DEFAULT FALSE")

        if not await column_exists('games', 'tournament_id'):
            print("[DB Migration] ... 🏆 Добавляю 'tournament_id' в games")
            await conn.execute("ALTER TABLE games ADD COLUMN tournament_id INTEGER")

        if not await column_exists('users', 'last_stall_at'):
            print("[DB Migration] ... ⏱ Добавляю 'last_stall_at' в users")
            await conn.execute("ALTER TABLE users ADD COLUMN last_stall_at TIMESTAMPTZ")

        if not await column_exists('users', 'ml_cheat_probability'):
            print("[DB Migration] ... 🤖 Добавляю 'ml_cheat_probability' в users")
            await conn.execute("ALTER TABLE users ADD COLUMN ml_cheat_probability REAL DEFAULT NULL")

        # Сила по дебюту и ритму (app/core/ml_anticheat.py); NULL — мало партий или модель видит риск
        if not await column_exists('users', 'style_strength'):
            await conn.execute("ALTER TABLE users ADD COLUMN style_strength INTEGER DEFAULT NULL")

        if not await column_exists('games', 'is_bot_game'):
            print("[DB Migration] ... 🤖 Добавляю 'is_bot_game' в games")
            await conn.execute("ALTER TABLE games ADD COLUMN is_bot_game BOOLEAN DEFAULT FALSE")
        
        # Миграция 4.1: Установить is_bot_game=true для всех игр с ботом (идемпотентно)
        result_flag = await conn.execute("UPDATE games SET is_bot_game = true WHERE black_tg_id = 'BOT' AND (is_bot_game IS NULL OR is_bot_game = false)")
        if result_flag:
            count_str = result_flag.split()[-1] if result_flag and ' ' in result_flag else '0'
            try:
                count = int(count_str)
                if count > 0:
                    print(f"[DB Migration] ... 🤖 Установлено is_bot_game=true для {count} BOT игр")
            except ValueError:
                pass
        
        # Миграция 4.2: Исправление старых BOT игр (black_tg_id = NULL → 'BOT')
        result = await conn.execute("UPDATE games SET black_tg_id = 'BOT' WHERE is_bot_game = true AND black_tg_id IS NULL")
        if result:
            # Парсим "UPDATE 9" -> 9
            count_str = result.split()[-1] if result and ' ' in result else '0'
            try:
                count = int(count_str)
                if count > 0:
                    print(f"[DB Migration] ... 🤖 Исправлено BOT игр с NULL black_tg_id: {count}")
            except ValueError:
                pass

        if not await column_exists('games', 'match_id'):
            print("[DB Migration] ... 🆔 Добавляю 'match_id' в games")
            await conn.execute("ALTER TABLE games ADD COLUMN match_id TEXT UNIQUE")
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_games_match_id ON games(match_id)")

        print("[DB Migration] Миграция завершена.")
    except Exception as e:
        print(f"[DB Migration] !!! ОШИБКА МИГРАЦИИ: {e}")
    finally:
        await db_release(conn) # Возвращаем соединение в пул


async def ensure_user(tg_id: str, name: str):
    """
    ✅ ОБНОВЛЕНО: Принимает tg_id как str (для TEXT колонок)
    Создаёт или обновляет пользователя в таблице users.
    """
    conn = await db_connect()
    try:
        # Проверяем существование пользователя
        exists = await conn.fetchval("SELECT 1 FROM users WHERE tg_id=$1", tg_id)

        if not exists:
            # Создаем нового пользователя
            await conn.execute(
                "INSERT INTO users(tg_id, username, elo) VALUES($1, $2, $3) ON CONFLICT(tg_id) DO NOTHING",
                tg_id, name, DEFAULT_ELO
            )
            print(f"[DB] Создан пользователь: tg_id={tg_id}, username={name}")
        else:
            # Обновляем имя существующего
            await conn.execute("UPDATE users SET username=$1 WHERE tg_id=$2", name, tg_id)
    except Exception as e:
        print(f"[DB] Ошибка в ensure_user: {e}")
    finally:
        await db_release(conn)

async def get_rating(tg_id: str) -> int:
    """❗️ ИЗМЕНЕНИЕ: Асинхронно получает рейтинг (с кэшем)."""
    # 1. Пытаемся получить из кэша
    cached_rating = await get_cached_rating(tg_id)
    if cached_rating is not None:
        return cached_rating

    # 2. Если в кэше нет, идем в БД
    conn = await db_connect()
    row = None
    try:
        row = await conn.fetchrow("SELECT elo FROM users WHERE tg_id=$1", tg_id)
    except Exception as e:
        print(f"Ошибка в get_rating: {e}")
    finally:
        await db_release(conn)

    rating = row['elo'] if row else DEFAULT_ELO # ❗️ ИЗМЕНЕНИЕ: Используем 'elo' вместо 'rating'

    # 3. Сохраняем в кэш на будущее
    await set_cached_rating(tg_id, rating)

    return rating

async def set_rating(tg_id: str, rating: int):
    """✅ ОБНОВЛЕНО: Принимает tg_id как str (TEXT тип). Асинхронно устанавливает рейтинг и чистит кэш."""
    conn = await db_connect()
    try:
        async with conn.transaction():
            # ✅ ИСПРАВЛЕНО: Используем tg_id как str (TEXT)
            await conn.execute(
                "INSERT INTO users(tg_id, username) VALUES($1, $2) ON CONFLICT (tg_id) DO NOTHING",
                tg_id, f"User {tg_id}"
            )
            await conn.execute(
                "UPDATE users SET elo=$1 WHERE tg_id=$2",
                rating, tg_id
            )
    except Exception as e:
        print(f"Ошибка в set_rating: {e}")
    finally:
        await db_release(conn)

    # Очищаем старое значение из кэша
    await delete_cached_rating(tg_id)

def elo_update(r1: int, r2: int, result: float, k: int = 32):
    """(Эта функция не трогает БД, остается синхронной)"""
    exp1 = 1.0 / (1.0 + math.pow(10, (r2 - r1) / 400))
    exp2 = 1.0 - exp1
    new_r1 = round(r1 + k * (result - exp1))
    new_r2 = round(r2 + k * ((1.0 - result) - exp2))
    return new_r1, new_r2