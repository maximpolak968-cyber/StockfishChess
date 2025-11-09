# Этот файл создает и хранит все "одиночные" объекты приложения.

from fastapi import FastAPI
from aiogram import Bot, Dispatcher, Router
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.state import State, StatesGroup
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
# ❗️ ИЗМЕНЕНИЕ: Используем 'redis.asyncio', который устанавливается вместе с 'redis'.
import redis.asyncio as aioredis 

# Импорт токена из конфига
from app.core.config import BOT_TOKEN, REDIS_URL 

# --- Создаем главные объекты ---
bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
storage = MemoryStorage()
dp = Dispatcher(storage=storage)
router = Router()
# 'app' создается БЕЗ lifespan, он будет добавлен в main.py
app = FastAPI() 

# ❗️❗️❗️ ИСПРАВЛЕНИЕ для redis-py 7.0+ и Upstash:
# Upstash требует SSL, поэтому нужно правильно настроить параметры
import ssl

# Создаем SSL контекст для Upstash
ssl_context = ssl.create_default_context()
ssl_context.check_hostname = False
ssl_context.verify_mode = ssl.CERT_NONE

# ❗️ ИСПРАВЛЕНИЕ: Создаем Redis клиент с правильной конфигурацией
redis = aioredis.from_url(
    REDIS_URL,
    encoding="utf-8",
    decode_responses=True,
    ssl=ssl_context if REDIS_URL.startswith("rediss://") else None,
    socket_connect_timeout=5,
    socket_keepalive=True,
    health_check_interval=30
)

print("[Redis] Клиент инициализирован.")

# ✅ НОВОЕ: Функция для корректного закрытия соединений
async def cleanup_connections():
    """Закрывает все открытые соединения при остановке приложения."""
    try:
        # Закрываем Redis
        if redis:
            await redis.close()
            print("[Redis] Соединение закрыто.")
        
        # Закрываем Bot session
        if bot and bot.session:
            await bot.session.close()
            print("[Bot] Session закрыта.")
    except Exception as e:
        print(f"[Cleanup] Ошибка при закрытии соединений: {e}")efault_context()
ssl_context.check_hostname = False
ssl_context.verify_mode = ssl.CERT_NONE

# Определяем, нужен ли SSL (если URL начинается с rediss://)
redis_url = REDIS_URL.replace('redis://', 'rediss://') if not REDIS_URL.startswith('rediss://') else REDIS_URL

# Создаем Redis клиент с правильными параметрами для Upstash
# В redis-py 7.0+ параметр ssl_context передается отдельно
if redis_url.startswith('rediss://'):
    redis = aioredis.from_url(
        redis_url,
        encoding="utf-8",
        decode_responses=True,
        socket_connect_timeout=10,
        socket_keepalive=True,
        retry_on_timeout=True,
        max_connections=10,
        ssl_cert_reqs=ssl.CERT_NONE
    )
else:
    redis = aioredis.from_url(
        redis_url,
        encoding="utf-8",
        decode_responses=True,
        socket_connect_timeout=10,
        socket_keepalive=True,
        retry_on_timeout=True,
        max_connections=10
    )

async def init_redis_connection():
    """Инициализирует соединение с Redis, выполняя пинг."""
    try:
        await redis.ping()
        print("[Redis] Соединение установлено успешно.")
        return True
    except Exception as e:
        print(f"[Redis] Ошибка при инициализации: {e}")
        return False

# --- FSM States ---
# (Теперь они живут здесь, и все могут их импортировать)
class FSMStates(StatesGroup):
    waiting_for_check_player_id = State()
    waiting_for_ban_id = State()
    waiting_for_unban_id = State()
    waiting_for_re_analyze_id = State()
    waiting_for_search_banned_query = State()
    waiting_for_setrating_id = State()
    waiting_for_setrating_rating = State()
    waiting_for_support_message = State()
    waiting_for_support_reply = State()
    # [WALLET]
    waiting_for_deposit_amount = State()
    waiting_for_withdraw_amount = State()
    # [MATCHMAKING]
    waiting_for_stake_selection = State()
    waiting_for_custom_stake = State()
    # [ADMIN CREDIT & SETSTAKE]
    waiting_for_credit_id = State()
    waiting_for_credit_amount = State()
    waiting_for_setstake_id = State()
    waiting_for_setstake_amount = State()
    # [REMATCH WITH STAKES]
    rematch_offer_enter_stake = State()
    rematch_counter_enter_stake = State()
    waiting_for_time_control = State() # ✅ НОВЫЙ СТЕЙТ
    waiting_for_check_player_id = State()
    # ...