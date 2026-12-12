import os
from typing import Optional

# ========= [TELEGRAM BOT] CONFIG =========
BOT_TOKEN: str = os.getenv("BOT_TOKEN", "")
if not BOT_TOKEN:
    raise ValueError("BOT_TOKEN не задан в переменных окружения!")

# На Render адрес сервиса приходит сам в RENDER_EXTERNAL_URL
PUBLIC_BASE: str = (os.getenv("PUBLIC_BASE", "") or os.getenv("RENDER_EXTERNAL_URL", "")).rstrip("/")
if not PUBLIC_BASE:
    raise ValueError("PUBLIC_BASE не задан! Установите через Secrets.")

WEBHOOK_SECRET: str = os.getenv("WEBHOOK_SECRET", "").strip()
# Секрет стоит в пути вебхука: делаем его безопасным для URL (base64 → base64url)
WEBHOOK_SECRET = WEBHOOK_SECRET.replace("+", "-").replace("/", "_").rstrip("=")
if not WEBHOOK_SECRET or WEBHOOK_SECRET == "secret123":
    raise ValueError("WEBHOOK_SECRET не задан или использует дефолтное значение! Установите уникальный ключ.")

# Секрет для подписи токенов переподключения к партии.
# Если не задан отдельно, выводится из WEBHOOK_SECRET (он обязателен и уникален).
import hashlib as _hashlib
RECONNECT_SECRET: str = os.getenv("RECONNECT_SECRET", "") or _hashlib.sha256(
    f"reconnect:{WEBHOOK_SECRET}".encode()
).hexdigest()

BOT_USERNAME: Optional[str] = os.getenv("BOT_USERNAME")
if not BOT_USERNAME:
    print("⚠️ WARNING: BOT_USERNAME не установлен. Deep links не будут работать.")

ADMIN_TG_ID: Optional[str] = os.getenv("ADMIN_TG_ID", "").strip()   # владелец: ему приходят все уведомления
# Все админы: владелец + ADMINS через запятую. У всех права админа и золотая галочка.
ADMIN_IDS = frozenset(x for x in [ADMIN_TG_ID] + [s.strip() for s in os.getenv("ADMINS", "").split(",")] if x and x.isdigit())
if not ADMIN_TG_ID:
    print("⚠️ WARNING: ADMIN_TG_ID не установлен. Админские команды не работают.")

# Redis configuration
REDIS_URL: str = os.getenv("REDIS_URL", "redis://localhost:6379") 

# ❗️ ИЗМЕНЕНИЕ: Добавляем URL для PostgreSQL
# Replit обычно предоставляет его в переменной 'DATABASE_URL'
DATABASE_URL: str = os.getenv("DATABASE_URL", "postgresql://user:pass@localhost:5432/chessdb")

STOCKFISH_PATH: str = os.getenv("STOCKFISH_PATH", "./stockfish")
ADMIN_API_TOKEN: str = os.getenv("ADMIN_API_TOKEN", "").strip()

# ========= Cloudflare Turnstile =========
TURNSTILE_SITE_KEY: str = os.getenv("TURNSTILE_SITE_KEY", "")
TURNSTILE_SECRET_KEY: str = os.getenv("TURNSTILE_SECRET_KEY", "")
# ⚠️ ВНИМАНИЕ: Для продакшена обязательно установите настоящие ключи!
if not TURNSTILE_SITE_KEY or not TURNSTILE_SECRET_KEY:
    print("⚠️ ПРЕДУПРЕЖДЕНИЕ: TURNSTILE ключи не установлены! Защита от ботов отключена.")
    TURNSTILE_SITE_KEY = "test_site_key"
    TURNSTILE_SECRET_KEY = "test_secret_key"

# ========= Античит / Пороговые константы =========
# --- 🔎 Параметры Анализа (Anti-Cheat Smart System v4 - BALANCED) ---

# ✅ УЛУЧШЕНИЕ: Увеличен минимум игр и порог бана для защиты честных игроков
MIN_MOVES_FOR_ANALYSIS = 15              # Минимум 15 ходов (было 12) - меньше ложных срабатываний
MIN_GAMES_FOR_BAN = 5                    # Минимум 5 партий для бана (было 2) - больше данных для анализа
MAX_CONCURRENT_GAMES = 3                 # Максимум одновременных игр на игрока

# ✅ УЛУЧШЕНИЕ: Смягчены пороги CPL - сильные игроки не будут забанены
# Базовые пороги для игроков среднего и низкого уровня
SUSPICION_SCORE_CPL_LT_10_BASE = 3       # CPL < 10 базовые очки (было 4)
SUSPICION_SCORE_CPL_LT_20_BASE = 2       # CPL < 20 базовые очки (было 3)
SUSPICION_SCORE_CPL_LT_30_BASE = 1       # CPL < 30 базовые очки
SUSPICION_SCORE_CPL_GT_100 = -2          # CPL > 100 = серьезная ошибка (было -1 для >80)

# Множители для разных уровней рейтинга
HIGH_RATING_CPL_MULTIPLIER = 0.3         # Сильные игроки (1600+): очень мягко
MEDIUM_RATING_CPL_MULTIPLIER = 0.7       # Средние игроки (1400-1600): умеренно
LOW_RATING_CPL_MULTIPLIER = 1.0          # Слабые игроки (<1400): стандартно

