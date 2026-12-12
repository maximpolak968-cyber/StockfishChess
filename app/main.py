import uvicorn
import asyncio
import os
import signal
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from aiogram import types
from aiogram.types import BotCommand, BotCommandScopeChat, BotCommandScopeAllPrivateChats

shutdown_event = asyncio.Event()

def signal_handler(sig, frame):
    print(f"\n[Shutdown] Получен сигнал {sig}, останавливаюсь...")
    shutdown_event.set()

signal.signal(signal.SIGINT, signal_handler)
signal.signal(signal.SIGTERM, signal_handler)

# 1. Главные объекты
from app.instances import app, bot, dp, router as tg_router, FSMStates, redis

# 2. Конфиг и ядро
from app.core.config import (
    BOT_TOKEN, BOT_USERNAME, ADMIN_TG_ID, PUBLIC_BASE,
    WEBHOOK_SECRET, STOCKFISH_PATH
)
from app.core.database import init_db, _run_db_migration, close_db_pool
from app.core.game_store import clear_all_game_data

# 2.1. Импортируем handlers для регистрации всех эндпоинтов и обработчиков команд
from app.handlers import web_handlers
from app.handlers import bot_handlers  # Обработчики команд Telegram бота
from app.handlers import miniapp_api  # API и страница Telegram Mini App

# 3. Настройка команд Telegram
async def setup_bot_commands():
    commands_list = [
        BotCommand(command="start",  description="Начать"),
        BotCommand(command="new",    description="🚀 Найти игру"),
        BotCommand(command="bot",    description="🤖 С компьютером"),
        BotCommand(command="invite", description="🤝 Пригласить друга"),
        BotCommand(command="cancel", description="❌ Отменить"),
        BotCommand(command="rating", description="🏆 Мой рейтинг"),
        BotCommand(command="top",    description="🏅 Топ-10"),
        BotCommand(command="support", description="💬 Поддержка"),
        BotCommand(command="community", description="👥 Сообщество"),
        BotCommand(command="tos",    description="📜 Политика"),
        BotCommand(command="wallet", description="💼 Кошелёк"),
        BotCommand(command="deposit", description="➕ Пополнить"),
        BotCommand(command="withdraw", description="➖ Вывести"),
        BotCommand(command="tx",     description="🧾 Операции"),
    ]
    if ADMIN_TG_ID:
        admin_extra = [
            BotCommand(command="setrating", description="👑 Установить рейтинг"),
            BotCommand(command="check_player", description="🕵️‍♂️ Досье"),
            BotCommand(command="ban", description="🚫 Забанить"),
            BotCommand(command="unban", description="✅ Разбанить"),
            BotCommand(command="re_analyze", description="🔄 Переанализ"),
            BotCommand(command="banned_list", description="📜 Список банов"),
            BotCommand(command="search_banned", description="🔍 По банам"),
            BotCommand(command="audit_cpl", description="🏆 Топ читеров"),
            BotCommand(command="pending", description="⏳ Заявки"),
            BotCommand(command="credit", description="💳 Зачислить"),
            BotCommand(command="setstake", description="🎯 Ставка"),
        ]
        try:
            await bot.set_my_commands(commands_list + admin_extra,
                                      scope=BotCommandScopeChat(chat_id=int(ADMIN_TG_ID)))
            await bot.set_my_commands(commands_list,
                                      scope=BotCommandScopeAllPrivateChats())
        except:
            await bot.set_my_commands(commands_list)
    else:
        await bot.set_my_commands(commands_list)

