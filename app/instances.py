# Этот файл создает и хранит все "одиночные" объекты приложения.

from fastapi import FastAPI
from aiogram import Bot, Dispatcher, Router
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.state import State, StatesGroup
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
import redis.asyncio as aioredis
import ssl
import os

# Импорт токена из конфига
from app.core.config import BOT_TOKEN, REDIS_URL

# --- Создаем главные объекты ---
bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
# Все кнопки бота ведут в Mini App (см. app/core/keyboard_policy.py)
from app.core.keyboard_policy import KeyboardPolicy
bot.session.middleware(KeyboardPolicy())
storage = MemoryStorage()
dp = Dispatcher(storage=storage)
router = Router()
app = FastAPI()

# ✅ Создаем SSL контекст для Upstash
ssl_context = ssl.create_default_context()
ssl_context.check_hostname = False
ssl_context.verify_mode = ssl.CERT_NONE

# Определяем, нужен ли SSL (если URL начинается с rediss://)
# TLS нужен для Upstash (rediss:// или домен upstash.io); Render Key Value во внутренней сети — без TLS
redis_url = REDIS_URL
if redis_url.startswith('redis://') and ('upstash.io' in redis_url or os.getenv('REDIS_TLS') == '1'):
    redis_url = 'rediss://' + redis_url[len('redis://'):]

# Создаем Redis клиент с правильными параметрами для Upstash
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

print("[Redis] Клиент инициализирован.")

async def init_redis_connection():
    """Инициализирует соединение с Redis, выполняя пинг."""
    try:
        await redis.ping()
        print("[Redis] Соединение установлено успешно.")
        return True
    except Exception as e:
        print(f"[Redis] Ошибка при инициализации: {e}")
        return False

# ✅ Функция для корректного закрытия соединений
async def on_shutdown():
    """Закрытие всех соединений."""
    print("--- Остановка приложения ---")
    await redis.close()
    print("[Redis] Соединение закрыто.")
    try:
        session = await bot.get_session()
        if session and not session.closed:
            await session.close()
            print("[Bot] Сессия закрыта.")
    except Exception as e:
        print(f"[Bot] Ошибка при закрытии сессии: {e}")

    # Закрываем database pool
    try:
        from app.core.database import close_db_pool
        await close_db_pool()
    except Exception as e:
        print(f"[Database] Ошибка при закрытии пула: {e}")

    print("--- Все соединения закрыты ---")


# --- FSM States ---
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
    waiting_for_time_control = State()
    waiting_for_stake_selection = State()
    waiting_for_custom_stake = State()
    waiting_for_invite_custom_stake = State()
    # [ADMIN CREDIT & SETSTAKE]
    waiting_for_credit_id = State()
    waiting_for_credit_amount = State()
    waiting_for_setstake_id = State()
    waiting_for_setstake_amount = State()
    # [REMATCH WITH STAKES]
    rematch_offer_enter_stake = State()
    rematch_counter_enter_stake = State()

    # --- Invite Custom Stake FSM State ---
    waiting_for_invite_custom_stake = State()