# ✅ УЛУЧШЕНИЕ: Порог бана значительно повышен
# --- ML-античит (app/core/ml_anticheat.py) ---
AI_ANTICHEAT_ENABLED: bool = os.getenv("AI_ANTICHEAT_ENABLED", "true").lower() == "true"
AI_CONFIDENCE_THRESHOLD = 0.80   # от этой вероятности обученная модель добавляет очки подозрения
AI_STRONG_THRESHOLD = 0.92       # и модель, и правила подозревают — очки усиливаются
AI_MIN_SAMPLES = 50              # минимум игроков в обучающей выборке
AI_MIN_CHEATERS = 3              # минимум забаненных среди них
AI_RETRAIN_INTERVAL_HOURS = 24
AI_FEATURE_WINDOW = 10           # признаки по последним 10 партиям

SUSPICION_SCORE_BAN_THRESHOLD = 45       # Было 25 - теперь 45! Меньше ложных банов

# ✅ УЛУЧШЕНИЕ: Смягчены пороги временных паттернов
TIME_PATTERN_MIN_MOVES = 15              # Минимум ходов для анализа паттернов (было 12)
TIME_PATTERN_STABLE_THRESHOLD = 300      # Std dev < 300ms = подозрительно (было 400) - более естественно
TIME_PATTERN_SAME_TIME_PERCENT = 0.55    # >55% ходов с одинаковым временем (было 0.45) - больше допуск

# ✅ УЛУЧШЕНИЕ: Более мягкие пороги blur для честных игроков
BLUR_EXTREME_THRESHOLD = 1               # < 1 сек общего blur = экстремально подозрительно (было 2)
BLUR_SUSPICIOUS_THRESHOLD = 5            # < 5 сек общего blur = подозрительно (было 8)
BLUR_PER_MOVE_HIGH_THRESHOLD = 3.0       # > 3 сек blur на ход = нормально (было 2.5)

# ✅ УЛУЧШЕНИЕ: Учет сложности позиции более точный
POSITION_COMPLEXITY_THRESHOLD = 10       # Количество легальных ходов для "простой" позиции (было 8)

# ✅ УЛУЧШЕНИЕ: Более реалистичные пороги для быстрых ходов
FAST_MOVE_THRESHOLD_MS = 1000            # Ход быстрее 1 сек в сложной позиции подозрителен (было 1500)
FAST_MOVE_COMPLEX_POSITION = 20          # Позиция с >20 легальных ходов считается очень сложной (было 15)

# ✅ НОВОЕ: Пороги рейтинга для более точной детекции
HIGH_RATING_THRESHOLD = 1600             # Игроки >1600 - сильные, ожидаем низкий CPL
MEDIUM_RATING_THRESHOLD = 1400           # Игроки >1400 - средние

# Пороги для быстрых ходов в сложных позициях (по рейтингу)
FAST_COMPLEX_SUSPICION_HIGH = 1          # Для сильных игроков (вместо 2)
FAST_COMPLEX_SUSPICION_BASE = 2          # Для остальных игроков

# ❗️ ИЗМЕНЕНИЕ: 1 минута на переподключение
RECONNECT_GRACE_PERIOD_SEC = 60 

# ========= [DB / GAME] CONFIG =========
# ❗️ ИЗМЕНЕНИЕ: DB_PATH больше не нужен
# DB_PATH = "chess.db" 
# ❗️ ИЗМЕНЕНИЕ: Словарь контролей времени (в секундах)
# Ключ: (base_sec, inc_sec)
TIME_CONTROLS = {
    "bullet_1_0": (60, 0),
    "blitz_5_0": (300, 0),
    "rapid_10_0": (600, 0),
    "classical_30_0": (1800, 0),
}

# Оставляем 30+0 как значение по умолчанию (для /invite или старых игр)
DEFAULT_GAME_TIME_SECONDS = 1800
DEFAULT_INCREMENT_SECONDS = 0

# ========= [RATE LIMIT] CONFIG =========
RATE_LIMIT_MAX_REQUESTS = 100 
RATE_LIMIT_WINDOW_SECONDS = 10 
RATE_LIMIT_BAN_SECONDS = 60

# ========= [WALLET] CONFIG =========
MIN_DEPOSIT_CENTS = int(os.getenv("MIN_DEPOSIT_CENTS", "500"))
MIN_WITHDRAW_CENTS = int(os.getenv("MIN_WITHDRAW_CENTS", "1000"))
COMMISSION_BPS = int(os.getenv("COMMISSION_BPS", "1000"))
MAX_DEPOSIT_CENTS = int(os.getenv("MAX_DEPOSIT_CENTS", "100000"))            # $1000 за один счёт

# --- Crypto Pay (@CryptoBot): без токена пополнение и вывод работают через ручные заявки ---
CRYPTO_PAY_TOKEN: str = os.getenv("CRYPTO_PAY_TOKEN", "").strip()
CRYPTO_PAY_TESTNET: bool = os.getenv("CRYPTO_PAY_TESTNET", "0") == "1"      # 1 — тестовая сеть @CryptoTestnetBot
CRYPTO_ACCEPTED_ASSETS: str = os.getenv("CRYPTO_ACCEPTED_ASSETS", "USDT,TON,BTC")
CRYPTO_WITHDRAW_ASSET: str = os.getenv("CRYPTO_WITHDRAW_ASSET", "USDT")
WITHDRAW_AUTO_MAX_CENTS = int(os.getenv("WITHDRAW_AUTO_MAX_CENTS", "2000"))   # больше — только после подтверждения админа
WITHDRAW_DAILY_MAX_CENTS = int(os.getenv("WITHDRAW_DAILY_MAX_CENTS", "20000"))  # не больше $200 в сутки на игрока
DEFAULT_STAKE_CENTS = int(os.getenv("DEFAULT_STAKE_CENTS", "0"))