# 4. Lifespan: стартап и шутдаун
@asynccontextmanager
async def lifespan(app: FastAPI):
    """Запуск и остановка приложения."""
    print("--- Запуск приложения ---")

    # Инициализация БД
    await init_db()
    await _run_db_migration()

    # Redis
    from app.instances import init_redis_connection
    if await init_redis_connection():
        await clear_all_game_data()
    else:
        print("[GameStore/Redis] Redis недоступен, пропускаем очистку.")

    # Telegram бот
    try:
        me = await bot.get_me()
        if not BOT_USERNAME:
            from app.core.config import config
            config.BOT_USERNAME = me.username
    except:
        pass

    await bot.delete_webhook(drop_pending_updates=False)
    webhook_url = f"{PUBLIC_BASE.rstrip('/')}/webhook/{WEBHOOK_SECRET}"

    # Проверяем текущий вебхук
    max_retries = 3
    retry_delay = 1

    for attempt in range(max_retries):
        try:
            current_webhook = await bot.get_webhook_info()

            # Если вебхук уже установлен правильно - пропускаем
            if current_webhook.url == webhook_url:
                print(f"[Telegram] Вебхук уже установлен: {webhook_url}")
                break

            # Устанавливаем новый вебхук
            await bot.set_webhook(webhook_url)
            print(f"[Telegram] Вебхук установлен: {webhook_url}")
            break

        except Exception as e:
            if "retry after" in str(e).lower() or "flood control" in str(e).lower():
                if attempt < max_retries - 1:
                    wait_time = retry_delay * (2 ** attempt)  # Экспоненциальная задержка
                    print(f"[Telegram] Rate limit. Ожидание {wait_time} сек...")
                    await asyncio.sleep(wait_time)
                else:
                    print(f"[Telegram] ⚠️ Не удалось установить вебхук после {max_retries} попыток. Продолжаем работу.")
                    print(f"[Telegram] Текущий вебхук: {current_webhook.url if 'current_webhook' in locals() else 'unknown'}")
            else:
                print(f"[Telegram] Ошибка установки вебхука: {e}")
                raise

    await setup_bot_commands()

    # Кнопка меню бота открывает Mini App (отключить: MINIAPP_MENU_BUTTON=0)
    if os.getenv("MINIAPP_MENU_BUTTON", "1") != "0" and PUBLIC_BASE.startswith("https://"):
        try:
            from aiogram.types import MenuButtonWebApp, WebAppInfo
            await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(
                text="Играть", web_app=WebAppInfo(url=f"{PUBLIC_BASE.rstrip('/')}/app")))
        except Exception as e:
            print(f"[Telegram] Не удалось установить кнопку Mini App: {e}")


    # Stockfish-анализ
    if os.path.exists(STOCKFISH_PATH):
        if not os.access(STOCKFISH_PATH, os.X_OK):
            os.chmod(STOCKFISH_PATH, 0o755)
        from app.core.analysis import analysis_worker_pool
        asyncio.create_task(analysis_worker_pool(bot_instance=bot))
    else:
        print(f"[Analyzer] '{STOCKFISH_PATH}' не найден, анализатор не запущен.")

    # Cleanup завершенных игр
    from app.handlers.web_handlers import cleanup_ended_matches
    asyncio.create_task(cleanup_ended_matches())

    yield

    print("--- Остановка приложения ---")

    # Закрываем все соединения
    from app.instances import on_shutdown
    await on_shutdown()

    # Закрываем пул БД
    from app.core.database import close_db_pool
    await close_db_pool()

    print("--- Все соединения закрыты ---")

# Привязываем lifespan
app.router.lifespan_context = lifespan

# Middleware для логирования callback_query
from aiogram import BaseMiddleware
class CallbackQueryLoggingMiddleware(BaseMiddleware):
    async def __call__(self, handler, event: types.CallbackQuery, data):
        print(f"[CALLBACK] {event.from_user.id}: {event.data}")
        try:
            return await handler(event, data)
        except Exception as e:
            print(f"[CALLBACK ERROR] {e}")
            await event.answer("❌ Произошла ошибка.")
            raise
dp.callback_query.middleware(CallbackQueryLoggingMiddleware())

# 6. Rate Limiting Middleware
from app.middleware.rate_limit import rate_limit_middleware
app.middleware("http")(rate_limit_middleware)

# 7. Регистрируем маршруты Telegram
dp.include_router(tg_router)

# 7. Статика и отдача web-файлов
app.mount("/web/static", StaticFiles(directory="app/web/static"), name="static")

@app.get("/web/{file_path:path}")
async def serve_web_files(file_path: str):
    full = os.path.join("app/web", file_path)
    if os.path.isfile(full):
        return FileResponse(full, headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache", "Expires": "0"
        })
    return JSONResponse({"error": "File not found"}, status_code=404)

# 8. Запуск Uvicorn
def run():
    print("--- Запуск Uvicorn ---")
    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",
        port=int(os.getenv("PORT", "5000")),  # Render задаёт PORT; Replit — 5000
        ws_ping_interval=5.0,
        ws_ping_timeout=10.0,
        reload=False  # Отключено для стабильности
    )

if __name__ == "__main__":
    run()