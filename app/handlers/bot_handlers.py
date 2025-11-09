import datetime
import uuid
import random
import math
import json
import time # Добавлен импорт time
from aiogram import Router, types, F
from aiogram.filters import CommandStart, Command, CommandObject, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, BotCommand, ReplyKeyboardRemove
import asyncpg # ❗️ НОВОЕ: Импортируем для аннотации типов
from typing import Optional

# Импорт главных объектов из app.instances
from app.instances import router, bot, dp, FSMStates

# Импорты из других частей приложения
from app.core.config import *
from app.core.database import *

# --- ❗️ ИСПРАВЛЕНИЕ ЗДЕСЬ ❗️ ---
# (Импорты в порядке)
from app.core.wallet import (
    _to_usd, get_balance, create_tx, wallet_lock,
    wallet_adjust, wallet_unlock
)
from app.core.game_store import (
    load_waiting_pool, save_waiting_pool, delete_cached_rating,
    delete_game_state
)
# --- ❗️ КОНЕЦ ИСПРАВЛЕНИЯ ❗️ ---

from app.game.state import Match, get_rating_pool
from app.game.logic import load_match_from_db

# --- FSM States (УДАЛЕНО - теперь в app.instances) ---

# --- Утилиты Бота ---

def game_link(mid: str, token: Optional[str] = None) -> str:
    """Генерирует веб-ссылку на игру."""
    base = f"{PUBLIC_BASE}/web/index.html?mid={mid}"
    if token: base += f"&token={token}"
    return base

# ❗️ ИЗМЕНЕНИЕ: Функция теперь принимает 'conn' (Connection) вместо 'cur' (Cursor)
# ✅ ИСПРАВЛЕНИЕ: Принимает normalized tg_id (str или None)
async def _get_player_cpl_stats(conn: asyncpg.Connection, tg_id: Optional[str]) -> (Optional[float], int):
    """(Для /check_player) Получает CPL-статистику по игроку."""
    # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1, $2'
    stats_row = await conn.fetchrow(
        """
        SELECT AVG(player_cpl) as avg_cpl, COUNT(match_id) as game_count
        FROM (
            SELECT
                g.match_id,
                a.white_cpl as player_cpl
            FROM games g
            JOIN analysis_queue a ON g.match_id = a.match_id
            WHERE g.white_tg_id = $1 AND a.status = 'done' AND a.white_cpl IS NOT NULL
            UNION ALL
            SELECT
                g.match_id,
                a.black_cpl as player_cpl
            FROM games g
            JOIN analysis_queue a ON g.match_id = a.match_id
            WHERE g.black_tg_id = $2 AND a.status = 'done' AND a.black_cpl IS NOT NULL
        ) AS PlayerCPLs
        """, # ❗️ SQL ИЗМЕНЕНИЕ: Добавлен псевдоним AS
        tg_id, tg_id
    )

    if stats_row and stats_row['avg_cpl'] is not None:
        return stats_row['avg_cpl'], stats_row['game_count']
    return None, 0

def _is_admin(user_id) -> bool:
    """(Для админ-команд) Проверяет, является ли user_id админом."""
    if not ADMIN_TG_ID:
        return False
    user_id_str = str(user_id).strip()
    admin_id_str = str(ADMIN_TG_ID).strip()
    return user_id_str == admin_id_str

# --- Основные Хэндлеры Команд ---

@router.message(CommandStart())
async def on_start_unified(m: types.Message, command: Optional[CommandObject] = None, state: FSMContext = None):
    """Обработчик /start, включая deep-link (приглашения)."""
    if state: await state.clear()

    user = m.from_user
    if not user:
        await m.answer("Не удалось получить информацию о вас.")
        return

    user_id_str = str(user.id)
    await ensure_user(user_id_str, user.full_name) # ❗️ await (OK)

    if command and command.args:
        # --- ❗️ ЛОГИКА DEEP LINK ❗️ ---
        payload = command.args
        print(f"[TG] Deep link start from {user.id} with payload: {payload}")

        # ✅ Обработка параметра "new" - запуск поиска игры
        if payload == "new":
            print(f"[TG] Auto-starting /new for {user.id}")
            # Перенаправляем на команду /new
            await cmd_new(m)
            return

        # Логика присоединения по токену
        if not (payload and payload.startswith("join_")):
            await m.answer("Неизвестная или устаревшая ссылка-приглашение.")
            return

        token = payload.split("join_", 1)[1]

        conn = await db_connect() # ❗️ await (OK)
        game_row = None
        creator_id = None
        my_color_text = ""
        is_white_token = False
        mid = ""

        try:
            # ❗️ ИЗМЕНЕНИЕ: Оборачиваем в транзакцию
            async with conn.transaction():
                # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1, $2', .fetchone() -> .fetchrow()
                game_row = await conn.fetchrow(
                    "SELECT match_id, white_tg_id, black_tg_id, white_token, stake_cents FROM games WHERE (white_token = $1 OR black_token = $2) AND result IS NULL",
                    token, token
                )

                if not game_row:
                    # ❗️ ВАЖНО: Мы не можем использовать await m.answer() внутри транзакции,
                    # поэтому мы просто выходим и обрабатываем None снаружи
                    game_row = None
                else:
                    mid = game_row['match_id']
                    is_white_token = (game_row['white_token'] == token)

                    if is_white_token and game_row['white_tg_id']:
                        await m.answer("Ошибка. Этот слот (Белые) в игре уже занят.")
                        return # ❗️ Прерываем транзакцию
                    if not is_white_token and game_row['black_tg_id']:
                        await m.answer("Ошибка. Этот слот (Черные) в игре уже занят.")
                        return # ❗️ Прерываем транзакцию

                    opponent_color_text = ""

                    # ✅ ИСПРАВЛЕНИЕ: Нормализуем tg_id для SQL
                    joiner_tg_id = normalize_tg_id(user_id_str)
                    stake_cents = int(game_row['stake_cents'] or 0)

                    if is_white_token:
                        my_color_text = "Белыми"
                        opponent_color_text = "Черными"
                        creator_id = game_row['black_tg_id']
                        # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1, $2'
                        await conn.execute("UPDATE games SET white_tg_id = $1, white_token = NULL WHERE match_id = $2", joiner_tg_id, mid)
                    else:
                        my_color_text = "Черными"
                        opponent_color_text = "Белыми"
                        creator_id = game_row['white_tg_id']
                        # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1, $2'
                        await conn.execute("UPDATE games SET black_tg_id = $1, black_token = NULL WHERE match_id = $2", joiner_tg_id, mid)

        except Exception as e:
            print(f"[TG] Ошибка /start join: {e}")
            await m.answer(f"Ошибка базы данных при присоединении к игре: {e}")
            await db_release(conn)
            return
        finally:
            await db_release(conn)

        # --- Обработка после транзакции ---
        if not game_row:
             await m.answer(f"Ошибка. Приглашение не найдено (возможно, оно уже принято или отменено).")
             return

        if not mid or not creator_id:
             # Этого не должно случиться, если транзакция прошла, но на всякий случай
             await m.answer("Критическая ошибка: не удалось активировать матч.")
             return

        # Проверяем баланс, если есть ставка
        if stake_cents > 0:
            conn_balance = await db_connect()
            try:
                row_balance = await conn_balance.fetchrow("SELECT balance_cents FROM users WHERE tg_id=$1", user_id_str)
                balance = int(row_balance['balance_cents']) if row_balance else 0
                if balance < stake_cents:
                    await m.answer(
                        f"❌ Недостаточно средств для ставки ${_to_usd(stake_cents)}\n"
                        f"Ваш баланс: ${_to_usd(balance)}\n\n"
                        f"Пополните кошелек командой /wallet",
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                            InlineKeyboardButton(text="💰 Кошелек", callback_data="cmd_wallet")
                        ]])
                    )
                    return
            finally:
                await db_release(conn_balance)


        print(f"[Invite] Игрок {user_id_str} присоединился к игре {mid} (играет {my_color_text})")

        try:
            creator_user_info = await bot.get_chat(int(creator_id))
            creator_name = f"@{creator_user_info.username}" if creator_user_info.username else creator_user_info.full_name
            joiner_name = f"@{user.username}" if user.username else user.full_name

            kb_joiner = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=f"♟ Играть {my_color_text}", url=game_link(mid, token=token))]])
            stake_text = f"\n💰 Ставка: ${_to_usd(stake_cents)}" if stake_cents > 0 else ""
            await m.answer(f"✅ Вы присоединились к игре против {creator_name}!{stake_text}\nВы играете **{my_color_text}**.", reply_markup=kb_joiner)
            await bot.send_message(int(creator_id), f"✅ {joiner_name} присоединился к вашей игре (ID: `{mid}`)!\nОн играет **{my_color_text}**.{stake_text}\n\nИгра начинается!")
        except Exception as e:
            print(f"[TG Error] Не смог уведомить игроков о старте приватной игры {mid}: {e}")

    else:
        # --- Обычный /start ---
        print("[TG] /start (normal) from", m.from_user.id)
        text = ("♟️ <b>Добро пожаловать в шахматный бот!</b>\n\n"
                "🎮 Выберите действие из меню ниже:\n\n"
                "⚠️ Начиная игру, вы автоматически соглашаетесь с правилами честной игры.")

        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🚀 Найти игру", callback_data="cmd_new")],
            [InlineKeyboardButton(text="🤖 Играть с ботом", callback_data="cmd_bot")],
            [InlineKeyboardButton(text="🤝 Создать игру для друга", callback_data="cmd_invite")],
            [InlineKeyboardButton(text="💼 Кошелек", callback_data="cmd_wallet")],
            [InlineKeyboardButton(text="🏆 Мой рейтинг", callback_data="cmd_rating")],
            [InlineKeyboardButton(text="🏅 Топ-10 игроков", callback_data="cmd_top")],
            [InlineKeyboardButton(text="💬 Поддержка", callback_data="cmd_support")],
            [InlineKeyboardButton(text="👥 Сообщество", callback_data="cmd_community")],
            [InlineKeyboardButton(text="📜 Правила игры", callback_data="cmd_tos")]
        ])

        await m.answer(text, reply_markup=keyboard)

        if _is_admin(m.from_user.id):
            admin_text = "<b>👑 Админ-панель</b>\n\nВыберите действие:"

            admin_keyboard = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="👑 Установить рейтинг", callback_data="admin_setrating")],
                [InlineKeyboardButton(text="🕵️ Досье игрока", callback_data="admin_check_player")],
                [InlineKeyboardButton(text="🚫 Забанить", callback_data="admin_ban")],
                [InlineKeyboardButton(text="✅ Разбанить", callback_data="admin_unban")],
                [InlineKeyboardButton(text="🔄 Пере-анализ", callback_data="admin_re_analyze")],
                [InlineKeyboardButton(text="📜 Список банов", callback_data="admin_banned_list")],
                [InlineKeyboardButton(text="🔍 Поиск по банам", callback_data="admin_search_banned")],
                [InlineKeyboardButton(text="🏆 Топ читеров", callback_data="admin_audit_cpl")],
                [InlineKeyboardButton(text="⏳ Заявки кошелька", callback_data="admin_pending")],
                [InlineKeyboardButton(text="💳 Зачислить токены", callback_data="admin_credit")],
                [InlineKeyboardButton(text="🎯 Установить ставку", callback_data="admin_setstake")]
            ])

            await m.answer(admin_text, reply_markup=admin_keyboard)

# --- Обработчики кнопок главного меню ---
@router.callback_query(F.data == "cmd_new")
async def cb_cmd_new(c: types.CallbackQuery, state: FSMContext):
    await c.answer()
    await cmd_new(c.message, state)

@router.callback_query(F.data == "cmd_invite")
async def cb_cmd_invite(c: types.CallbackQuery):
    await c.answer()
    await cmd_invite(c.message)

@router.message(Command("invite"))
async def cmd_invite(m: types.Message):
    """Команда /invite - создание игры для друга с выбором времени"""
    user = m.from_user
    if not user:
        await m.answer("Не удалось получить информацию о вас.")
        return

    user_id_str = str(user.id)
    await ensure_user(user_id_str, user.full_name)

    # Показываем выбор контроля времени
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⚡️ Блиц (3+0)", callback_data="invite_time_blitz_3_0")],
        [InlineKeyboardButton(text="⚡️ Блиц (5+0)", callback_data="invite_time_blitz_5_0")],
        [InlineKeyboardButton(text="⏱ Рапид (10+0)", callback_data="invite_time_rapid_10_0")],
        [InlineKeyboardButton(text="⏱ Рапид (15+10)", callback_data="invite_time_rapid_15_10")],
        [InlineKeyboardButton(text="🧐 Классика (30+0)", callback_data="invite_time_classical_30_0")],
        [InlineKeyboardButton(text="❌ Отмена", callback_data="cmd_start")]
    ])

    await m.answer(
        "🕒 <b>Выберите контроль времени для игры с другом</b>\n\n"
        "После этого вы выберете ставку и получите ссылку-приглашение.",
        reply_markup=kb
    )

@router.message(Command("invite"))
async def cmd_invite(m: types.Message):
    """Команда /invite - Создать игру для друга"""
    user = m.from_user
    if not user:
        await m.answer("Не удалось получить информацию о вас.")
        return

    user_id_str = str(user.id)
    await ensure_user(user_id_str, user.full_name)

    # Проверка на бан
    # ✅ ИСПРАВЛЕНИЕ: Нормализуем tg_id для SQL
    user_tg_id = normalize_tg_id(user_id_str)

    conn = await db_connect()
    user_data = None
    try:
        user_data = await conn.fetchrow("SELECT is_banned, temp_banned_until FROM users WHERE tg_id = $1", user_tg_id)
    except Exception as e:
        print(f"[TG] Ошибка /invite guard: {e}")
    finally:
        await db_release(conn)

    if user_data:
        if user_data['is_banned'] == 1:
            await m.answer("🚫 Доступ к играм заблокирован **навсегда**.")
            return
        if user_data['temp_banned_until']:
            ban_time = user_data['temp_banned_until']
            if ban_time and datetime.datetime.now(ban_time.tzinfo) < ban_time:
                remaining = ban_time - datetime.datetime.now(ban_time.tzinfo)
                await m.answer(f"🚫 Доступ к играм временно заблокирован.\nОсталось: {str(remaining).split('.')[0]}")
                return

    # Показываем выбор контроля времени
    kb_buttons = [
        [InlineKeyboardButton(text="⚡️ Блиц (3+0)", callback_data="invite_time_blitz_3_0")],
        [InlineKeyboardButton(text="⚡️ Блиц (5+0)", callback_data="invite_time_blitz_5_0")],
        [InlineKeyboardButton(text="⏱ Рапид (10+0)", callback_data="invite_time_rapid_10_0")],
        [InlineKeyboardButton(text="⏱ Рапид (15+10)", callback_data="invite_time_rapid_15_10")],
        [InlineKeyboardButton(text="🧐 Классика (30+0)", callback_data="invite_time_classical_30_0")],
        [InlineKeyboardButton(text="❌ Отмена", callback_data="cmd_start")]
    ]

    kb = InlineKeyboardMarkup(inline_keyboard=kb_buttons)

    await m.answer(
        "🕒 <b>Выберите контроль времени</b>\n\n"
        "После этого вы сможете выбрать ставку.",
        reply_markup=kb
    )

@router.callback_query(F.data == "cmd_rating")
async def cb_cmd_rating(c: types.CallbackQuery):
    await c.answer()
    await cmd_rating(c.message)

@router.callback_query(F.data == "cmd_top")
async def cb_cmd_top(c: types.CallbackQuery):
    await c.answer()
    await cmd_top(c.message)

@router.callback_query(F.data == "cmd_support")
async def cb_cmd_support(c: types.CallbackQuery, state: FSMContext):
    await c.answer()
    await cmd_support_start(c.message, state)

@router.callback_query(F.data == "cmd_community")
async def cb_cmd_community(c: types.CallbackQuery):
    await c.answer()
    await cmd_community(c.message)

@router.callback_query(F.data == "cmd_tos")
async def cb_cmd_tos(c: types.CallbackQuery):
    await c.answer()
    await cmd_tos(c.message)

@router.callback_query(F.data == "cmd_bot")
async def cb_cmd_bot(c: types.CallbackQuery):
    await c.answer()
    await cmd_bot(c.message)

@router.callback_query(F.data == "cmd_wallet")
async def cb_cmd_wallet(c: types.CallbackQuery):
    await c.answer()
    await cmd_wallet(c.message)

# --- Обработчики кнопок админ-панели ---
@router.callback_query(F.data == "admin_setrating")
async def cb_admin_setrating(c: types.CallbackQuery, state: FSMContext):
    await c.answer()
    if not _is_admin(c.from_user.id):
        await c.message.answer("❌ У вас нет доступа к этой функции")
        return
    await c.message.answer("👑 Введите TG ID игрока, которому меняем рейтинг:")
    await state.set_state(FSMStates.waiting_for_setrating_id)

@router.callback_query(F.data == "admin_check_player")
async def cb_admin_check_player(c: types.CallbackQuery, state: FSMContext):
    await c.answer()
    if not _is_admin(c.from_user.id):
        await c.message.answer("❌ У вас нет доступа к этой функции")
        return
    await c.message.answer("🕵️‍♂️ Введите TG ID игрока для проверки:")
    await state.set_state(FSMStates.waiting_for_check_player_id)

@router.callback_query(F.data == "admin_ban")
async def cb_admin_ban(c: types.CallbackQuery, state: FSMContext):
    await c.answer()
    if not _is_admin(c.from_user.id):
        await c.message.answer("❌ У вас нет доступа к этой функции")
        return
    await c.message.answer("🚫 Введите TG ID игрока для **перманентного** бана:")
    await state.set_state(FSMStates.waiting_for_ban_id)

@router.callback_query(F.data == "admin_unban")
async def cb_admin_unban(c: types.CallbackQuery, state: FSMContext):
    await c.answer()
    if not _is_admin(c.from_user.id):
        await c.message.answer("❌ У вас нет доступа к этой функции")
        return
    await c.message.answer("✅ Введите TG ID игрока для **полной разблокировки** (сбросит все счетчики):")
    await state.set_state(FSMStates.waiting_for_unban_id)

@router.callback_query(F.data == "admin_re_analyze")
async def cb_admin_re_analyze(c: types.CallbackQuery, state: FSMContext):
    await c.answer()
    if not _is_admin(c.from_user.id):
        await c.message.answer("❌ У вас нет доступа к этой функции")
        return
    await c.message.answer("🔄 Введите ID **матча** для повторного анализа:")
    await state.set_state(FSMStates.waiting_for_re_analyze_id)

@router.callback_query(F.data == "admin_banned_list")
async def cb_admin_banned_list(c: types.CallbackQuery):
    await c.answer()
    if not _is_admin(c.from_user.id):
        await c.message.answer("❌ У вас нет доступа к этой функции")
        return
    conn = await db_connect()
    try:
        rows = await conn.fetch("SELECT tg_id, name FROM users WHERE is_banned=TRUE ORDER BY tg_id")
        if not rows:
            await c.message.answer("📜 Список банов пуст.")
        else:
            lines = ["<b>📜 Список забаненных игроков:</b>\n"]
            for r in rows:
                lines.append(f"• ID <code>{r['tg_id']}</code> ({r['name']})")
            await c.message.answer("\n".join(lines))
    finally:
        await db_release(conn)

@router.callback_query(F.data == "admin_search_banned")
async def cb_admin_search_banned(c: types.CallbackQuery, state: FSMContext):
    await c.answer()
    if not _is_admin(c.from_user.id):
        await c.message.answer("❌ У вас нет доступа к этой функции")
        return
    await c.message.answer("🔍 Введите ID или часть Ника для поиска по **забаненным** игрокам:")
    await state.set_state(FSMStates.waiting_for_search_banned_query)

@router.callback_query(F.data == "admin_audit_cpl")
async def cb_admin_audit_cpl(c: types.CallbackQuery):
    await c.answer()
    if not _is_admin(c.from_user.id):
        await c.message.answer("❌ У вас нет доступа к этой функции")
        return
    conn = await db_connect()
    try:
        rows = await conn.fetch("SELECT tg_id, name, rating, suspicion_score FROM users WHERE is_banned=FALSE AND suspicion_score > 0 ORDER BY suspicion_score DESC LIMIT 10")
        if not rows:
            await c.message.answer("🏆 Топ читеров пуст (нет подозрительных).")
        else:
            lines = ["<b>🏆 Топ-10 подозрительных игроков (не забаненных):</b>\n"]
            for idx, r in enumerate(rows, 1):
                lines.append(f"{idx}. <code>{r['tg_id']}</code> {r['name']} — ELO={r['rating']} — Suspicion={r['suspicion_score']}")
            await c.message.answer("\n".join(lines))
    finally:
        await db_release(conn)

@router.callback_query(F.data == "admin_pending")
async def cb_admin_pending(c: types.CallbackQuery):
    await c.answer()
    if not _is_admin(c.from_user.id):
        await c.message.answer("❌ У вас нет доступа к этой функции")
        return
    conn = await db_connect()
    try:
        deps = await conn.fetch("SELECT * FROM wallet_tx WHERE kind='pending_deposit' AND status='pending' ORDER BY created_at DESC LIMIT 10")
        wds = await conn.fetch("SELECT * FROM wallet_tx WHERE kind='pending_withdraw' AND status='pending' ORDER BY created_at DESC LIMIT 10")
        if not deps and not wds:
            await c.message.answer("⏳ Нет ожидающих заявок.")
        else:
            lines = []
            if deps:
                lines.append("<b>💰 Депозиты (ожидают):</b>")
                for d in deps:
                    lines.append(f"  ID tx={d['id']} user={d['tg_id']} сумма={_to_usd(d['amount_cents'])}")
            if wds:
                lines.append("\n<b>💸 Выводы (ожидают):</b>")
                for w in wds:
                    lines.append(f"  ID tx={w['id']} user={w['tg_id']} сумма={_to_usd(w['amount_cents'])}")
            await c.message.answer("\n".join(lines))
    finally:
        await db_release(conn)

@router.callback_query(F.data == "admin_credit")
async def cb_admin_credit(c: types.CallbackQuery):
    await c.answer()
    if not _is_admin(c.from_user.id):
        await c.message.answer("❌ У вас нет доступа к этой функции")
        return
    await c.message.answer("💳 Используйте команду:\n<code>/credit USER_ID СУММА_USD</code>\nНапример: /credit 123456 10.00")

@router.callback_query(F.data == "admin_setstake")
async def cb_admin_setstake(c: types.CallbackQuery):
    await c.answer()
    if not _is_admin(c.from_user.id):
        await c.message.answer("❌ У вас нет доступа к этой функции")
        return
    await c.message.answer("🎯 Используйте команду:\n<code>/setstake MATCH_ID СУММА_USD</code>\nНапример: /setstake abc123 5.00")

# --- Хэндлеры Кошелька (Wallet) ---

@router.message(Command("wallet"))
async def cmd_wallet(m: types.Message):
    await ensure_user(str(m.from_user.id), m.from_user.full_name) # ❗️ await (OK)
    bal, locked = await get_balance(str(m.from_user.id)) # ❗️ await (OK)
    text = (f"💼 <b>Кошелек</b>\n"
            f"• Баланс: <b>{_to_usd(bal)}</b>\n"
            f"• Заморожено: <b>{_to_usd(locked)}</b>\n\n"
            f"➕ /deposit — пополнить (минимум {_to_usd(MIN_DEPOSIT_CENTS)})\n"
            f"➖ /withdraw — вывести (минимум {_to_usd(MIN_WITHDRAW_CENTS)})\n"
            f"🧾 /tx — последние операции\n\n"
            f"💡 Пополнение и вывод обрабатываются через платёжный сервис.\n"
            f"Создайте заявку, и вам будет предоставлена ссылка для оплаты.")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Пополнить", callback_data="wallet_deposit")],
        [InlineKeyboardButton(text="➖ Вывести", callback_data="wallet_withdraw")],
        [InlineKeyboardButton(text="🧾 Операции", callback_data="wallet_tx")]
    ])
    await m.answer(text, reply_markup=kb)

@router.callback_query(F.data == "wallet_deposit")
async def cb_wallet_deposit(c: types.CallbackQuery, state: FSMContext):
    await cb_wallet_start_deposit(c.message, state)
    await c.answer()

@router.callback_query(F.data == "wallet_withdraw")
async def cb_wallet_withdraw(c: types.CallbackQuery, state: FSMContext):
    await cb_wallet_start_withdraw(c.message, state)
    await c.answer()

@router.callback_query(F.data == "wallet_tx")
async def cb_wallet_tx(c: types.CallbackQuery):
    await cmd_tx(c.message)
    await c.answer()

@router.message(Command("deposit"))
async def cb_wallet_start_deposit(m: types.Message, state: FSMContext):
    await m.answer(f"➕ Введите сумму пополнения в долларах (минимум {_to_usd(MIN_DEPOSIT_CENTS)}). Пример: <code>15</code>")
    await state.set_state(FSMStates.waiting_for_deposit_amount)

@router.message(FSMStates.waiting_for_deposit_amount)
async def on_deposit_amount(m: types.Message, state: FSMContext):
    txt = m.text.strip().replace(",", ".")
    try:
        usd = float(txt)
        cents = int(round(usd * 100))
    except:
        await m.answer("Введите число, например: <code>10</code>")
        return
    if cents < MIN_DEPOSIT_CENTS:
        await m.answer(f"Минимум для пополнения: {_to_usd(MIN_DEPOSIT_CENTS)}")
        return

    user_id = str(m.from_user.id)
    txid = await create_tx(user_id, "deposit", cents, status="pending", comment="payment_pending")
    await state.clear()

    await m.answer(
        f"✅ Заявка на пополнение создана.\n"
        f"ID: <code>{txid}</code>\n"
        f"Сумма: <b>{_to_usd(cents)}</b>\n\n"
        f"🔗 Платёжная ссылка будет отправлена администратором.\n"
        f"После оплаты средства автоматически зачислятся на ваш баланс."
    )

    if ADMIN_TG_ID:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ Зачислить", callback_data=f"adm_dep_ok_{txid}"),
            InlineKeyboardButton(text="❌ Отклонить", callback_data=f"adm_dep_no_{txid}")
        ]])
        await bot.send_message(
            int(ADMIN_TG_ID),
            f"💳 <b>Новая заявка на пополнение</b>\n"
            f"User: <code>{user_id}</code>\n"
            f"Сумма: {_to_usd(cents)}\n"
            f"ID: <code>{txid}</code>\n\n"
            f"👉 Отправьте игроку ссылку на оплату через платёжный сервис",
            reply_markup=kb
        )


@router.message(Command("withdraw"))
async def cb_wallet_start_withdraw(m: types.Message, state: FSMContext):
    bal, locked = await get_balance(str(m.from_user.id)) # ❗️ await (OK)
    await m.answer(f"➖ Введите сумму вывода в долларах (минимум {_to_usd(MIN_WITHDRAW_CENTS)}). Доступно: {_to_usd(bal)}")
    await state.set_state(FSMStates.waiting_for_withdraw_amount)

@router.message(FSMStates.waiting_for_withdraw_amount)
async def on_withdraw_amount(m: types.Message, state: FSMContext):
    user_id = str(m.from_user.id)
    bal, _ = await get_balance(user_id)
    txt = m.text.strip().replace(",", ".")
    try:
        usd = float(txt)
        cents = int(round(usd * 100))
    except:
        await m.answer("Введите число, например: <code>25</code>")
        return
    if cents < MIN_WITHDRAW_CENTS:
        await m.answer(f"Минимум для вывода: {_to_usd(MIN_WITHDRAW_CENTS)}")
        return
    if bal < cents:
        await m.answer("Недостаточно средств на балансе.")
        return

    await state.clear()

    try:
        await wallet_lock(user_id, cents, match_id=None, comment="withdraw_lock")
    except Exception as e:
        await m.answer(f"Ошибка: {e}")
        return

    txid = await create_tx(user_id, "withdraw", cents, status="pending", comment="payout_pending")

    await m.answer(
        f"✅ Заявка на вывод создана.\n"
        f"ID: <code>{txid}</code>\n"
        f"Сумма: <b>{_to_usd(cents)}</b>\n\n"
        f"💰 Средства заморожены на вашем балансе.\n"
        f"Администратор свяжется с вами для уточнения платёжных данных и выполнит вывод."
    )

    if ADMIN_TG_ID:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ Выплачено", callback_data=f"adm_wd_ok_{txid}"),
            InlineKeyboardButton(text="❌ Отклонить", callback_data=f"adm_wd_no_{txid}")
        ]])
        await bot.send_message(
            int(ADMIN_TG_ID),
            f"🏧 <b>Заявка на вывод</b>\n"
            f"User: <code>{user_id}</code>\n"
            f"Сумма: {_to_usd(cents)}\n"
            f"ID: <code>{txid}</code>\n\n"
            f"👉 Свяжитесь с игроком для уточнения платёжных данных и выполните вывод через платёжный сервис",
            reply_markup=kb
        )

@router.message(Command("tx"))
async def cmd_tx(m: types.Message):
    user_id = str(m.from_user.id)
    conn = await db_connect()
    rows = []
    try:
        # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1', .fetchall() -> .fetch()
        rows = await conn.fetch(
            """SELECT id, kind, amount_cents, status, created_at FROM wallet_tx
               WHERE tg_id=$1 ORDER BY created_at DESC LIMIT 10""",
            user_id
        )
    except Exception as e:
        print(f"[TG] Ошибка cmd_tx: {e}")
    finally:
        await db_release(conn)

    if not rows:
        await m.answer("🧾 У вас пока нет операций.")
        return
    lines=["🧾 <b>Последние операции</b>"]
    for r in rows:
        # ❗️ ИЗМЕНЕНИЕ: Форматируем TIMESTAMPTZ
        ts_str = r['created_at'].strftime("%Y-%m-%d %H:%M")
        lines.append(f"• {ts_str} — {r['kind']} — {_to_usd(int(r['amount_cents']))} — <b>{r['status']}</b> (ID: <code>{r['id']}</code>)")
    await m.answer("\n".join(lines))

# --- Хэндлеры Админки Кошелька ---

@router.message(Command("pending"))
async def cmd_pending(m: types.Message):
    if not _is_admin(m.from_user.id): return
    conn = await db_connect()
    rows = []
    try:
        # ❗️ SQL ИЗМЕНЕНИЕ: Убраны from_address и to_address
        rows = await conn.fetch(
            """SELECT id, tg_id, kind, amount_cents, created_at
               FROM wallet_tx WHERE status='pending' ORDER BY created_at ASC LIMIT 20"""
        )
    except Exception as e:
        print(f"[TG] Ошибка cmd_pending: {e}")
    finally:
        await db_release(conn)

    if not rows:
        await m.answer("⏳ В очереди нет заявок.")
        return
    for r in rows:
        txid=r['id']; uid=r['tg_id']; kind=r['kind']; amt=_to_usd(int(r['amount_cents']))
        ts_str = r['created_at'].strftime("%Y-%m-%d %H:%M")
        kb = None
        if kind=="deposit":
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="✅ Зачислить", callback_data=f"adm_dep_ok_{txid}"),
                InlineKeyboardButton(text="❌ Отклонить", callback_data=f"adm_dep_no_{txid}")
            ]])
        elif kind=="withdraw":
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="✅ Выплачено", callback_data=f"adm_wd_ok_{txid}"),
                InlineKeyboardButton(text="❌ Отклонить", callback_data=f"adm_wd_no_{txid}")
            ]])
        await m.answer(f"ID: <code>{txid}</code>\nДата: {ts_str}\nUser: <code>{uid}</code>\nТип: <b>{kind}</b>\nСумма: {amt}", reply_markup=kb)

@router.callback_query(F.data.startswith("adm_dep_ok_"))
async def cb_adm_dep_ok(c: types.CallbackQuery):
    if not _is_admin(c.from_user.id):
        await c.answer("Только для админа", show_alert=True); return
    txid = c.data.split("adm_dep_ok_")[1]

    conn = await db_connect()
    try:
        # ❗️ ИЗМЕНЕНИЕ: Оборачиваем в транзакцию
        async with conn.transaction():
            # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1'
            row = await conn.fetchrow("SELECT tg_id, amount_cents, status FROM wallet_tx WHERE id=$1 FOR UPDATE", txid)
            if not row:
                await c.answer("Не найдено"); return
            if row['status']!="pending":
                await c.answer("Статус не pending"); return

            uid=row['tg_id']; cents=int(row['amount_cents'])
            # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1, $2'
            await conn.execute("UPDATE users SET balance_cents = balance_cents + $1 WHERE tg_id=$2", cents, uid)
            # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1'
            await conn.execute("UPDATE wallet_tx SET status='approved' WHERE id=$1", txid)

        # Если транзакция успешна:
        await c.message.edit_text(c.message.text + "\n\n✅ Одобрено и зачислено")
        try: await bot.send_message(int(uid), f"💳 Пополнение {_to_usd(cents)} одобрено и зачислено.")
        except: pass
        await c.answer("OK")

    except Exception as e:
        print(f"[TG] Ошибка cb_adm_dep_ok: {e}")
        await c.answer(f"Ошибка: {e}", show_alert=True)
    finally:
        await db_release(conn)

@router.callback_query(F.data.startswith("adm_dep_no_"))
async def cb_adm_dep_no(c: types.CallbackQuery):
    if not _is_admin(c.from_user.id):
        await c.answer("Только для админа", show_alert=True); return
    txid = c.data.split("adm_dep_no_")[1]

    conn = await db_connect()
    try:
        # Получаем информацию о транзакции для уведомления пользователя
        row = await conn.fetchrow("SELECT tg_id, amount_cents FROM wallet_tx WHERE id=$1", txid)
        if not row:
            await c.answer("Транзакция не найдена", show_alert=True)
            return

        uid = row['tg_id']
        cents = int(row['amount_cents'])

        # Обновляем статус транзакции
        await conn.execute("UPDATE wallet_tx SET status='rejected' WHERE id=$1 AND status='pending'", txid)
        await c.message.edit_text(c.message.text + "\n\n❌ Отклонено")

        # Отправляем уведомление игроку
        try:
            await bot.send_message(
                int(uid),
                f"⛔️ Запрос на пополнение {_to_usd(cents)} отклонен.\n\n"
                f"Обратитесь к администратору для уточнения."
            )
        except Exception as e:
            print(f"[TG] Не удалось отправить уведомление пользователю {uid}: {e}")

        await c.answer("Отклонено")
    except Exception as e:
        print(f"[TG] Ошибка cb_adm_dep_no: {e}")
        await c.answer(f"Ошибка: {e}", show_alert=True)
    finally:
        await db_release(conn)

# ✅ НОВЫЙ ОБРАБОТЧИК (для кнопок времени /invite)
@router.callback_query(F.data.startswith("invite_time_"))
async def cb_invite_time(c: types.CallbackQuery):
    """
    Ловит выбор времени для /invite и показывает выбор ставки.
    """
    await c.answer()
    time_code = c.data.replace("invite_time_", "")
    user_id = str(c.from_user.id)

    # Показываем выбор ставки (5 фиксированных вариантов + своя ставка)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🆓 Бесплатно", callback_data=f"invite_stake_{time_code}_0")],
        [InlineKeyboardButton(text="💵 $1", callback_data=f"invite_stake_{time_code}_100")],
        [InlineKeyboardButton(text="💰 $5", callback_data=f"invite_stake_{time_code}_500")],
        [InlineKeyboardButton(text="💎 $10", callback_data=f"invite_stake_{time_code}_1000")],
        [InlineKeyboardButton(text="✏️ Своя ставка", callback_data=f"invite_custom_stake_{time_code}")],
        [InlineKeyboardButton(text="🔙 Назад", callback_data="cmd_invite")]
    ])
    await c.message.edit_text("💰 Выберите ставку для игры:", reply_markup=kb)

# ✅ НОВЫЙ ОБРАБОТЧИК: Своя ставка для приглашения
@router.callback_query(F.data.startswith("invite_custom_stake_"))
async def cb_invite_custom_stake(c: types.CallbackQuery, state: FSMContext):
    """Запрашивает ввод пользовательской ставки для приглашения"""
    await c.answer()
    time_code = c.data.replace("invite_custom_stake_", "")

    user_id_str = str(c.from_user.id)
    balance, _ = await get_balance(user_id_str)

    await state.update_data(invite_time_code=time_code)
    await state.set_state(FSMStates.waiting_for_invite_custom_stake)

    await c.message.edit_text(
        f"✏️ <b>Введите свою ставку</b>\n\n"
        f"💼 Ваш баланс: <b>${balance/100:.2f}</b>\n\n"
        f"Введите сумму в долларах (например: 2.50 или 15)\n"
        f"Минимум: $0.50\n"
        f"Максимум: ${balance/100:.2f}\n\n"
        f"Отправьте /cancel для отмены"
    )

@router.message(FSMStates.waiting_for_invite_custom_stake)
async def process_invite_custom_stake(m: types.Message, state: FSMContext):
    """Обрабатывает введенную пользовательскую ставку для приглашения"""
    fsm_data = await state.get_data()
    time_code = fsm_data.get("invite_time_code")

    if not time_code:
        await m.answer("Ошибка: данные приглашения не найдены. Начните заново /invite")
        await state.clear()
        return

    user = m.from_user
    if not user:
        await m.answer("Ошибка идентификации")
        await state.clear()
        return

    user_id_str = str(user.id)
    balance, _ = await get_balance(user_id_str)

    # Парсим ввод пользователя
    try:
        stake_input = m.text.strip().replace('$', '').replace(',', '.')
        stake_usd = float(stake_input)
        stake_cents = int(stake_usd * 100)
    except:
        await m.answer(
            "❌ Неверный формат суммы.\n\n"
            "Пожалуйста, введите число (например: 2.50 или 15)\n"
            "Попробуйте снова через /invite"
        )
        await state.clear()
        return

    # Валидация
    if stake_cents < 50:  # Минимум $0.50
        await m.answer(
            "❌ Минимальная ставка: $0.50\n\n"
            "Попробуйте снова через /invite"
        )
        await state.clear()
        return

    if stake_cents > balance:
        await m.answer(
            f"❌ Недостаточно средств\n\n"
            f"Ставка: ${stake_cents/100:.2f}\n"
            f"Ваш баланс: ${balance/100:.2f}\n\n"
            f"Используйте /deposit для пополнения."
        )
        await state.clear()
        return

    await state.clear()

    # Вызываем основной обработчик создания приглашения
    await m.answer(f"✅ Ставка установлена: ${stake_cents/100:.2f}")

    # Создаем CallbackQuery-подобный объект для повторного использования логики
    class FakeCallbackQuery:
        def __init__(self, message, from_user, data):
            self.message = message
            self.from_user = from_user
            self.data = data
        async def answer(self): pass

    fake_callback = FakeCallbackQuery(m, user, f"invite_stake_{time_code}_{stake_cents}")
    await cb_invite_stake(fake_callback)

@router.callback_query(F.data.startswith("invite_stake_"))
async def cb_invite_stake(c: types.CallbackQuery):
    """Обработчик выбора ставки для приглашения"""
    await c.answer()
    parts = c.data.replace("invite_stake_", "").split("_")
    time_code = "_".join(parts[:-1])
    stake_cents = int(parts[-1])
    user_id = str(c.from_user.id)

    # --- Обновить создание игры с учетом ставки ---
    time_data = {
        "bullet_1_0": (180, 0, "Блиц (3+0)"), # Изменено с "Пуля (1+0)" на "Блиц (3+0)" для соответствия
        "blitz_3_0": (180, 0, "Блиц (3+0)"), # Добавлено для полноты
        "blitz_5_0": (300, 0, "Блиц (5+0)"),
        "rapid_10_0": (600, 0, "Рапид (10+0)"),
        "rapid_15_10": (900, 10, "Рапид (15+10)"),
        "classical_30_0": (1800, 0, "Классика (30+0)")
    }

    if time_code not in time_data:
        await c.message.edit_text("❌ Неверный выбор времени. Попробуйте /invite снова.")
        return

    base_sec, inc_sec, time_name = time_data[time_code]

    # Проверяем баланс если есть ставка
    if stake_cents > 0:
        conn_balance = await db_connect()
        try:
            row = await conn_balance.fetchrow("SELECT balance_cents FROM users WHERE tg_id=$1", user_id)
            balance = int(row['balance_cents']) if row else 0
            if balance < stake_cents:
                await c.message.edit_text(
                    f"❌ Недостаточно средств для ставки ${stake_cents/100:.2f}\n"
                    f"Ваш баланс: ${balance/100:.2f}\n\n"
                    "Пополните кошелек командой /wallet",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text="💰 Кошелек", callback_data="cmd_wallet"),
                         InlineKeyboardButton(text="🔙 Назад", callback_data="cmd_invite")]
                    ])
                )
                return
        finally:
            await db_release(conn_balance)

    # Создаём игру в БД
    match_id = uuid.uuid4().hex[:8]
    black_token = uuid.uuid4().hex
    white_token = uuid.uuid4().hex

    try:
        # Проверяем, нет ли уже активного приглашения от этого игрока
        conn_check = await db_connect()
        try:
            existing = await conn_check.fetchrow(
                "SELECT match_id FROM games WHERE black_tg_id = $1 AND result IS NULL AND white_tg_id IS NULL", # ✅ ИСПРАВЛЕНИЕ: Добавлено white_tg_id IS NULL
                user_id
            )
            if existing:
                await c.message.edit_text(
                    f"⚠️ У вас уже есть активное приглашение (игра {existing['match_id']}).\n"
                    "Дождитесь, пока соперник присоединится, или отмените его командой /cancel.",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text="🔙 Назад", callback_data="cmd_invite")] # Было cmd_start
                    ])
                )
                return
        except Exception as e:
            print(f"[TG] Ошибка /invite check existing: {e}")
        finally:
            await db_release(conn_check)

        conn = await db_connect()
        try:
            await conn.execute(
                """INSERT INTO games
                   (match_id, white_tg_id, black_tg_id, base_sec, inc_sec, fen, stake_cents, white_token, black_token, ts_start)
                   VALUES ($1, NULL, $2, $3, $4, 'startpos', $5, $6, $7, NOW())""",
                match_id, user_id, base_sec, inc_sec, stake_cents, white_token, black_token
            )
        except Exception as e:
             print(f"[TG] Ошибка /invite create game: {e}")
             await c.message.edit_text(f"Ошибка создания игры: {e}")
             return
        finally:
            await db_release(conn)

        # --- Обновить сообщение с информацией о ставке ---
        stake_text = f"💰 Ставка: ${stake_cents/100:.2f}" if stake_cents > 0 else "🎯 Без ставки"
        print(f"[Invite] Игрок {user_id} создал игру {match_id} (играет Черными, время {time_name}, ставка ${stake_cents/100:.2f})")

        invite_link = f"https://t.me/{BOT_USERNAME}?start=join_{white_token}"
        msg = (
            f"✅ Игра создана!\n\n"
            f"🎯 Время: {time_name}\n"
            f"{stake_text}\n"
            f"🎨 Вы играете: Чёрными\n\n"
            f"Отправьте эту ссылку другу:\n{invite_link}\n\n"
            f"Или используйте кнопку ниже:"
        )

        kb_invite = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⚔️ Принять вызов", url=invite_link)]
        ])
        await c.message.edit_text(
            msg,
            reply_markup=kb_invite
        )

        # Отправляем кнопку для создателя игры
        my_color_text = "Черными" # Создатель всегда играет Черными в этом сценарии
        kb_creator_play = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"♟ Играть {my_color_text} (когда друг примет)", url=game_link(match_id, token=white_token))]
        ])
        await c.message.answer("Это ваша кнопка для входа в игру:", reply_markup=kb_creator_play)
    except Exception as e:
        print(f"[TG] Ошибка /invite create: {e}")
        await c.message.edit_text(f"❌ Ошибка создания игры: {e}")

@router.message(Command("new"))
async def cmd_new(m: types.Message, state: FSMContext):
    # --- ❗️ НОВОЕ: ЗАПРОС ВРЕМЕНИ ПЕРЕД СТАВКОЙ ❗️ ---
    user = m.from_user
    if not user:
        await m.answer("Не удалось получить информацию о вас.")
        return

    user_id_str = str(user.id)
    await ensure_user(user_id_str, user.full_name)

    # ✅ ИСПРАВЛЕНИЕ: Нормализуем tg_id для SQL
    user_tg_id = normalize_tg_id(user_id_str)

    # --- (Начало) Блок проверки банов ---
    conn = await db_connect()
    user_data = None
    try:
        # ❗️ ИЗМЕНЕНО: Заодно получаем баланс
        user_data = await conn.fetchrow("SELECT is_banned, temp_banned_until, balance_cents FROM users WHERE tg_id = $1", user_tg_id)
    except Exception as e:
         print(f"[TG] Ошибка /new guard: {e}")
    finally:
        await db_release(conn)

    if user_data:
        if user_data['is_banned'] == 1:
            await m.answer("🚫 Доступ к играм заблокирован **навсегда**.")
            return
        if user_data['temp_banned_until']:
            ban_time = user_data['temp_banned_until']
            if ban_time and datetime.datetime.now(ban_time.tzinfo) < ban_time:
                remaining = ban_time - datetime.datetime.now(ban_time.tzinfo)
                await m.answer(f"🚫 Доступ к играм временно заблокирован.\nОсталось: {str(remaining).split('.')[0]}")
                return
    # --- (Конец) Блок проверки банов ---

    # --- (Начало) Блок очистки старых приглашений/очередей ---
    existing_invite_mid = None
    conn = await db_connect()
    try:
        row = await conn.fetchrow(
            "SELECT match_id FROM games WHERE ((white_tg_id = $1 AND black_tg_id IS NULL) OR (black_tg_id = $2 AND white_tg_id IS NULL)) AND result IS NULL",
            user_tg_id, user_tg_id
        )
        if row:
            existing_invite_mid = row[0]
            await conn.execute("DELETE FROM games WHERE match_id = $1", existing_invite_mid)
            print(f"[New] Автоматически отменено старое приглашение {existing_invite_mid} для {user_id_str}")
    except Exception as e:
         print(f"[TG] Ошибка /new check existing: {e}")
    finally:
        await db_release(conn)

    waiting_pools = await load_waiting_pool()
    for pool, player_data in waiting_pools.items():
        if player_data and player_data.get("user_id") == user.id:
            await m.answer(
                f"⏳ <b>Вы уже в очереди поиска</b>\n\n"
                f"📊 Пул: <code>{pool}</code>\n\n"
                f"Нажмите /cancel для отмены поиска."
            )
            return
    # --- (Конец) Блок очистки ---

    # ✅ НОВОЕ: Показываем выбор КОНТРОЛЯ ВРЕМЕНИ
    kb_buttons = [
        [InlineKeyboardButton(text="🔫 Пуля (1+0)", callback_data="time_bullet_1_0")],
        [InlineKeyboardButton(text="⚡️ Блиц (5+0)", callback_data="time_blitz_5_0")],
        [InlineKeyboardButton(text="⏱ Рапид (10+0)", callback_data="time_rapid_10_0")], # <--- ✅ ИСПРАВЛЕНО ЗДЕСЬ
        [InlineKeyboardButton(text="🧐 Классика (30+0)", callback_data="time_classical_30_0")],
        [InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_matchmaking")]
    ]

    kb = InlineKeyboardMarkup(inline_keyboard=kb_buttons)

    await m.answer(
        "🕒 <b>Выберите контроль времени</b>\n\n"
        "Вы будете подобраны с игроком из той же категории.",
        reply_markup=kb
    )

    # Устанавливаем новый стейт
    await state.set_state(FSMStates.waiting_for_time_control)

# ✅ НОВЫЙ ОБРАБОТЧИК (для кнопок времени)
@router.callback_query(F.data.startswith("time_"), FSMStates.waiting_for_time_control)
async def cb_time_selected(c: types.CallbackQuery, state: FSMContext):
    """Ловит выбор времени и показывает выбор ставки"""
    await c.answer()
    time_control_key = c.data.split("time_")[1]

    # Сохраняем выбор времени в FSM
    await state.update_data(time_control=time_control_key)

    user_id_str = str(c.from_user.id)
    balance, _ = await get_balance(user_id_str)

    # --- Теперь показываем ВЫБОР СТАВКИ (код из старой cmd_new) ---
    stake_options = [
        ("Бесплатно (0)", 0),
        ("$1 ставка", 100),
        ("$5 ставка", 500),
        ("$10 ставка", 1000),
    ]

    kb_buttons = []
    for label, stake_cents in stake_options:
        if stake_cents == 0:
            kb_buttons.append([InlineKeyboardButton(
                text=f"🆓 {label}",
                callback_data=f"stake_{stake_cents}"
            )])
        elif balance >= stake_cents:
            kb_buttons.append([InlineKeyboardButton(
                text=f"💰 {label}",
                callback_data=f"stake_{stake_cents}"
            )])
        else:
            kb_buttons.append([InlineKeyboardButton(
                text=f"🔒 {label} (недостаточно средств)",
                callback_data="insufficient_balance"
            )])

    kb_buttons.append([InlineKeyboardButton(
        text="✏️ Своя ставка",
        callback_data="custom_stake"
    )])

    kb = InlineKeyboardMarkup(inline_keyboard=kb_buttons)

    await c.message.edit_text(
        f"🎯 <b>Выберите ставку для игры</b>\n\n"
        f"💼 Ваш баланс: <b>{_to_usd(balance)}</b>\n\n"
        f"ℹ️ Вы будете подобраны с игроком той же ставки.",
        reply_markup=kb
    )

    # Переводим на следующий стейт
    await state.set_state(FSMStates.waiting_for_stake_selection)

# ✅ НОВЫЙ ОБРАБОТЧИК (для кнопки Отмена)
@router.callback_query(F.data == "cancel_matchmaking", FSMStates.waiting_for_time_control)
async def cb_cancel_matchmaking(c: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await c.message.edit_text("❌ Поиск отменен.")
    await c.answer()

@router.callback_query(F.data.startswith("stake_"), FSMStates.waiting_for_stake_selection)
async def cb_stake_selected(c: types.CallbackQuery, state: FSMContext):
    """Обработка выбора ставки и запуск matchmaking"""

    # ✅ ИЗМЕНЕНО: Получаем time_control из FSM
    fsm_data = await state.get_data()
    time_control_key = fsm_data.get("time_control")

    if not time_control_key:
        await c.answer("Ошибка: контроль времени не найден. Начните заново /new", show_alert=True)
        await state.clear()
        return

    # Извлекаем ставку из callback data
    stake_cents_str = c.data.split("stake_")[1]
    try:
        stake_cents = int(stake_cents_str)
    except:
        await c.answer("Ошибка выбора ставки", show_alert=True)
        return

    user = c.from_user
    if not user:
        await c.answer("Ошибка идентификации", show_alert=True)
        return

    user_id_str = str(user.id)

    # Проверяем баланс для платных игр
    if stake_cents > 0:
        balance, _ = await get_balance(user_id_str)
        if balance < stake_cents:
            await c.answer("❌ Недостаточно средств для этой ставки", show_alert=True)
            await c.message.edit_text(
                f"💼 Недостаточно средств!\n\n"
                f"Необходимо: ${stake_cents/100:.2f}\n"
                f"Ваш баланс: ${balance/100:.2f}\n\n"
                f"Используйте /deposit для пополнения."
            )
            await state.clear() # Очищаем стейт, так как FSM завершен
            return

    await state.clear() # Очищаем FSM

    # ✅ ИЗМЕНЕНО: Передаем time_control_key в функцию
    await c.answer(f"✅ Ставка: ${stake_cents/100:.2f}")
    # Убираем старое сообщение с кнопками
    await c.message.delete()
    await start_matchmaking_with_stake(c.message, user, user_id_str, stake_cents, time_control_key)

@router.callback_query(F.data == "insufficient_balance")
async def cb_insufficient_balance(c: types.CallbackQuery):
    """Уведомление о недостатке средств"""
    await c.answer("Недостаточно средств для этой ставки. Пополните баланс через /deposit", show_alert=True)

# ✅ НОВОЕ: Обработчик для кнопки "Своя ставка"
@router.callback_query(F.data == "custom_stake")
async def cb_custom_stake(c: types.CallbackQuery, state: FSMContext):
    """Запрашивает ввод пользовательской ставки"""
    await c.answer()

    user = c.from_user
    if not user:
        await c.message.answer("Ошибка идентификации")
        return

    user_id_str = str(user.id)
    balance, _ = await get_balance(user_id_str)

    await c.message.answer(
        f"✏️ <b>Введите свою ставку</b>\n\n"
        f"💼 Ваш баланс: <b>${balance/100:.2f}</b>\n\n"
        f"Введите сумму в долларах (например: 2.50 или 15)\n"
        f"Минимум: $0.50\n"
        f"Максимум: ${balance/100:.2f}\n\n"
        f"Отправьте /cancel для отмены"
    )

    await state.set_state(FSMStates.waiting_for_custom_stake)

@router.message(FSMStates.waiting_for_custom_stake)
async def process_custom_stake(m: types.Message, state: FSMContext):
    """Обрабатывает введенную пользовательскую ставку"""

    # ✅ ИЗМЕНЕНО: Получаем time_control из FSM
    fsm_data = await state.get_data()
    time_control_key = fsm_data.get("time_control")

    if not time_control_key:
        await m.answer("Ошибка: контроль времени не найден. Начните заново /new")
        await state.clear()
        return

    await state.clear()

    user = m.from_user
    if not user:
        await m.answer("Ошибка идентификации")
        return

    user_id_str = str(user.id)
    balance, _ = await get_balance(user_id_str)

    # Парсим ввод пользователя
    try:
        stake_input = m.text.strip().replace('$', '').replace(',', '.')
        stake_usd = float(stake_input)
        stake_cents = int(stake_usd * 100)
    except:
        await m.answer(
            "❌ Неверный формат суммы.\n\n"
            "Пожалуйста, введите число (например: 2.50 или 15)\n"
            "Попробуйте снова через /new" # было /play
        )
        return

    # Валидация
    if stake_cents < 50: # Минимум $0.50
        await m.answer(
            "❌ Минимальная ставка: $0.50\n\n"
            "Попробуйте снова через /new" # было /play
        )
        return

    if stake_cents > balance:
        await m.answer(
            f"❌ Недостаточно средств\n\n"
            f"Ставка: ${stake_cents/100:.2f}\n"
            f"Ваш баланс: ${balance/100:.2f}\n\n"
            f"Используйте /deposit для пополнения."
        )
        return

    # ✅ ИЗМЕНЕНО: Передаем time_control_key в функцию
    await m.answer(f"✅ Ставка установлена: ${stake_cents/100:.2f}")
    await start_matchmaking_with_stake(m, user, user_id_str, stake_cents, time_control_key)

# ✅ ИЗМЕНЕНО: Добавлен 'time_control_key'
async def start_matchmaking_with_stake(message: types.Message, user: types.User, user_id_str: str, stake_cents: int, time_control_key: str):
    """
    ✅ НОВОЕ: Запускает matchmaking с учетом ставки И ВРЕМЕНИ.
    Игроки подбираются только с той же ставкой и временем.
    """
    user_rating = await get_rating(user_id_str)
    rating_pool = get_rating_pool(user_rating)

    # ✅ ИЗМЕНЕНО: Создаем комбинированный pool_key: "rating_pool_time_stake"
    pool_key = f"{rating_pool}_{time_control_key}_{stake_cents}"

    waiting_pools = await load_waiting_pool()
    opponent_data = waiting_pools.get(pool_key)

    if not opponent_data:
        # --- (Начало) Код постановки в очередь ---
        def _to_usd(cents):
            return f"${cents / 100:.2f}"

        stake_info = "🆓 Бесплатная игра" if stake_cents == 0 else f"💰 Ставка: {_to_usd(stake_cents)}"

        # ✅ ИЗМЕНЕНО: Добавляем инфо о времени
        time_info_map = {
            "bullet_1_0": "🔫 Пуля (1+0)",
            "blitz_5_0": "⚡️ Блиц (5+0)",
            "rapid_10_0": "⏱ Рапид (10+0)",
            "classical_30_0": "🧐 Классика (30+0)"
        }
        time_info = time_info_map.get(time_control_key, time_control_key)

        queue_message = await message.answer(
            f"🔍 <b>Поиск соперника...</b>\n\n"
            f"⭐️ Ваш рейтинг: <code>{user_rating}</code>\n"
            f"📊 Пул: <code>{rating_pool}</code>\n"
            f"🕒 {time_info}\n" # ✅ ДОБАВЛЕНО
            f"💵 {stake_info}\n\n"
            f"⏱ Ищу достойного противника для вас!\n\n"
            f"💡 Нажмите /cancel для отмены"
        )

        waiting_pools[pool_key] = {
            "user_id": user.id,
            "user_fullname": user.full_name,
            "user_username": user.username,
            "chat_id": queue_message.chat.id,
            "message_id": queue_message.message_id,
            "stake_cents": stake_cents,
            "time_control_key": time_control_key # ✅ ДОБАВЛЕНО
        }
        await save_waiting_pool(waiting_pools)

        print(f"[Matchmaking] Игрок {user.id} (рейтинг {user_rating}, ставка ${stake_cents/100:.2f}, время {time_control_key}) встал в очередь (пул: {pool_key}).")
        return
        # --- (Конец) Код постановки в очередь ---

    # --- (Начало) Код, если соперник найден ---
    print(f"[Matchmaking] Игрок {user.id} (рейтинг {user_rating}, ставка ${stake_cents/100:.2f}) нашел соперника в пуле {pool_key}.")
    temp_message_p2 = await message.answer("⌛️ Соперник найден! Создаю игру...")

    opponent_user_id = opponent_data["user_id"]
    opponent_username = opponent_data["user_username"]
    opponent_fullname = opponent_data["user_fullname"]
    opponent_chat_id = opponent_data["chat_id"]
    opponent_message_id = opponent_data["message_id"]

    # ✅ ИЗМЕНЕНО: Достаем time_control_key из данных оппонента
    opponent_time_control_key = opponent_data.get("time_control_key", time_control_key)

    waiting_pools[pool_key] = None
    await save_waiting_pool(waiting_pools)

    # ... (Код назначения цветов - без изменений) ...
    if random.choice([True, False]):
        white_user_id = user_id_str
        black_user_id = str(opponent_user_id)
        white_user_name = user.full_name
        black_user_name = opponent_fullname
        white_token = uuid.uuid4().hex
        black_token = uuid.uuid4().hex
        white_msg_to_edit = temp_message_p2
        black_chat_id = opponent_chat_id
        black_message_id = opponent_message_id
        black_msg_to_edit = None
    else:
        white_user_id = str(opponent_user_id)
        black_user_id = user_id_str
        white_user_name = opponent_fullname
        black_user_name = user.full_name
        white_token = uuid.uuid4().hex
        black_token = uuid.uuid4().hex
        white_msg_to_edit = None
        white_chat_id = opponent_chat_id
        white_message_id = opponent_message_id
        black_msg_to_edit = temp_message_p2

    mid = uuid.uuid4().hex[:8]

    # ✅ ИЗМЕНЕНО: Получаем base_sec и inc_sec из конфига
    from app.core.config import TIME_CONTROLS, DEFAULT_GAME_TIME_SECONDS, DEFAULT_INCREMENT_SECONDS
    base_sec, inc_sec = TIME_CONTROLS.get(opponent_time_control_key, (DEFAULT_GAME_TIME_SECONDS, DEFAULT_INCREMENT_SECONDS))

    # ✅ ИСПРАВЛЕНИЕ: Нормализуем tg_id для SQL
    white_tg_id = normalize_tg_id(white_user_id)
    black_tg_id = normalize_tg_id(black_user_id)

    conn = await db_connect()
    try:
        await conn.execute(
            """INSERT INTO games(match_id, white_tg_id, black_tg_id, base_sec, inc_sec, fen, stake_cents, white_token, black_token)
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)""",
            mid, white_tg_id, black_tg_id, base_sec, inc_sec, 'startpos', stake_cents, white_token, black_token
        )
    except Exception as e:
         print(f"[TG] Ошибка создания игры: {e}")
         await message.answer(f"Ошибка создания игры: {e}")
         return
    finally:
        await db_release(conn)

    # Создаём Match объект и добавляем в память
    new_match = Match(mid=mid, base_sec=base_sec, inc_sec=inc_sec)
    new_match.white_tg = white_tg_id
    new_match.black_tg = black_tg_id
    # Добавляем игру в словарь активных игр (для дальнейшего управления)
    from app.handlers.web_handlers import ACTIVE_MATCHES_IN_MEMORY
    ACTIVE_MATCHES_IN_MEMORY[mid] = new_match

    print(f"[MatchMaking] Игра {mid} создана: {white_user_id} (W) vs {black_user_id} (B), ставка: ${stake_cents/100:.2f}, время: {base_sec}+{inc_sec}")

    # ✅ НОВОЕ: Сохраняем информацию о подтверждении матча в Redis
    from app.instances import redis as redis_client
    match_confirm_key = f"match_confirm:{mid}"
    match_confirm_data = {
        "white_id": white_user_id,
        "black_id": black_user_id,
        "white_confirmed": False,
        "black_confirmed": False,
        "white_token": white_token,
        "black_token": black_token,
        "stake_cents": stake_cents,
        "created_at": time.time()
    }
    await redis_client.setex(match_confirm_key, 300, json.dumps(match_confirm_data))  # 5 минут на подтверждение

    # Отправляем уведомления игроков с кнопками подтверждения
    def _to_usd(cents):
        return f"${cents / 100:.2f}"

    stake_info = f"💰 Ставка: {_to_usd(stake_cents)} (банк: {_to_usd(stake_cents * 2)})" if stake_cents > 0 else "🆓 Бесплатная игра"

    # ✅ НОВОЕ: Кнопки подтверждения вместо прямой ссылки
    kb_confirm = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Согласен играть", callback_data=f"match_confirm_{mid}")],
        [InlineKeyboardButton(text="❌ Отклонить", callback_data=f"match_decline_{mid}")]
    ])

    try:
        if white_msg_to_edit:
            await bot.edit_message_text(
                f"⚔️ <b>Соперник найден!</b>\n\n"
                f"👤 Противник: {black_user_name}\n"
                f"🎨 Ваш цвет: <b>Белые</b>\n"
                f"{stake_info}\n"
                f"🆔 ID партии: <code>{mid}</code>\n\n"
                f"⏰ Подтвердите участие в течение 5 минут:",
                chat_id=white_msg_to_edit.chat.id, 
                message_id=white_msg_to_edit.message_id, 
                reply_markup=kb_confirm
            )
        else:
            await bot.send_message(
                white_chat_id,
                f"⚔️ <b>Соперник найден!</b>\n\n"
                f"👤 Противник: {black_user_name}\n"
                f"🎨 Ваш цвет: <b>Белые</b>\n"
                f"{stake_info}\n"
                f"🆔 ID партии: <code>{mid}</code>\n\n"
                f"⏰ Подтвердите участие в течение 5 минут:",
                reply_markup=kb_confirm
            )
            try:
                await bot.delete_message(chat_id=white_chat_id, message_id=white_message_id)
            except:
                pass
    except Exception as e:
        print(f"[TG Error] Не смог уведомить Белых ({white_user_id}): {e}")

    try:
        if black_msg_to_edit:
            await bot.edit_message_text(
                f"⚔️ <b>Соперник найден!</b>\n\n"
                f"👤 Противник: {white_user_name}\n"
                f"🎨 Ваш цвет: <b>Чёрные</b>\n"
                f"{stake_info}\n"
                f"🆔 ID партии: <code>{mid}</code>\n\n"
                f"⏰ Подтвердите участие в течение 5 минут:",
                chat_id=black_msg_to_edit.chat.id, 
                message_id=black_msg_to_edit.message_id, 
                reply_markup=kb_confirm
            )
        else:
            await bot.send_message(
                black_chat_id,
                f"⚔️ <b>Соперник найден!</b>\n\n"
                f"👤 Противник: {white_user_name}\n"
                f"🎨 Ваш цвет: <b>Чёрные</b>\n"
                f"{stake_info}\n"
                f"🆔 ID партии: <code>{mid}</code>\n\n"
                f"⏰ Подтвердите участие в течение 5 минут:",
                reply_markup=kb_confirm
            )
            try:
                await bot.delete_message(chat_id=black_chat_id, message_id=black_message_id)
            except:
                pass
    except Exception as e:
        print(f"[TG Error] Не смог уведомить Черных ({black_user_id}): {e}")
    # --- (Конец) Код, если соперник найден ---


@router.message(Command("bot"))
async def cmd_bot(m: types.Message):
    """Команда /bot - Игра с компьютером"""
    user = m.from_user
    if not user:
        await m.answer("Не удалось получить информацию о вас.")
        return

    user_id_str = str(user.id)
    await ensure_user(user_id_str, user.full_name)

    # Проверка на бан
    # ✅ ИСПРАВЛЕНИЕ: Нормализуем tg_id для SQL
    user_tg_id = normalize_tg_id(user_id_str)

    conn = await db_connect()
    user_data = None
    try:
        user_data = await conn.fetchrow("SELECT is_banned, temp_banned_until FROM users WHERE tg_id = $1", user_tg_id)
    except Exception as e:
        print(f"[TG] Ошибка /bot guard: {e}")
    finally:
        await db_release(conn)

    if user_data:
        if user_data['is_banned'] == 1:
            await m.answer("🚫 Доступ к играм заблокирован **навсегда**.")
            return
        if user_data['temp_banned_until']:
            ban_time = user_data['temp_banned_until']
            if ban_time and datetime.datetime.now(ban_time.tzinfo) < ban_time:
                remaining = ban_time - datetime.datetime.now(ban_time.tzinfo)
                await m.answer(f"🚫 Доступ к играм временно заблокирован.\nОсталось: {str(remaining).split('.')[0]}")
                return

    # Создаем игру с ботом
    mid = uuid.uuid4().hex[:8]
    white_token = uuid.uuid4().hex
    black_token = uuid.uuid4().hex

    # Игрок всегда играет белыми, бот - черными
    white_user_id = user_id_str
    black_user_id = "BOT"  # Специальный ID для бота

    # ✅ ИСПРАВЛЕНИЕ: Нормализуем tg_id для SQL
    white_tg_id = normalize_tg_id(white_user_id)
    black_tg_id = "BOT"  # Сохраняем "BOT" как есть для совместимости с results table (NOT NULL constraint)

    conn = await db_connect()
    try:
        await conn.execute(
            """
            INSERT INTO games(match_id, white_tg_id, black_tg_id, base_sec, inc_sec, fen, stake_cents, white_token, black_token, is_bot_game)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
            ON CONFLICT (match_id) DO NOTHING
            """,
            mid, white_tg_id, black_tg_id, DEFAULT_GAME_TIME_SECONDS, DEFAULT_INCREMENT_SECONDS, 'startpos', 0, white_token, black_token, True
        )
        print(f"[Bot Game] Игра {mid} создана: {white_user_id} (Игрок) vs BOT")
    except Exception as e:
        print(f"[TG] Ошибка /bot create game: {e}")
        await m.answer(f"⚠️ Ошибка создания игры с ботом. Возможно нужно добавить колонку is_bot_game в БД.")
        return
    finally:
        await db_release(conn)

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🤖 Играть с Ботом", url=game_link(mid, token=white_token))]
    ])

    await m.answer(
        f"🤖 **Игра с компьютером создана!**\n\n"
        f"🎮 Вы играете **белыми**\n"
        f"🤖 Противник: **Stockfish Bot**\n"
        f"🆔 ID партии: <code>{mid}</code>\n\n"
        f"💡 Это тренировочный режим - ставки не работают",
        reply_markup=kb
    )

@router.message(Command("cancel"))
async def cmd_cancel(m: types.Message, state: FSMContext):
    """Отмена текущего действия или поиска игры"""
    current_state = await state.get_state()
    if current_state is not None:
        await state.clear()
        await m.answer("Действие отменено.")
        return

    user = m.from_user
    if not user:
        await m.answer("Не удалось получить информацию о вас.")
        return

    user_id_str = str(user.id)

    waiting_pools = await load_waiting_pool()
    found_in_pool = None
    player_data_to_clear = None

    for pool, player_data in waiting_pools.items():
        if player_data and player_data["user_id"] == user.id:
            found_in_pool = pool
            player_data_to_clear = player_data
            break

    if found_in_pool:
        queue_message_id = player_data_to_clear["message_id"]
        queue_chat_id = player_data_to_clear["chat_id"]

        waiting_pools[found_in_pool] = None
        await save_waiting_pool(waiting_pools)

        print(f"[Matchmaking] Игрок {user_id_str} отменил поиск (пул: {found_in_pool}).")
        await m.answer("✅ Поиск отменен.")
        try:
            await bot.edit_message_text("❌ Поиск отменен.", chat_id=queue_chat_id, message_id=queue_message_id, reply_markup=None)
        except Exception as e:
            print(f"[TG Error] Не смог отредактировать старое сообщение об отмене: {e}")
        return

    invite_mid_to_cancel = None
    conn = await db_connect()
    try:
        row = await conn.fetchrow(
            "SELECT match_id FROM games WHERE ((white_tg_id = $1 AND black_tg_id IS NULL) OR (black_tg_id = $2 AND white_tg_id IS NULL)) AND result IS NULL",
            user_id_str, user_id_str
        )
        if row:
            invite_mid_to_cancel = row[0]
            await conn.execute("DELETE FROM games WHERE match_id = $1", invite_mid_to_cancel)
    except Exception as e:
        print(f"[TG] Ошибка /cancel delete invite: {e}")
    finally:
        await db_release(conn)

    if invite_mid_to_cancel:
        await delete_game_state(invite_mid_to_cancel)
        print(f"[Invite] Игрок {user_id_str} отменил свое приглашение {invite_mid_to_cancel}.")
        await m.answer(f"✅ Ваше приглашение в игру (ID: `{invite_mid_to_cancel}`) отменено.")
        return

    await m.answer("Вы не находитесь в очереди и у вас нет активных приглашений.")

# --- Хэндлеры Игры (внутри игры) ---

# --- Хэндлеры для /check_player (админская команда) ---
@router.message(Command("check_player"))
async def cmd_check_player_start(m: types.Message, state: FSMContext):
    if not _is_admin(m.from_user.id): return
    await m.answer("🕵️‍♂️ Введите TG ID игрока для проверки:")
    await state.set_state(FSMStates.waiting_for_check_player_id)

@router.message(FSMStates.waiting_for_check_player_id)
async def cmd_check_player_receive_id(m: types.Message, state: FSMContext):
    await state.clear()

    # ✅ ИСПРАВЛЕНИЕ: Нормализуем tg_id для SQL (сохраняем raw для отображения)
    raw_target_id = m.text.strip()
    target_tg_id = normalize_tg_id(raw_target_id, allow_bot=True)

    conn = await db_connect()
    try:
        # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1'
        user_row = await conn.fetchrow("SELECT * FROM users WHERE tg_id=$1", target_tg_id)
        if not user_row:
            await m.answer(f"Игрок с ID <code>{raw_target_id}</code> не найден в базе.")
            await db_release(conn)
            return

        # ❗️ ИЗМЕНЕНИЕ: Передаем normalized tg_id
        avg_cpl, game_count = await _get_player_cpl_stats(conn, target_tg_id) # ❗️ await (OK)
        text = (
            f"🕵️‍♂️ **Досье на игрока:** <code>{raw_target_id}</code>\n"
            f"**Ник:** {user_row['name']}\n"
            f"**Текущий Рейтинг:** {user_row['rating']} ELO\n\n"
        )
        ban_status = "✅ Активен"
        if user_row['is_banned'] == 1:
            ban_status = "🚫 **ЗАБЛОКИРОВАН (НАВСЕГДА)**"
        elif user_row['temp_banned_until']:
            # ❗️ ИЗМЕНЕНИЕ: PostgreSQL возвращает datetime.datetime
            ban_time = user_row['temp_banned_until']
            if ban_time and datetime.datetime.now(ban_time.tzinfo) < ban_time: # ❗️ Сравниваем с учетом таймзоны
                remaining = ban_time - datetime.datetime.now(ban_time.tzinfo)
                ban_status = f"⚠️ **ВРЕМЕННО ЗАБАНЕН** (до {str(remaining).split('.')[0]})"
        text += (
            f"**Статус:** {ban_status}\n"
            f"**Счетчик CPL:** {user_row['suspicion_score']} / {SUSPICION_SCORE_BAN_THRESHOLD}\n"
            f"**Счетчик Штрафов (Stall):** {user_row['temp_ban_count']} (из 3)\n\n"
        )
        text += "📊 **Статистика Анти-Чита (CPL):**\n"
        if game_count > 0 and avg_cpl is not None:
            cpl_verdict = "Норма"
            if avg_cpl < 20: cpl_verdict = "🚩 **ЭКСТРЕМАЛЬНО НИЗКИЙ!**"
            elif avg_cpl < 35: cpl_verdict = "🚩 **Очень Низкий**"
            elif avg_cpl < 50: cpl_verdict = "Подозрительно"
            text += (
                f"• **Игр проанализировано:** {game_count}\n"
                f"• **Средний CPL:** **{avg_cpl:.2f}**\n"
                f"• **Вердикт:** {cpl_verdict}\n\n"
            )
        else:
            text += "• *Нет проанализированных игр.*\n\n"

        text += "⏳ **Анализ последней игры (CPL/Время):**\n"
        # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1, $2'
        last_game_row = await conn.fetchrow(
            """
            SELECT g.match_id FROM games g
            JOIN analysis_queue a ON g.match_id = a.match_id
            WHERE (g.white_tg_id = $1 OR g.black_tg_id = $2) AND a.status = 'done'
            ORDER BY g.ts_end DESC
            LIMIT 1
            """,
            target_tg_id, target_tg_id
        )

        if not last_game_row:
            text += "• *Нет записей.*\n"
        else:
            last_match_id = last_game_row['match_id']
            text += f"Матч: <code>{last_match_id}</code>\n"

            # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1, $2'
            moves = await conn.fetch(
                "SELECT move_number, color, move_san, duration_ms, cpl FROM game_moves WHERE match_id = $1 AND tg_id = $2 ORDER BY move_id ASC",
                last_match_id, target_tg_id
            )
            if not moves:
                text += "• *Нет данных о ходах.*\n"
            else:
                for move in moves:
                    cpl_text = f"{move['cpl']:.0f}" if move['cpl'] is not None else "N/A"
                    ms_text = f"{move['duration_ms']/1000.0:.1f}s"
                    text += f"    • {move['move_number']}{'.' if move['color'] == 'w' else '...'} {move['move_san']} (CPL: {cpl_text}) - **{ms_text}**\n"

        await m.answer(text)
    except Exception as e:
        await m.answer(f"Ошибка получения досье: {e}")
    finally:
        if conn: await db_release(conn)

@router.message(Command("ban"))
async def cmd_ban_start(m: types.Message, state: FSMContext):
    if not _is_admin(m.from_user.id): return
    await m.answer("🚫 Введите TG ID игрока для **перманентного** бана:")
    await state.set_state(FSMStates.waiting_for_ban_id)

@router.message(FSMStates.waiting_for_ban_id)
async def cmd_ban_receive_id(m: types.Message, state: FSMContext):
    await state.clear()
    target_id = m.text.strip()

    # ✅ ИСПРАВЛЕНИЕ: Нормализуем tg_id для SQL
    target_tg_id = normalize_tg_id(target_id)

    conn = await db_connect()
    try:
        # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1'
        status_str = await conn.execute("UPDATE users SET is_banned = 1 WHERE tg_id = $1", target_tg_id)
        rowcount = 0
        if status_str and status_str.startswith("UPDATE"):
             rowcount = int(status_str.split()[-1])

        if rowcount > 0:
            await m.answer(f"🚫 Игрок <code>{target_id}</code> **заблокирован (навсегда)**.")
        else:
            await m.answer(f"Игрок <code>{target_id}</code> не найден.")
    except Exception as e:
        await m.answer(f"Ошибка: {e}")
    finally:
        if conn: await db_release(conn)

@router.message(Command("unban"))
async def cmd_unban_start(m: types.Message, state: FSMContext):
    if not _is_admin(m.from_user.id): return
    await m.answer("✅ Введите TG ID игрока для **полной разблокировки** (сбросит все счетчики):")
    await state.set_state(FSMStates.waiting_for_unban_id)

@router.message(FSMStates.waiting_for_unban_id)
async def cmd_unban_receive_id(m: types.Message, state: FSMContext):
    await state.clear()
    target_id = m.text.strip()

    # ✅ ИСПРАВЛЕНИЕ: Нормализуем tg_id для SQL
    target_tg_id = normalize_tg_id(target_id)

    conn = await db_connect()
    try:
        # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1', temp_banned_until = NULL
        status_str = await conn.execute(
            "UPDATE users SET is_banned = 0, suspicion_score = 0, temp_ban_count = 0, temp_banned_until = NULL WHERE tg_id = $1",
            target_tg_id
        )
        rowcount = 0
        if status_str and status_str.startswith("UPDATE"):
             rowcount = int(status_str.split()[-1])

        if rowcount > 0:
            await m.answer(f"✅ Игрок <code>{target_id}</code> **полностью разблокирован**. Все счетчики сброшены.")
        else:
            await m.answer(f"Игрок <code>{target_id}</code> не найден.")
    except Exception as e:
        await m.answer(f"Ошибка: {e}")
    finally:
        if conn: await db_release(conn)

@router.message(Command("re_analyze"))
async def cmd_re_analyze_start(m: types.Message, state: FSMContext):
    if not _is_admin(m.from_user.id): return
    await m.answer("🔄 Введите ID **матча** для повторного анализа:")
    await state.set_state(FSMStates.waiting_for_re_analyze_id)

@router.message(FSMStates.waiting_for_re_analyze_id)
async def cmd_re_analyze_receive_id(m: types.Message, state: FSMContext):
    await state.clear()
    target_id = m.text.strip()
    conn = await db_connect()
    try:
        # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1'
        status_str = await conn.execute("UPDATE analysis_queue SET status = 'pending' WHERE match_id = $1", target_id)
        rowcount = 0
        if status_str and status_str.startswith("UPDATE"):
             rowcount = int(status_str.split()[-1])

        if rowcount > 0:
            await m.answer(f"🔄 Матч <code>{target_id}</code> отправлен на **повторный анализ**.")
        else:
            await m.answer(f"Матч <code>{target_id}</code> не найден в очереди анализа.")
    except Exception as e:
        await m.answer(f"Ошибка: {e}")
    finally:
        if conn: await db_release(conn)

@router.message(Command("search_banned"))
async def cmd_search_banned_start(m: types.Message, state: FSMContext):
    if not _is_admin(m.from_user.id): return
    await m.answer("🔍 Введите ID или часть Ника для поиска по **забаненным** игрокам:")
    await state.set_state(FSMStates.waiting_for_search_banned_query)

@router.message(FSMStates.waiting_for_search_banned_query)
async def cmd_search_banned_receive_query(m: types.Message, state: FSMContext):
    await state.clear()
    query = m.text.strip()
    conn = await db_connect()
    try:
        search_query = f"%{query}%"
        # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1, $2'
        found_users = await conn.fetch(
            "SELECT tg_id, name, rating, suspicion_score FROM users WHERE is_banned = 1 AND (tg_id = $1 OR name LIKE $2)",
            query, search_query
        )
        text = f"🔍 **Результаты поиска по банам (по '{query}')**\n\n"
        if not found_users:
            text += "• *Ничего не найдено.*\n"
        else:
            for user in found_users:
                text += (
                    f"• `{user['tg_id']}` - {user['name'] or 'Без имени'} ({user['rating']} ELO) - CPL Score: {user['suspicion_score']}\n"
                )
        text += f"\nИспользуйте <code>/banned_list {page + 1}</code> для след. страницы."
        await m.answer(text)
    except Exception as e:
        await m.answer(f"Ошибка: {e}")
    finally:
        if conn: await db_release(conn)

@router.message(Command("setrating"))
async def cmd_set_rating_start(m: types.Message, state: FSMContext):
    if not _is_admin(m.from_user.id):
        print(f"[ADMIN] User {m.from_user.id} не является админом")
        return
    print(f"[ADMIN] cmd_set_rating_start вызван для {m.from_user.id}")
    try:
        await m.answer("👑 Введите TG ID игрока, которому меняем рейтинг:")
        await state.set_state(FSMStates.waiting_for_setrating_id)
        print(f"[ADMIN] Сообщение отправлено, FSM состояние установлено")
    except Exception as e:
        print(f"[ADMIN ERROR] Ошибка в cmd_set_rating_start: {e}")
        import traceback
        traceback.print_exc()

@router.message(FSMStates.waiting_for_setrating_id)
async def handle_setrating_id(m: types.Message, state: FSMContext):
    target_id = m.text.strip()
    await state.update_data(target_id=target_id)
    await m.answer(f"✅ ID <code>{target_id}</code> принят. Теперь введите **новый рейтинг** (только цифры):")
    await state.set_state(FSMStates.waiting_for_setrating_rating)

@router.message(FSMStates.waiting_for_setrating_rating)
async def handle_setrating_rating(m: types.Message, state: FSMContext):
    data = await state.get_data()
    target_id = data.get('target_id')
    new_rating_str = m.text.strip()
    await state.clear()

    if not target_id:
        await m.answer("Ошибка: ID игрока был потерян. Попробуйте /setrating заново.")
        return

    try:
        new_rating = int(new_rating_str)
    except ValueError:
        await m.answer("Ошибка. Рейтинг должен быть числом. Действие отменено.")
        return

    try:
        await set_rating(target_id, new_rating) # ❗️ await (OK)
        updated_rating = await get_rating(target_id) # ❗️ await (OK)
        await m.answer(f"✅ Готово.\nРейтинг для <code>{target_id}</code> теперь <b>{updated_rating}</b>.")
        print(f"[Admin] {m.from_user.id} установил рейтинг {new_rating} для {target_id}.")
    except Exception as e:
        await m.answer(f"Произошла ошибка базы данных: {e}")

@router.message(Command("banned_list"))
async def cmd_banned_list(m: types.Message, command: CommandObject):
    if not _is_admin(m.from_user.id): return
    conn = await db_connect()
    try:
        page = 1
        if command.args:
            try: page = int(str(command.args))
            except: page = 1
        limit = 20
        offset = (page - 1) * limit

        total_banned_row = await conn.fetchrow("SELECT COUNT(*) as total FROM users WHERE is_banned = 1")
        total_banned = total_banned_row['total']
        total_pages = math.ceil(total_banned / limit)

        # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1, $2'
        banned_users = await conn.fetch(
            "SELECT tg_id, name, rating, suspicion_score FROM users WHERE is_banned = 1 ORDER BY rating DESC LIMIT $1 OFFSET $2",
            limit, offset
        )
        text = f"🚫 **Заблокированные игроки (Стр. {page} / {total_pages})**\nВсего: {total_banned}\n\n"
        if not banned_users:
            text += "• *Список пуст.*\n"
        else:
            for i, user in enumerate(banned_users):
                text += (
                    f"{offset + i + 1}. `{user['tg_id']}`\n"
                    f"    • {user['name'] or 'Без имени'} ({user['rating']} ELO)\n"
                    f"    • CPL Score: {user['suspicion_score']}\n"
                )
        text += f"\nИспользуйте <code>/banned_list {page + 1}</code> для след. страницы."
        await m.answer(text)
    except Exception as e:
        await m.answer(f"Ошибка: {e}")
    finally:
        if conn: await db_release(conn)

@router.message(Command("audit_cpl"))
async def cmd_audit_cpl(m: types.Message, command: CommandObject):
    if not _is_admin(m.from_user.id): return
    conn = await db_connect()
    try:
        limit = 10
        if command.args:
            try: limit = int(str(command.args))
            except: limit = 10

        # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1'
        suspicious_users = await conn.fetch(
            """
            WITH PlayerCPLs AS (
                SELECT g.white_tg_id as tg_id, a.white_cpl as player_cpl FROM games g
                JOIN analysis_queue a ON g.match_id = a.match_id
                WHERE a.status = 'done' AND a.white_cpl IS NOT NULL
                UNION ALL
                SELECT g.black_tg_id as tg_id, a.black_cpl as player_cpl FROM games g
                JOIN analysis_queue a ON g.match_id = a.match_id
                WHERE a.status = 'done' AND a.black_cpl IS NOT NULL
            ),
            PlayerStats AS (
                SELECT tg_id, AVG(player_cpl) as avg_cpl, COUNT(tg_id) as game_count
                FROM PlayerCPLs GROUP BY tg_id
            )
            SELECT u.tg_id, u.name, u.rating, u.is_banned, ps.avg_cpl, ps.game_count
            FROM PlayerStats ps
            JOIN users u ON u.tg_id = ps.tg_id
            WHERE ps.game_count > 3
            ORDER BY ps.avg_cpl ASC
            LIMIT $1
            """,
            limit
        )
        text = f"🏆 **Топ-{limit} подозрительных игроков (по CPL)**\n(Проанализировано > 3 игр)\n\n"
        if not suspicious_users:
            text += "• *Нет игроков для аудита.*\n"
        else:
            for i, user in enumerate(suspicious_users):
                ban_emoji = "🚫" if user['is_banned'] else ""
                text += (
                    f"**{i+1}. {user['name'] or 'Без имени'}** ({user['rating']} ELO) {ban_emoji}\n"
                    f"    • **Средний CPL: {user['avg_cpl']:.2f}** (по {user['game_count']} играм)\n"
                    f"    • ID: <code>{user['tg_id']}</code>\n"
                )
        await m.answer(text)
    except Exception as e:
        await m.answer(f"Ошибка: {e}")
    finally:
        if conn: await db_release(conn)

# --- Хэндлеры Поддержки и Статики ---

@router.message(Command("support"))
async def cmd_support_start(m: types.Message, state: FSMContext):
    if not ADMIN_TG_ID:
        await m.answer("К сожалению, функция поддержки не настроена администратором.")
        return
    await m.answer("💬 Пожалуйста, опишите вашу проблему или вопрос одним сообщением. Я перешлю его Администратору.\n\n(Для отмены введите /cancel)")
    await state.set_state(FSMStates.waiting_for_support_message)

@router.message(FSMStates.waiting_for_support_message)
async def handle_support_message(m: types.Message, state: FSMContext):
    await state.clear()
    if not ADMIN_TG_ID:
        await m.answer("Ошибка: не удалось найти администратора.")
        return

    user_id_str = str(m.from_user.id)
    user_name = m.from_user.full_name
    user_rating = 1200

    conn = await db_connect()
    try:
        # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1'
        user_row = await conn.fetchrow("SELECT username, elo FROM users WHERE tg_id=$1", user_id_str)
        if user_row:
            user_name = user_row['username'] or user_name
            user_rating = user_row['elo']
    except Exception:
        pass
    finally:
        await db_release(conn)

    admin_text = (
        f"💬 **Новый запрос в поддержку!**\n\n"
        f"**От:** {user_name} ({user_rating} ELO)\n"
        f"**ID:** <code>{user_id_str}</code>\n"
        f"--- (Сообщение) ---\n"
        f"{m.text or m.caption or '(Нет текста)'}" # ❗️ Добавил .caption
    )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✍️ Ответить игроку", callback_data=f"support_reply_{user_id_str}")]
    ])

    try:
        await bot.send_message(int(ADMIN_TG_ID), admin_text, reply_markup=kb)
        await m.answer("✅ Ваше сообщение отправлено Администратору. Ожидайте ответа.")
    except Exception as e:
        print(f"[Support] Не удалось отправить тикет админу: {e}")
        await m.answer("Произошла ошибка при отправке сообщения. Попробуйте позже.")



@router.callback_query(F.data.startswith("support_reply_"), StateFilter("*"))
async def cb_support_reply_start(c: types.CallbackQuery, state: FSMContext):
    if not _is_admin(c.from_user.id):
        await c.answer("Это кнопка только для Админа!", show_alert=True)
        return

    target_id = c.data.split("support_reply_")[1]
    await state.clear()
    await state.update_data(support_target_id=target_id)
    await state.set_state(FSMStates.waiting_for_support_reply)
    await c.message.answer(f"✍️ Введите ваш ответ для пользователя <code>{target_id}</code>.\n\n(Для отмены: /cancel)")
    await c.answer("Ожидаю ваш ответ...")

@router.message(FSMStates.waiting_for_support_reply)
async def handle_support_reply_text(m: types.Message, state: FSMContext):
    data = await state.get_data()
    target_id = data.get('support_target_id')
    await state.clear()

    if not target_id:
        await m.answer("Ошибка: ID игрока был потерян. Попробуйте заново.")
        return

    try:
        await bot.send_message(int(target_id), "**Сообщение от Администратора:**\n\n" + (m.text or m.caption or ''))
        await m.answer(f"✅ Сообщение успешно отправлено пользователю <code>{target_id}</code>.")
    except Exception as e:
        print(f"[Support Reply] Не смог отправить ответ игроку {target_id}: {e}")
        await m.answer(f"⚠️ **Ошибка!** Не удалось отправить сообщение пользователю <code>{target_id}</code>. (Возможно, он заблокировал бота).")

@router.message(Command("tos"))
async def cmd_tos(m: types.Message):
    text = (
        "📜 **Политика Честной Игры (Terms of Service)**\n\n"
        "Мы верим в честные шахматы. Играя в нашем боте, вы соглашаетесь соблюдать следующие правила.\n\n"
        "Нарушение этих правил приведет к автоматической блокировке вашего аккаунта (временной или постоянной).\n\n"
        "--- \n"
        "🚫 **1. ЗАПРЕЩЕНО: Использование Подсказок (Читерство)**\n\n"
        "Запрещено использование ЛЮБОЙ внешней помощи во время рейтинговой игры. Это включает, но не ограничивается:\n"
        "• Шахматными движками (Stockfish, Chess.com, Lichess и т.д.)\n"
        "• Приложениями для анализа\n"
        "• Помощью от других игроков\n"
        "• \"Opening books\" (Дебютными книгами)\n\n"
        "**Как мы это ловим:** Наша система (CPL-анализ) автоматически проверяет *каждую* игру. Если ваши ходы аномально совпадают с ходами движка, ваш \"Счетчик Подозрений\" будет расти. При достижении порога вы будете забанены навсегда.\n\n"
        "--- \n"
        "🚫 **2. ЗАПРЕЩЕНО: Намеренное Затягивание Времени (\"Stalling\")\n\n"
        "Запрещено намеренно \"зависать\" и не делать ходов, чтобы заставить оппонента ждать.\n\n"
        "**Как мы это ловим:** Наша система (3-Факторный Детектор) автоматически определяет это.\n"
        "• Штраф 1: Временный бан на 24 часа.\n"
        "• Штраф 2: Временный бан на 7 дней.\n"
        "• Штраф 3: Бан навгда.\n\n"
        "(Примечание: Если вы *честно* думали в сложной позиции или у вас было мало времени, система НЕ будет считать это нарушением).\n\n"
        "--- \n"
        "🚫 **3. ЗАПРЕЩЕНО: Намеренный Выход из Игры**\n\n"
        "Если вы отключаетесь от игры (закрыли вкладку или пропал интернет), у вас есть **1 минута (60 секунд)**, чтобы вернуться.\n\n"
        "Если вы не вернетесь, вам будет засчитано **поражение** в этой партии.\n\n"
        "(Примечание: Мы не баним за это. Но если вы делаете это постоянно, ваш рейтинг ELO быстро упадет).\n\n"
        "--- \n"
        "✅ **СОГЛАСИЕ**\n\n"
        "Начиная игру (start), вы подтверждаете, что прочитали, поняли и приняли эти правила.\n\n"
        "Для связи с администратором используйте /support."
    )
    await m.answer(text)

@router.message(Command("community"))
async def cmd_community(m: types.Message):
    COMMUNITY_LINK = "https://t.me/MyChessNews" # <--- ВАША ССЫЛКА
    text = (
        "👥 <b>Наше Сообщество</b>\n\n"
        "Присоединяйтесь к нашему главному Telegram-каналу, чтобы "
        "следить за новостями, обновлениями бота и обсуждать партии!"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➡️ Присоединиться", url=COMMUNITY_LINK)]
    ])
    await m.answer(text, reply_markup=kb)

# --- Rematch Handlers ---

@router.callback_query(F.data.startswith("rematch_accept:"))
async def handle_rematch_accept_deprecated(callback: types.CallbackQuery, state: FSMContext):
    """УСТАРЕЛО: Реванш теперь только в игре"""
    await callback.answer("Используйте кнопку реванша в игре", show_alert=True)
    return

@router.callback_query(F.data.startswith("rematch_accept_old:"))
async def handle_rematch_accept(callback: types.CallbackQuery, state: FSMContext):
    """
    ✅ ОБНОВЛЕННЫЙ Обработчик кнопки 'Принять реванш'.
    Использует FSM-совместимую логику (get_rematch_offer)
    """
    await callback.answer()

    offer_id = callback.data.split(":", 1)[1]
    user_id_str = str(callback.from_user.id)

    from app.core.game_store import get_rematch_offer, delete_rematch_offer
    from app.handlers.web_handlers import ACTIVE_MATCHES_IN_MEMORY # Нам все еще нужен этот кэш
    from app.core.config import TIME_CONTROLS, DEFAULT_GAME_TIME_SECONDS, DEFAULT_INCREMENT_SECONDS

    try:
        # 1. Получаем предложение из Redis (правильным способом)
        offer = await get_rematch_offer(offer_id)
        if not offer:
            await callback.message.edit_text("⏰ Запрос на реванш истёк или уже обработан.")
            return

        creator_id = offer["creator_id"]
        opponent_id = offer["opponent_id"]
        old_match_id = offer["match_id"]
        stake_cents = int(offer["stake_cents"])

        # 2. Проверяем, что кнопку нажал оппонент
        if user_id_str != opponent_id:
            await callback.message.edit_text("⚠️ Этот запрос предназначен не вам.")
            return

        # 3. Проверяем баланс (если ставка > 0)
        if stake_cents > 0:
            bal_creator, _ = await get_balance(creator_id)
            bal_opponent, _ = await get_balance(opponent_id)

            if bal_creator < stake_cents:
                await callback.message.edit_text(f"❌ Не удалось начать: у создателя реванша недостаточно средств (${bal_creator/100:.2f}).")
                await bot.send_message(int(creator_id), f"❌ Реванш не начат: недостаточно средств (${bal_creator/100:.2f}) для ставки ${stake_cents/100:.2f}.")
                await delete_rematch_offer(offer_id, creator_id, opponent_id)
                return

            if bal_opponent < stake_cents:
                await callback.message.edit_text(f"❌ Не удалось начать: у вас недостаточно средств (${bal_opponent/100:.2f}) для ставки ${stake_cents/100:.2f}.")
                await delete_rematch_offer(offer_id, creator_id, opponent_id)
                return

        # 4. Получаем настройки старой игры (контроль времени)
        conn = await db_connect()
        try:
            old_game = await conn.fetchrow("SELECT base_sec, inc_sec FROM games WHERE match_id=$1", old_match_id)
            if not old_game:
                await callback.message.edit_text("❌ Не найдена информация о предыдущей игре.")
                return

            base_sec = int(old_game['base_sec'] or 300)
            inc_sec = int(old_game['inc_sec'] or 0)
        finally:
            await db_release(conn)

        # 5. Создаём новую игру
        new_match_id = uuid.uuid4().hex[:8]

        # Меняем цвета местами
        new_white_tg = opponent_id # Тот кто принял, играет белыми
        new_black_tg = creator_id # Тот кто предложил, играет черными
        new_white_tg_norm = normalize_tg_id(new_white_tg)
        new_black_tg_norm = normalize_tg_id(new_black_tg)

        white_token = uuid.uuid4().hex
        black_token = uuid.uuid4().hex

        # Сохраняем в БД
        conn = await db_connect()
        try:
            await conn.execute(
                """INSERT INTO games
                   (match_id, white_tg_id, black_tg_id, fen, base_sec, inc_sec,
                    stake_cents, ts_start, white_token, black_token)
                   VALUES ($1, $2, $3, $4, $5, $6, $7, NOW(), $8, $9)""",
                new_match_id, new_white_tg_norm, new_black_tg_norm,
                "startpos",
                base_sec, inc_sec, stake_cents,
                white_token, black_token
            )
        finally:
            await db_release(conn)

        # Создаём Match объект и добавляем в память
        new_match = Match(mid=new_match_id, base_sec=base_sec, inc_sec=inc_sec)
        new_match.white_tg = new_white_tg_norm
        new_match.black_tg = new_black_tg_norm
        ACTIVE_MATCHES_IN_MEMORY[new_match_id] = new_match

        # 6. Отправляем уведомления
        white_link = game_link(new_match_id, white_token)
        black_link = game_link(new_match_id, black_token)
        stake_text = f"💰 Ставка: ${stake_cents/100:.2f}" if stake_cents > 0 else "🆓 Бесплатная игра"

        try:
            # Сообщение тому, кто принял (белые)
            await bot.send_message(
                chat_id=int(new_white_tg),
                text=f"✅ Реванш принят! Вы играете БЕЛЫМИ.\n\n{stake_text}\n🔗 Ссылка на игру:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🎮 Играть", url=white_link)]
                ])
            )
        except Exception as e:
            print(f"[Rematch] Ошибка отправки сообщения белым: {e}")

        try:
            # Сообщение тому, кто предложил (черные)
            await bot.send_message(
                chat_id=int(new_black_tg),
                text=f"✅ Реванш принят! Вы играете ЧЁРНЫМИ.\n\n{stake_text}\n🔗 Ссылка на игру:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🎮 Играть", url=black_link)]
                ])
            )
        except Exception as e:
            print(f"[Rematch] Ошибка отправки сообщения чёрным: {e}")

        # Обновляем сообщение с кнопками
        await callback.message.edit_text("✅ Вы приняли реванш! Игра создана.")

        # 7. Удаляем предложение из Redis
        await delete_rematch_offer(offer_id, creator_id, opponent_id)

        print(f"[Rematch] Реванш (FSM) создан: {new_match_id} (W:{new_white_tg}, B:{new_black_tg}), Ставка: {stake_cents}")

    except Exception as e:
        print(f"[Rematch Accept] Ошибка: {e}")
        await callback.message.edit_text(f"❌ Ошибка при создании реванша: {e}")
        # На всякий случай чистим предложение, если оно еще существует
        await delete_rematch_offer(offer_id)



@router.callback_query(F.data == "cancel_rematch")
async def handle_cancel_rematch(callback: types.CallbackQuery, state: FSMContext):
    """Отмена создания реванша"""
    try:
        await callback.answer()
    except:
        pass  # Игнорируем ошибку таймаута callback
    await state.clear()
    try:
        await callback.message.edit_text("❌ Создание реванша отменено.")
    except:
        await callback.message.answer("❌ Создание реванша отменено.")

@router.callback_query(F.data.startswith("rematch_stake:"), FSMStates.rematch_offer_enter_stake)
async def handle_rematch_stake_button(callback: types.CallbackQuery, state: FSMContext):
    """Обработчик кнопок выбора ставки для реванша"""
    try:
        await callback.answer()
    except:
        pass  # Игнорируем ошибку таймаута callback

    stake_cents = int(callback.data.split(":")[1])
    await process_rematch_stake(callback.from_user.id, stake_cents, state, callback.message)

@router.message(FSMStates.rematch_offer_enter_stake)
async def handle_rematch_stake_text(message: types.Message, state: FSMContext):
    """Обработчик текстового ввода ставки для реванша"""
    if message.text and message.text.startswith("/cancel"):
        await state.clear()
        await message.answer("❌ Создание реванша отменено.")
        return

    try:
        stake_usd = float(message.text.replace("$", "").replace(",", "."))
        if stake_usd < 0:
            await message.answer("❌ Ставка не может быть отрицательной. Попробуйте снова:")
            return
        if stake_usd > 10000:
            await message.answer("❌ Максимальная ставка: $10,000. Попробуйте снова:")
            return

        stake_cents = int(stake_usd * 100)
        await process_rematch_stake(message.from_user.id, stake_cents, state, message)
    except ValueError:
        await message.answer("❌ Неверный формат. Введите число (например: 10 или 25.50):")

async def process_rematch_stake(user_id: int, stake_cents: int, state: FSMContext, message):
    """Обрабатывает выбранную ставку и создает предложение реванша"""
    try:
        user_id_str = str(user_id)
        data = await state.get_data()
        opponent_id = data.get("rematch_opponent_id")
        match_id = data.get("rematch_match_id")

        if not opponent_id or not match_id:
            await message.answer("❌ Ошибка: данные реванша не найдены.")
            await state.clear()
            return

        # Проверяем баланс игрока
        if stake_cents > 0:
            from app.core.wallet import get_balance
            balance, _ = await get_balance(user_id_str)
            if balance < stake_cents:
                await message.answer(
                    f"❌ Недостаточно средств.\n\n"
                    f"Ваш баланс: ${balance/100:.2f}\n"
                    f"Требуется: ${stake_cents/100:.2f}\n\n"
                    f"Пополните баланс через /wallet"
                )
                await state.clear()
                return

        # Создаем предложение реванша
        import uuid
        offer_id = uuid.uuid4().hex[:12]

        from app.core.game_store import create_rematch_offer
        success = await create_rematch_offer(
            offer_id=offer_id,
            match_id=match_id,
            creator_id=user_id_str,
            opponent_id=opponent_id,
            stake_cents=stake_cents
        )

        if not success:
            await message.answer("❌ Не удалось создать предложение реванша. Попробуйте позже.")
            await state.clear()
            return

        await state.clear()

        # Получаем имя игрока
        conn = await db_connect()
        try:
            # ✅ ИСПРАВЛЕНИЕ: Запрос имени через 'name' вместо 'username'
            row = await conn.fetchrow("SELECT name FROM users WHERE tg_id=$1", user_id_str)
            player_name = row['name'] if row and row['name'] else f"Игрок {user_id_str[:4]}"
        finally:
            await db_release(conn)

        # Отправляем предложение оппоненту
        stake_text = "🆓 Бесплатная игра" if stake_cents == 0 else f"💰 Ставка: ${stake_cents/100:.2f}"

        try:
            await bot.send_message(
                chat_id=int(opponent_id),
                text=f"🎮 {player_name} предлагает реванш!\n\n{stake_text}\n\nВыберите действие:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="✅ Принять ставку", callback_data=f"rematch_accept:{offer_id}")],
                    [InlineKeyboardButton(text="💰 Изменить ставку", callback_data=f"rematch_change:{offer_id}")],
                    [InlineKeyboardButton(text="❌ Отклонить", callback_data=f"rematch_decline:{offer_id}")]
                ])
            )
            await message.answer(f"✅ Предложение реванша отправлено!\n\n{stake_text}\n\nОжидайте ответа соперника...")
        except Exception as e:
            print(f"[Rematch] Ошибка отправки предложения: {e}")
            await message.answer("⚠️ Не удалось отправить предложение сопернику (возможно, он заблокировал бота).")
            from app.core.game_store import delete_rematch_offer
            await delete_rematch_offer(offer_id, user_id_str, opponent_id)

    except Exception as e:
        print(f"[Rematch] Ошибка process_rematch_stake: {e}")
        error_msg = str(e).replace("<", "&lt;").replace(">", "&gt;")
        await message.answer(f"❌ Произошла ошибка: {error_msg}")
        await state.clear()

@router.callback_query(F.data.startswith("rematch_change:"), FSMStates.rematch_counter_enter_stake)
async def handle_rematch_counter_button(callback: types.CallbackQuery, state: FSMContext):
    """Обработчик кнопок выбора контр-ставки"""
    try:
        await callback.answer()
    except:
        pass  # Игнорируем ошибку таймаута callback

    stake_cents = int(callback.data.split(":")[1])
    await process_rematch_counter(callback.from_user.id, stake_cents, state, callback.message)

@router.message(FSMStates.rematch_counter_enter_stake)
async def handle_rematch_counter_text(message: types.Message, state: FSMContext):
    """Обработчик текстового ввода контр-ставки"""
    if message.text and message.text.startswith("/cancel"):
        await state.clear()
        await message.answer("❌ Изменение ставки отменено.")
        return

    try:
        stake_usd = float(message.text.replace("$", "").replace(",", "."))
        if stake_usd < 0:
            await message.answer("❌ Ставка не может быть отрицательной. Попробуйте снова:")
            return
        if stake_usd > 10000:
            await message.answer("❌ Максимальная ставка: $10,000. Попробуйте снова:")
            return

        stake_cents = int(stake_usd * 100)
        await process_rematch_counter(message.from_user.id, stake_cents, state, message)
    except ValueError:
        await message.answer("❌ Неверный формат. Введите число (например: 10 или 25.50):")

async def process_rematch_counter(user_id: int, stake_cents: int, state: FSMContext, message):
    """Обрабатывает контр-предложение ставки"""
    try:
        user_id_str = str(user_id)
        data = await state.get_data()
        offer_id = data.get("rematch_offer_id")

        from app.core.game_store import get_rematch_offer, update_rematch_offer
        offer = await get_rematch_offer(offer_id)

        if not offer:
            await message.answer("⏰ Предложение реванша истекло.")
            await state.clear()
            return

        # Проверяем баланс
        if stake_cents > 0:
            from app.core.wallet import get_balance
            balance, _ = await get_balance(user_id_str)
            if balance < stake_cents:
                await message.answer(
                    f"❌ Недостаточно средств.\n\n"
                    f"Ваш баланс: ${balance/100:.2f}\n"
                    f"Требуется: ${stake_cents/100:.2f}"
                )
                await state.clear()
                return

        # Обновляем предложение
        success = await update_rematch_offer(offer_id, stake_cents, user_id_str)
        if not success:
            await message.answer("❌ Не удалось обновить предложение.")
            await state.clear()
            return

        await state.clear()

        # Определяем кто создатель, кто оппонент
        creator_id = offer["creator_id"]
        opponent_id = offer["opponent_id"]
        other_id = creator_id if user_id_str == opponent_id else opponent_id

        # Получаем имя игрока
        conn = await db_connect()
        try:
            # ✅ ИСПРАВЛЕНИЕ: Запрос имени через 'name' вместо 'username'
            row = await conn.fetchrow("SELECT name FROM users WHERE tg_id=$1", user_id_str)
            player_name = row['name'] if row and row['name'] else f"Игрок {user_id_str[:4]}"
        finally:
            await db_release(conn)

        stake_text = "🆓 Бесплатная игра" if stake_cents == 0 else f"💰 Ставка: ${stake_cents/100:.2f}"

        try:
            # ✅ ИСПРАВЛЕНИЕ: Используем тот же offer_id для кнопок
            await bot.send_message(
                chat_id=int(other_id),
                text=f"🎮 {player_name} предложил новую ставку!\n\n{stake_text}\n\nВыберите действие:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="✅ Принять ставку", callback_data=f"rematch_accept:{offer_id}")],
                    [InlineKeyboardButton(text="💰 Изменить ставку", callback_data=f"rematch_change:{offer_id}")],
                    [InlineKeyboardButton(text="❌ Отклонить", callback_data=f"rematch_decline:{offer_id}")]
                ])
            )
            # ✅ ИСПРАВЛЕНИЕ: Обновляем сообщение с кнопками для отправителя тоже
            try:
                await message.edit_text(
                    f"✅ Контр-предложение отправлено!\n\n{stake_text}\n\nОжидайте ответа...",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text="❌ Отменить", callback_data=f"rematch_decline:{offer_id}")]
                    ])
                )
            except:
                await message.answer(f"✅ Контр-предложение отправлено!\n\n{stake_text}")

        except Exception as e:
            print(f"[Rematch] Ошибка отправки контр-предложения: {e}")
            await message.answer("⚠️ Не удалось отправить предложение сопернику.")

    except Exception as e:
        print(f"[Rematch] Ошибка process_rematch_counter: {e}")
        error_msg = str(e).replace("<", "&lt;").replace(">", "&gt;")
        await message.answer(f"❌ Произошла ошибка: {error_msg}")
        await state.clear()

@router.callback_query(F.data.startswith("rematch_decline:"))
async def handle_rematch_decline(callback: types.CallbackQuery):
    """✅ ОБНОВЛЕНО: Обработчик кнопки 'Отклонить реванш' с новой Redis структурой"""
    await callback.answer()

    offer_id = callback.data.split(":", 1)[1]
    user_id_str = str(callback.from_user.id)

    from app.core.game_store import get_rematch_offer, delete_rematch_offer

    try:
        offer = await get_rematch_offer(offer_id)
        if not offer:
            await callback.message.edit_text("⏰ Предложение реванша истекло или уже обработано.")
            return

        creator_id = offer["creator_id"]
        opponent_id = offer["opponent_id"]

        # Проверяем что пользователь участник предложения
        if user_id_str not in [creator_id, opponent_id]:
            await callback.message.edit_text("⚠️ Это предложение не для вас.")
            return

        other_id = creator_id if user_id_str == opponent_id else opponent_id

        # Уведомляем другого игрока
        try:
            conn = await db_connect()
            try:
                # ✅ ИСПРАВЛЕНИЕ: Запрос имени через 'name' вместо 'username'
                row = await conn.fetchrow("SELECT name FROM users WHERE tg_id=$1", user_id_str)
                player_name = row['name'] if row and row['name'] else f"Игрок {user_id_str[:4]}"
            finally:
                await db_release(conn)

            await bot.send_message(
                chat_id=int(other_id),
                text=f"❌ {player_name} отклонил предложение реванша."
            )
        except Exception as e:
            print(f"[Rematch] Ошибка отправки уведомления: {e}")

        # Обновляем сообщение
        await callback.message.edit_text("❌ Вы отклонили реванш.")

        # Удаляем предложение
        await delete_rematch_offer(offer_id, creator_id, opponent_id)

        print(f"[Rematch] Предложение отклонено: {offer_id}")

    except Exception as e:
        print(f"[Rematch Decline] Ошибка: {e}")
        await callback.message.edit_text(f"❌ Ошибка: {e}")

# --- Match Confirmation Handlers ---

@router.callback_query(F.data.startswith("match_confirm_"))
async def handle_match_confirm(callback: types.CallbackQuery):
    """Обработчик подтверждения участия в матче"""
    await callback.answer()

    match_id = callback.data.split("match_confirm_")[1]
    user_id = str(callback.from_user.id)

    from app.instances import redis as redis_client
    match_confirm_key = f"match_confirm:{match_id}"

    # Получаем данные подтверждения
    confirm_data_str = await redis_client.get(match_confirm_key)
    if not confirm_data_str:
        await callback.message.edit_text("⏰ Время на подтверждение истекло. Матч отменен.")
        return

    confirm_data = json.loads(confirm_data_str)
    white_id = confirm_data["white_id"]
    black_id = confirm_data["black_id"]

    # Определяем цвет игрока
    if user_id == white_id:
        confirm_data["white_confirmed"] = True
        color_text = "Белые"
    elif user_id == black_id:
        confirm_data["black_confirmed"] = True
        color_text = "Чёрные"
    else:
        await callback.message.edit_text("❌ Это не ваш матч")
        return

    # Сохраняем обновленные данные
    await redis_client.setex(match_confirm_key, 300, json.dumps(confirm_data))

    # Обновляем сообщение игрока
    await callback.message.edit_text(
        f"✅ Вы подтвердили участие ({color_text})\n\n"
        f"⏳ Ожидаем подтверждения соперника...",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="❌ Отменить", callback_data=f"match_decline_{match_id}")
        ]])
    )

    # Проверяем, подтвердили ли оба игрока
    if confirm_data["white_confirmed"] and confirm_data["black_confirmed"]:
        # ✅ ОБА ПОДТВЕРДИЛИ - НАЧИНАЕМ ИГРУ
        white_token = confirm_data["white_token"]
        black_token = confirm_data["black_token"]

        white_link = game_link(match_id, white_token)
        black_link = game_link(match_id, black_token)

        # Отправляем ссылки на игру
        kb_white = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="♟ Играть Белыми", url=white_link)
        ]])
        kb_black = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="♟ Играть Чёрными", url=black_link)
        ]])

        try:
            await bot.send_message(
                int(white_id),
                f"✅ <b>Оба игрока подтвердили участие!</b>\n\n"
                f"🎮 Игра началась. Удачи!",
                reply_markup=kb_white
            )
        except Exception as e:
            print(f"[Match Confirm] Ошибка отправки белым: {e}")

        try:
            await bot.send_message(
                int(black_id),
                f"✅ <b>Оба игрока подтвердили участие!</b>\n\n"
                f"🎮 Игра началась. Удачи!",
                reply_markup=kb_black
            )
        except Exception as e:
            print(f"[Match Confirm] Ошибка отправки черным: {e}")

        # Удаляем данные подтверждения
        await redis_client.delete(match_confirm_key)

        print(f"[Match Confirm] Матч {match_id} подтвержден обоими игроками")

@router.callback_query(F.data.startswith("match_decline_"))
async def handle_match_decline(callback: types.CallbackQuery):
    """Обработчик отклонения матча"""
    await callback.answer()

    match_id = callback.data.split("match_decline_")[1]
    user_id = str(callback.from_user.id)

    from app.instances import redis as redis_client
    match_confirm_key = f"match_confirm:{match_id}"

    # Получаем данные подтверждения
    confirm_data_str = await redis_client.get(match_confirm_key)
    if not confirm_data_str:
        await callback.message.edit_text("⏰ Матч уже отменен или завершен.")
        return

    confirm_data = json.loads(confirm_data_str)
    white_id = confirm_data["white_id"]
    black_id = confirm_data["black_id"]
    stake_cents = confirm_data["stake_cents"]

    # Определяем, кто отклонил
    if user_id == white_id:
        decliner_name = callback.from_user.full_name
        opponent_id = black_id
    elif user_id == black_id:
        decliner_name = callback.from_user.full_name
        opponent_id = white_id
    else:
        await callback.message.edit_text("❌ Это не ваш матч")
        return

    # ✅ ОТМЕНЯЕМ МАТЧ
    # 1. Возвращаем деньги обоим игрокам
    if stake_cents > 0:
        from app.core.wallet import wallet_unlock
        try:
            # Разблокируем ставки (если они были заблокированы)
            conn = await db_connect()
            try:
                # Проверяем, были ли заблокированы ставки
                locks = await conn.fetch(
                    "SELECT tg_id FROM wallet_tx WHERE match_id=$1 AND kind='stake_lock' AND status='completed'",
                    match_id
                )
                for lock in locks:
                    await wallet_unlock(lock['tg_id'], stake_cents, match_id, "match_declined")
            finally:
                await db_release(conn)
        except Exception as e:
            print(f"[Match Decline] Ошибка возврата ставок: {e}")

    # 2. Удаляем игру из БД
    conn = await db_connect()
    try:
        await conn.execute("DELETE FROM games WHERE match_id=$1", match_id)
    finally:
        await db_release(conn)

    # 3. Удаляем из Redis
    await redis_client.delete(match_confirm_key)
    from app.core.game_store import delete_game_state
    await delete_game_state(match_id)

    # 4. Уведомляем игроков
    await callback.message.edit_text(
        f"❌ <b>Матч отменен</b>\n\n"
        f"Вы отклонили участие в игре."
    )

    try:
        await bot.send_message(
            int(opponent_id),
            f"❌ <b>Матч отменен</b>\n\n"
            f"{decliner_name} отклонил участие в игре.\n"
            f"Ставки возвращены."
        )
    except Exception as e:
        print(f"[Match Decline] Ошибка уведомления оппонента: {e}")

    print(f"[Match Decline] Матч {match_id} отменен игроком {user_id}")

# --- Rematch Handlers ---

@router.callback_query(F.data.startswith("rematch_accept:"))
async def handle_rematch_accept_deprecated(callback: types.CallbackQuery, state: FSMContext):
    """УСТАРЕЛО: Реванш теперь только в игре"""
    await callback.answer("Используйте кнопку реванша в игре", show_alert=True)
    return

@router.callback_query(F.data.startswith("rematch_accept_old:"))
async def handle_rematch_accept(callback: types.CallbackQuery, state: FSMContext):
    """
    ✅ ОБНОВЛЕННЫЙ Обработчик кнопки 'Принять реванш'.
    Использует FSM-совместимую логику (get_rematch_offer)
    """
    await callback.answer()

    offer_id = callback.data.split(":", 1)[1]
    user_id_str = str(callback.from_user.id)

    from app.core.game_store import get_rematch_offer, delete_rematch_offer
    from app.handlers.web_handlers import ACTIVE_MATCHES_IN_MEMORY # Нам все еще нужен этот кэш
    from app.core.config import TIME_CONTROLS, DEFAULT_GAME_TIME_SECONDS, DEFAULT_INCREMENT_SECONDS

    try:
        # 1. Получаем предложение из Redis (правильным способом)
        offer = await get_rematch_offer(offer_id)
        if not offer:
            await callback.message.edit_text("⏰ Запрос на реванш истёк или уже обработан.")
            return

        creator_id = offer["creator_id"]
        opponent_id = offer["opponent_id"]
        old_match_id = offer["match_id"]
        stake_cents = int(offer["stake_cents"])

        # 2. Проверяем, что кнопку нажал оппонент
        if user_id_str != opponent_id:
            await callback.message.edit_text("⚠️ Этот запрос предназначен не вам.")
            return

        # 3. Проверяем баланс (если ставка > 0)
        if stake_cents > 0:
            bal_creator, _ = await get_balance(creator_id)
            bal_opponent, _ = await get_balance(opponent_id)

            if bal_creator < stake_cents:
                await callback.message.edit_text(f"❌ Не удалось начать: у создателя реванша недостаточно средств (${bal_creator/100:.2f}).")
                await bot.send_message(int(creator_id), f"❌ Реванш не начат: недостаточно средств (${bal_creator/100:.2f}) для ставки ${stake_cents/100:.2f}.")
                await delete_rematch_offer(offer_id, creator_id, opponent_id)
                return

            if bal_opponent < stake_cents:
                await callback.message.edit_text(f"❌ Не удалось начать: у вас недостаточно средств (${bal_opponent/100:.2f}) для ставки ${stake_cents/100:.2f}.")
                await delete_rematch_offer(offer_id, creator_id, opponent_id)
                return

        # 4. Получаем настройки старой игры (контроль времени)
        conn = await db_connect()
        try:
            old_game = await conn.fetchrow("SELECT base_sec, inc_sec FROM games WHERE match_id=$1", old_match_id)
            if not old_game:
                await callback.message.edit_text("❌ Не найдена информация о предыдущей игре.")
                return

            base_sec = int(old_game['base_sec'] or 300)
            inc_sec = int(old_game['inc_sec'] or 0)
        finally:
            await db_release(conn)

        # 5. Создаём новую игру
        new_match_id = uuid.uuid4().hex[:8]

        # Меняем цвета местами
        new_white_tg = opponent_id # Тот кто принял, играет белыми
        new_black_tg = creator_id # Тот кто предложил, играет черными
        new_white_tg_norm = normalize_tg_id(new_white_tg)
        new_black_tg_norm = normalize_tg_id(new_black_tg)

        white_token = uuid.uuid4().hex
        black_token = uuid.uuid4().hex

        # Сохраняем в БД
        conn = await db_connect()
        try:
            await conn.execute(
                """INSERT INTO games
                   (match_id, white_tg_id, black_tg_id, fen, base_sec, inc_sec,
                    stake_cents, ts_start, white_token, black_token)
                   VALUES ($1, $2, $3, $4, $5, $6, $7, NOW(), $8, $9)""",
                new_match_id, new_white_tg_norm, new_black_tg_norm,
                "startpos",
                base_sec, inc_sec, stake_cents,
                white_token, black_token
            )
        finally:
            await db_release(conn)

        # Создаём Match объект и добавляем в память
        new_match = Match(mid=new_match_id, base_sec=base_sec, inc_sec=inc_sec)
        new_match.white_tg = new_white_tg_norm
        new_match.black_tg = new_black_tg_norm
        ACTIVE_MATCHES_IN_MEMORY[new_match_id] = new_match

        # 6. Отправляем уведомления
        white_link = game_link(new_match_id, white_token)
        black_link = game_link(new_match_id, black_token)
        stake_text = f"💰 Ставка: ${stake_cents/100:.2f}" if stake_cents > 0 else "🆓 Бесплатная игра"

        try:
            # Сообщение тому, кто принял (белые)
            await bot.send_message(
                chat_id=int(new_white_tg),
                text=f"✅ Реванш принят! Вы играете БЕЛЫМИ.\n\n{stake_text}\n🔗 Ссылка на игру:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🎮 Играть", url=white_link)]
                ])
            )
        except Exception as e:
            print(f"[Rematch] Ошибка отправки сообщения белым: {e}")

        try:
            # Сообщение тому, кто предложил (черные)
            await bot.send_message(
                chat_id=int(new_black_tg),
                text=f"✅ Реванш принят! Вы играете ЧЁРНЫМИ.\n\n{stake_text}\n🔗 Ссылка на игру:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🎮 Играть", url=black_link)]
                ])
            )
        except Exception as e:
            print(f"[Rematch] Ошибка отправки сообщения чёрным: {e}")

        # Обновляем сообщение с кнопками
        await callback.message.edit_text("✅ Вы приняли реванш! Игра создана.")

        # 7. Удаляем предложение из Redis
        await delete_rematch_offer(offer_id, creator_id, opponent_id)

        print(f"[Rematch] Реванш (FSM) создан: {new_match_id} (W:{new_white_tg}, B:{new_black_tg}), Ставка: {stake_cents}")

    except Exception as e:
        print(f"[Rematch Accept] Ошибка: {e}")
        await callback.message.edit_text(f"❌ Ошибка при создании реванша: {e}")
        # На всякий случай чистим предложение, если оно еще существует
        await delete_rematch_offer(offer_id)



@router.callback_query(F.data == "cancel_rematch")
async def handle_cancel_rematch(callback: types.CallbackQuery, state: FSMContext):
    """Отмена создания реванша"""
    try:
        await callback.answer()
    except:
        pass  # Игнорируем ошибку таймаута callback
    await state.clear()
    try:
        await callback.message.edit_text("❌ Создание реванша отменено.")
    except:
        await callback.message.answer("❌ Создание реванша отменено.")

@router.callback_query(F.data.startswith("rematch_stake:"), FSMStates.rematch_offer_enter_stake)
async def handle_rematch_stake_button(callback: types.CallbackQuery, state: FSMContext):
    """Обработчик кнопок выбора ставки для реванша"""
    try:
        await callback.answer()
    except:
        pass  # Игнорируем ошибку таймаута callback

    stake_cents = int(callback.data.split(":")[1])
    await process_rematch_stake(callback.from_user.id, stake_cents, state, callback.message)

@router.message(FSMStates.rematch_offer_enter_stake)
async def handle_rematch_stake_text(message: types.Message, state: FSMContext):
    """Обработчик текстового ввода ставки для реванша"""
    if message.text and message.text.startswith("/cancel"):
        await state.clear()
        await message.answer("❌ Создание реванша отменено.")
        return

    try:
        stake_usd = float(message.text.replace("$", "").replace(",", "."))
        if stake_usd < 0:
            await message.answer("❌ Ставка не может быть отрицательной. Попробуйте снова:")
            return
        if stake_usd > 10000:
            await message.answer("❌ Максимальная ставка: $10,000. Попробуйте снова:")
            return

        stake_cents = int(stake_usd * 100)
        await process_rematch_stake(message.from_user.id, stake_cents, state, message)
    except ValueError:
        await message.answer("❌ Неверный формат. Введите число (например: 10 или 25.50):")

async def process_rematch_stake(user_id: int, stake_cents: int, state: FSMContext, message):
    """Обрабатывает выбранную ставку и создает предложение реванша"""
    try:
        user_id_str = str(user_id)
        data = await state.get_data()
        opponent_id = data.get("rematch_opponent_id")
        match_id = data.get("rematch_match_id")

        if not opponent_id or not match_id:
            await message.answer("❌ Ошибка: данные реванша не найдены.")
            await state.clear()
            return

        # Проверяем баланс игрока
        if stake_cents > 0:
            from app.core.wallet import get_balance
            balance, _ = await get_balance(user_id_str)
            if balance < stake_cents:
                await message.answer(
                    f"❌ Недостаточно средств.\n\n"
                    f"Ваш баланс: ${balance/100:.2f}\n"
                    f"Требуется: ${stake_cents/100:.2f}\n\n"
                    f"Пополните баланс через /wallet"
                )
                await state.clear()
                return

        # Создаем предложение реванша
        import uuid
        offer_id = uuid.uuid4().hex[:12]

        from app.core.game_store import create_rematch_offer
        success = await create_rematch_offer(
            offer_id=offer_id,
            match_id=match_id,
            creator_id=user_id_str,
            opponent_id=opponent_id,
            stake_cents=stake_cents
        )

        if not success:
            await message.answer("❌ Не удалось создать предложение реванша. Попробуйте позже.")
            await state.clear()
            return

        await state.clear()

        # Получаем имя игрока
        conn = await db_connect()
        try:
            # ✅ ИСПРАВЛЕНИЕ: Запрос имени через 'name' вместо 'username'
            row = await conn.fetchrow("SELECT name FROM users WHERE tg_id=$1", user_id_str)
            player_name = row['name'] if row and row['name'] else f"Игрок {user_id_str[:4]}"
        finally:
            await db_release(conn)

        # Отправляем предложение оппоненту
        stake_text = "🆓 Бесплатная игра" if stake_cents == 0 else f"💰 Ставка: ${stake_cents/100:.2f}"

        try:
            await bot.send_message(
                chat_id=int(opponent_id),
                text=f"🎮 {player_name} предлагает реванш!\n\n{stake_text}\n\nВыберите действие:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="✅ Принять ставку", callback_data=f"rematch_accept:{offer_id}")],
                    [InlineKeyboardButton(text="💰 Изменить ставку", callback_data=f"rematch_change:{offer_id}")],
                    [InlineKeyboardButton(text="❌ Отклонить", callback_data=f"rematch_decline:{offer_id}")]
                ])
            )
            await message.answer(f"✅ Предложение реванша отправлено!\n\n{stake_text}\n\nОжидайте ответа соперника...")
        except Exception as e:
            print(f"[Rematch] Ошибка отправки предложения: {e}")
            await message.answer("⚠️ Не удалось отправить предложение сопернику (возможно, он заблокировал бота).")
            from app.core.game_store import delete_rematch_offer
            await delete_rematch_offer(offer_id, user_id_str, opponent_id)

    except Exception as e:
        print(f"[Rematch] Ошибка process_rematch_stake: {e}")
        error_msg = str(e).replace("<", "&lt;").replace(">", "&gt;")
        await message.answer(f"❌ Произошла ошибка: {error_msg}")
        await state.clear()

@router.callback_query(F.data.startswith("rematch_change:"), FSMStates.rematch_counter_enter_stake)
async def handle_rematch_counter_button(callback: types.CallbackQuery, state: FSMContext):
    """Обработчик кнопок выбора контр-ставки"""
    try:
        await callback.answer()
    except:
        pass  # Игнорируем ошибку таймаута callback

    stake_cents = int(callback.data.split(":")[1])
    await process_rematch_counter(callback.from_user.id, stake_cents, state, callback.message)

@router.message(FSMStates.rematch_counter_enter_stake)
async def handle_rematch_counter_text(message: types.Message, state: FSMContext):
    """Обработчик текстового ввода контр-ставки"""
    if message.text and message.text.startswith("/cancel"):
        await state.clear()
        await message.answer("❌ Изменение ставки отменено.")
        return

    try:
        stake_usd = float(message.text.replace("$", "").replace(",", "."))
        if stake_usd < 0:
            await message.answer("❌ Ставка не может быть отрицательной. Попробуйте снова:")
            return
        if stake_usd > 10000:
            await message.answer("❌ Максимальная ставка: $10,000. Попробуйте снова:")
            return

        stake_cents = int(stake_usd * 100)
        await process_rematch_counter(message.from_user.id, stake_cents, state, message)
    except ValueError:
        await message.answer("❌ Неверный формат. Введите число (например: 10 или 25.50):")

async def process_rematch_counter(user_id: int, stake_cents: int, state: FSMContext, message):
    """Обрабатывает контр-предложение ставки"""
    try:
        user_id_str = str(user_id)
        data = await state.get_data()
        offer_id = data.get("rematch_offer_id")

        from app.core.game_store import get_rematch_offer, update_rematch_offer
        offer = await get_rematch_offer(offer_id)

        if not offer:
            await message.answer("⏰ Предложение реванша истекло.")
            await state.clear()
            return

        # Проверяем баланс
        if stake_cents > 0:
            from app.core.wallet import get_balance
            balance, _ = await get_balance(user_id_str)
            if balance < stake_cents:
                await message.answer(
                    f"❌ Недостаточно средств.\n\n"
                    f"Ваш баланс: ${balance/100:.2f}\n"
                    f"Требуется: ${stake_cents/100:.2f}"
                )
                await state.clear()
                return

        # Обновляем предложение
        success = await update_rematch_offer(offer_id, stake_cents, user_id_str)
        if not success:
            await message.answer("❌ Не удалось обновить предложение.")
            await state.clear()
            return

        await state.clear()

        # Определяем кто создатель, кто оппонент
        creator_id = offer["creator_id"]
        opponent_id = offer["opponent_id"]
        other_id = creator_id if user_id_str == opponent_id else opponent_id

        # Получаем имя игрока
        conn = await db_connect()
        try:
            # ✅ ИСПРАВЛЕНИЕ: Запрос имени через 'name' вместо 'username'
            row = await conn.fetchrow("SELECT name FROM users WHERE tg_id=$1", user_id_str)
            player_name = row['name'] if row and row['name'] else f"Игрок {user_id_str[:4]}"
        finally:
            await db_release(conn)

        stake_text = "🆓 Бесплатная игра" if stake_cents == 0 else f"💰 Ставка: ${stake_cents/100:.2f}"

        try:
            # ✅ ИСПРАВЛЕНИЕ: Используем тот же offer_id для кнопок
            await bot.send_message(
                chat_id=int(other_id),
                text=f"🎮 {player_name} предложил новую ставку!\n\n{stake_text}\n\nВыберите действие:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="✅ Принять ставку", callback_data=f"rematch_accept:{offer_id}")],
                    [InlineKeyboardButton(text="💰 Изменить ставку", callback_data=f"rematch_change:{offer_id}")],
                    [InlineKeyboardButton(text="❌ Отклонить", callback_data=f"rematch_decline:{offer_id}")]
                ])
            )
            # ✅ ИСПРАВЛЕНИЕ: Обновляем сообщение с кнопками для отправителя тоже
            try:
                await message.edit_text(
                    f"✅ Контр-предложение отправлено!\n\n{stake_text}\n\nОжидайте ответа...",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text="❌ Отменить", callback_data=f"rematch_decline:{offer_id}")]
                    ])
                )
            except:
                await message.answer(f"✅ Контр-предложение отправлено!\n\n{stake_text}")

        except Exception as e:
            print(f"[Rematch] Ошибка отправки контр-предложения: {e}")
            await message.answer("⚠️ Не удалось отправить предложение сопернику.")

    except Exception as e:
        print(f"[Rematch] Ошибка process_rematch_counter: {e}")
        error_msg = str(e).replace("<", "&lt;").replace(">", "&gt;")
        await message.answer(f"❌ Произошла ошибка: {error_msg}")
        await state.clear()

@router.callback_query(F.data.startswith("rematch_decline:"))
async def handle_rematch_decline(callback: types.CallbackQuery):
    """✅ ОБНОВЛЕНО: Обработчик кнопки 'Отклонить реванш' с новой Redis структурой"""
    await callback.answer()

    offer_id = callback.data.split(":", 1)[1]
    user_id_str = str(callback.from_user.id)

    from app.core.game_store import get_rematch_offer, delete_rematch_offer

    try:
        offer = await get_rematch_offer(offer_id)
        if not offer:
            await callback.message.edit_text("⏰ Предложение реванша истекло или уже обработано.")
            return

        creator_id = offer["creator_id"]
        opponent_id = offer["opponent_id"]

        # Проверяем что пользователь участник предложения
        if user_id_str not in [creator_id, opponent_id]:
            await callback.message.edit_text("⚠️ Это предложение не для вас.")
            return

        other_id = creator_id if user_id_str == opponent_id else opponent_id

        # Уведомляем другого игрока
        try:
            conn = await db_connect()
            try:
                # ✅ ИСПРАВЛЕНИЕ: Запрос имени через 'name' вместо 'username'
                row = await conn.fetchrow("SELECT name FROM users WHERE tg_id=$1", user_id_str)
                player_name = row['name'] if row and row['name'] else f"Игрок {user_id_str[:4]}"
            finally:
                await db_release(conn)

            await bot.send_message(
                chat_id=int(other_id),
                text=f"❌ {player_name} отклонил предложение реванша."
            )
        except Exception as e:
            print(f"[Rematch] Ошибка отправки уведомления: {e}")

        # Обновляем сообщение
        await callback.message.edit_text("❌ Вы отклонили реванш.")

        # Удаляем предложение
        await delete_rematch_offer(offer_id, creator_id, opponent_id)

        print(f"[Rematch] Предложение отклонено: {offer_id}")

    except Exception as e:
        print(f"[Rematch Decline] Ошибка: {e}")
        await callback.message.edit_text(f"❌ Ошибка: {e}")

# --- Хэндлеры для /check_player (админская команда) ---
@router.message(Command("check_player"))
async def cmd_check_player(m: types.Message, state: FSMContext, command: CommandObject):
    """
    (Админ) Проверяет статистику игрока по CPL.
    """
    if not _is_admin(m.from_user.id):
        return

    target_id = command.args
    if not target_id:
        await m.answer("Используйте: /check_player TG_ID")
        return

    # ✅ ИСПРАВЛЕНИЕ: Нормализуем tg_id для SQL
    target_tg_id = normalize_tg_id(target_id)

    conn = await db_connect()
    try:
        # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1'
        user_row = await conn.fetchrow("SELECT name, rating FROM users WHERE tg_id=$1", target_tg_id)
        if not user_row:
            await m.answer(f"Игрок <code>{target_id}</code> не найден.")
            return

        avg_cpl, game_count = await _get_player_cpl_stats(conn, target_tg_id) # ❗️ await (OK)

        text = (
            f"🕵️‍♂️ **Статистика CPL для:** {user_row['name'] or 'Без имени'} (<code>{target_id}</code>)\n"
            f"• Текущий Рейтинг: {user_row['rating']} ELO\n"
        )
        if game_count > 0 and avg_cpl is not None:
            cpl_verdict = "Норма"
            if avg_cpl < 20: cpl_verdict = "🚩 **ЭКСТРЕМАЛЬНО НИЗКИЙ!**"
            elif avg_cpl < 35: cpl_verdict = "🚩 **Очень Низкий**"
            elif avg_cpl < 50: cpl_verdict = "Подозрительно"
            text += (
                f"• Игр проанализировано: {game_count}\n"
                f"• Средний CPL: **{avg_cpl:.2f}**\n"
                f"• Вердикт: {cpl_verdict}\n"
            )
        else:
            text += "• Нет проанализированных игр.\n"

        await m.answer(text)
    except Exception as e:
        await m.answer(f"Ошибка: {e}")
    finally:
        if conn: await db_release(conn)


# --- Хэндлеры админки (для /setrating) ---
@router.message(Command("setrating"))
async def cmd_set_rating_start(m: types.Message, state: FSMContext):
    if not _is_admin(m.from_user.id):
        print(f"[ADMIN] User {m.from_user.id} не является админом")
        return
    print(f"[ADMIN] cmd_set_rating_start вызван для {m.from_user.id}")
    try:
        await m.answer("👑 Введите TG ID игрока, которому меняем рейтинг:")
        await state.set_state(FSMStates.waiting_for_setrating_id)
        print(f"[ADMIN] Сообщение отправлено, FSM состояние установлено")
    except Exception as e:
        print(f"[ADMIN ERROR] Ошибка в cmd_set_rating_start: {e}")
        import traceback
        traceback.print_exc()

@router.message(FSMStates.waiting_for_setrating_id)
async def handle_setrating_id(m: types.Message, state: FSMContext):
    target_id = m.text.strip()
    await state.update_data(target_id=target_id)
    await m.answer(f"✅ ID <code>{target_id}</code> принят. Теперь введите **новый рейтинг** (только цифры):")
    await state.set_state(FSMStates.waiting_for_setrating_rating)

@router.message(FSMStates.waiting_for_setrating_rating)
async def handle_setrating_rating(m: types.Message, state: FSMContext):
    data = await state.get_data()
    target_id = data.get('target_id')
    new_rating_str = m.text.strip()
    await state.clear()

    if not target_id:
        await m.answer("Ошибка: ID игрока был потерян. Попробуйте /setrating заново.")
        return

    try:
        new_rating = int(new_rating_str)
    except ValueError:
        await m.answer("Ошибка. Рейтинг должен быть числом. Действие отменено.")
        return

    try:
        # ✅ ИСПРАВЛЕНИЕ: Нормализуем tg_id для SQL
        target_tg_id = normalize_tg_id(target_id)
        await set_rating(target_tg_id, new_rating) # ❗️ await (OK)
        updated_rating = await get_rating(target_tg_id) # ❗️ await (OK)
        await m.answer(f"✅ Готово.\nРейтинг для <code>{target_id}</code> теперь <b>{updated_rating}</b>.")
        print(f"[Admin] {m.from_user.id} установил рейтинг {new_rating} для {target_id}.")
    except Exception as e:
        await m.answer(f"Произошла ошибка базы данных: {e}")

# --- Хэндлеры поддержки (для /support) ---

@router.message(Command("support"))
async def cmd_support_start(m: types.Message, state: FSMContext):
    if not ADMIN_TG_ID:
        await m.answer("К сожалению, функция поддержки не настроена администратором.")
        return
    await m.answer("💬 Пожалуйста, опишите вашу проблему или вопрос одним сообщением. Я перешлю его Администратору.\n\n(Для отмены введите /cancel)")
    await state.set_state(FSMStates.waiting_for_support_message)

@router.message(FSMStates.waiting_for_support_message)
async def handle_support_message(m: types.Message, state: FSMContext):
    await state.clear()
    if not ADMIN_TG_ID:
        await m.answer("Ошибка: не удалось найти администратора.")
        return

    user_id_str = str(m.from_user.id)
    user_name = m.from_user.full_name
    user_rating = 1200

    conn = await db_connect()
    try:
        # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1'
        user_row = await conn.fetchrow("SELECT username, elo FROM users WHERE tg_id=$1", user_id_str)
        if user_row:
            user_name = user_row['username'] or user_name
            user_rating = user_row['elo']
    except Exception:
        pass
    finally:
        await db_release(conn)

    admin_text = (
        f"💬 **Новый запрос в поддержку!**\n\n"
        f"**От:** {user_name} ({user_rating} ELO)\n"
        f"**ID:** <code>{user_id_str}</code>\n"
        f"--- (Сообщение) ---\n"
        f"{m.text or m.caption or '(Нет текста)'}" # ❗️ Добавил .caption
    )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✍️ Ответить игроку", callback_data=f"support_reply_{user_id_str}")]
    ])

    try:
        await bot.send_message(int(ADMIN_TG_ID), admin_text, reply_markup=kb)
        await m.answer("✅ Ваше сообщение отправлено Администратору. Ожидайте ответа.")
    except Exception as e:
        print(f"[Support] Не удалось отправить тикет админу: {e}")
        await m.answer("Произошла ошибка при отправке сообщения. Попробуйте позже.")



@router.callback_query(F.data.startswith("support_reply_"), StateFilter("*"))
async def cb_support_reply_start(c: types.CallbackQuery, state: FSMContext):
    if not _is_admin(c.from_user.id):
        await c.answer("Это кнопка только для Админа!", show_alert=True)
        return

    target_id = c.data.split("support_reply_")[1]
    await state.clear()
    await state.update_data(support_target_id=target_id)
    await state.set_state(FSMStates.waiting_for_support_reply)
    await c.message.answer(f"✍️ Введите ваш ответ для пользователя <code>{target_id}</code>.\n\n(Для отмены: /cancel)")
    await c.answer("Ожидаю ваш ответ...")

@router.message(FSMStates.waiting_for_support_reply)
async def handle_support_reply_text(m: types.Message, state: FSMContext):
    data = await state.get_data()
    target_id = data.get('support_target_id')
    await state.clear()

    if not target_id:
        await m.answer("Ошибка: ID игрока был потерян. Попробуйте заново.")
        return

    try:
        await bot.send_message(int(target_id), "**Сообщение от Администратора:**\n\n" + (m.text or m.caption or ''))
        await m.answer(f"✅ Сообщение успешно отправлено пользователю <code>{target_id}</code>.")
    except Exception as e:
        print(f"[Support Reply] Не смог отправить ответ игроку {target_id}: {e}")
        await m.answer(f"⚠️ **Ошибка!** Не удалось отправить сообщение пользователю <code>{target_id}</code>. (Возможно, он заблокировал бота).")

# --- Хэндлеры Статики ---

@router.message(Command("tos"))
async def cmd_tos(m: types.Message):
    text = (
        "📜 **Политика Честной Игры (Terms of Service)**\n\n"
        "Мы верим в честные шахматы. Играя в нашем боте, вы соглашаетесь соблюдать следующие правила.\n\n"
        "Нарушение этих правил приведет к автоматической блокировке вашего аккаунта (временной или постоянной).\n\n"
        "--- \n"
        "🚫 **1. ЗАПРЕЩЕНО: Использование Подсказок (Читерство)**\n\n"
        "Запрещено использование ЛЮБОЙ внешней помощи во время рейтинговой игры. Это включает, но не ограничивается:\n"
        "• Шахматными движками (Stockfish, Chess.com, Lichess и т.д.)\n"
        "• Приложениями для анализа\n"
        "• Помощью от других игроков\n"
        "• \"Opening books\" (Дебютными книгами)\n\n"
        "**Как мы это ловим:** Наша система (CPL-анализ) автоматически проверяет *каждую* игру. Если ваши ходы аномально совпадают с ходами движка, ваш \"Счетчик Подозрений\" будет расти. При достижении порога вы будете забанены навсегда.\n\n"
        "--- \n"
        "🚫 **2. ЗАПРЕЩЕНО: Намеренное Затягивание Времени (\"Stalling\")\n\n"
        "Запрещено намеренно \"зависать\" и не делать ходов, чтобы заставить оппонента ждать.\n\n"
        "**Как мы это ловим:** Наша система (3-Факторный Детектор) автоматически определяет это.\n"
        "• Штраф 1: Временный бан на 24 часа.\n"
        "• Штраф 2: Временный бан на 7 дней.\n"
        "• Штраф 3: Бан навгда.\n\n"
        "(Примечание: Если вы *честно* думали в сложной позиции или у вас было мало времени, система НЕ будет считать это нарушением).\n\n"
        "--- \n"
        "🚫 **3. ЗАПРЕЩЕНО: Намеренный Выход из Игры**\n\n"
        "Если вы отключаетесь от игры (закрыли вкладку или пропал интернет), у вас есть **1 минута (60 секунд)**, чтобы вернуться.\n\n"
        "Если вы не вернетесь, вам будет засчитано **поражение** в этой партии.\n\n"
        "(Примечание: Мы не баним за это. Но если вы делаете это постоянно, ваш рейтинг ELO быстро упадет).\n\n"
        "--- \n"
        "✅ **СОГЛАСИЕ**\n\n"
        "Начиная игру (start), вы подтверждаете, что прочитали, поняли и приняли эти правила.\n\n"
        "Для связи с администратором используйте /support."
    )
    await m.answer(text)

@router.message(Command("community"))
async def cmd_community(m: types.Message):
    COMMUNITY_LINK = "https://t.me/MyChessNews" # <--- ВАША ССЫЛКА
    text = (
        "👥 <b>Наше Сообщество</b>\n\n"
        "Присоединяйтесь к нашему главному Telegram-каналу, чтобы "
        "следить за новостями, обновлениями бота и обсуждать партии!"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➡️ Присоединиться", url=COMMUNITY_LINK)]
    ])
    await m.answer(text, reply_markup=kb)

# --- Rematch Handlers ---

@router.callback_query(F.data.startswith("rematch_accept:"))
async def handle_rematch_accept_deprecated(callback: types.CallbackQuery, state: FSMContext):
    """УСТАРЕЛО: Реванш теперь только в игре"""
    await callback.answer("Используйте кнопку реванша в игре", show_alert=True)
    return

@router.callback_query(F.data.startswith("rematch_accept_old:"))
async def handle_rematch_accept(callback: types.CallbackQuery, state: FSMContext):
    """
    ✅ ОБНОВЛЕННЫЙ Обработчик кнопки 'Принять реванш'.
    Использует FSM-совместимую логику (get_rematch_offer)
    """
    await callback.answer()

    offer_id = callback.data.split(":", 1)[1]
    user_id_str = str(callback.from_user.id)

    from app.core.game_store import get_rematch_offer, delete_rematch_offer
    from app.handlers.web_handlers import ACTIVE_MATCHES_IN_MEMORY # Нам все еще нужен этот кэш
    from app.core.config import TIME_CONTROLS, DEFAULT_GAME_TIME_SECONDS, DEFAULT_INCREMENT_SECONDS

    try:
        # 1. Получаем предложение из Redis (правильным способом)
        offer = await get_rematch_offer(offer_id)
        if not offer:
            await callback.message.edit_text("⏰ Запрос на реванш истёк или уже обработан.")
            return

        creator_id = offer["creator_id"]
        opponent_id = offer["opponent_id"]
        old_match_id = offer["match_id"]
        stake_cents = int(offer["stake_cents"])

        # 2. Проверяем, что кнопку нажал оппонент
        if user_id_str != opponent_id:
            await callback.message.edit_text("⚠️ Этот запрос предназначен не вам.")
            return

        # 3. Проверяем баланс (если ставка > 0)
        if stake_cents > 0:
            bal_creator, _ = await get_balance(creator_id)
            bal_opponent, _ = await get_balance(opponent_id)

            if bal_creator < stake_cents:
                await callback.message.edit_text(f"❌ Не удалось начать: у создателя реванша недостаточно средств (${bal_creator/100:.2f}).")
                await bot.send_message(int(creator_id), f"❌ Реванш не начат: недостаточно средств (${bal_creator/100:.2f}) для ставки ${stake_cents/100:.2f}.")
                await delete_rematch_offer(offer_id, creator_id, opponent_id)
                return

            if bal_opponent < stake_cents:
                await callback.message.edit_text(f"❌ Не удалось начать: у вас недостаточно средств (${bal_opponent/100:.2f}) для ставки ${stake_cents/100:.2f}.")
                await delete_rematch_offer(offer_id, creator_id, opponent_id)
                return

        # 4. Получаем настройки старой игры (контроль времени)
        conn = await db_connect()
        try:
            old_game = await conn.fetchrow("SELECT base_sec, inc_sec FROM games WHERE match_id=$1", old_match_id)
            if not old_game:
                await callback.message.edit_text("❌ Не найдена информация о предыдущей игре.")
                return

            base_sec = int(old_game['base_sec'] or 300)
            inc_sec = int(old_game['inc_sec'] or 0)
        finally:
            await db_release(conn)

        # 5. Создаём новую игру
        new_match_id = uuid.uuid4().hex[:8]

        # Меняем цвета местами
        new_white_tg = opponent_id # Тот кто принял, играет белыми
        new_black_tg = creator_id # Тот кто предложил, играет черными
        new_white_tg_norm = normalize_tg_id(new_white_tg)
        new_black_tg_norm = normalize_tg_id(new_black_tg)

        white_token = uuid.uuid4().hex
        black_token = uuid.uuid4().hex

        # Сохраняем в БД
        conn = await db_connect()
        try:
            await conn.execute(
                """INSERT INTO games
                   (match_id, white_tg_id, black_tg_id, fen, base_sec, inc_sec,
                    stake_cents, ts_start, white_token, black_token)
                   VALUES ($1, $2, $3, $4, $5, $6, $7, NOW(), $8, $9)""",
                new_match_id, new_white_tg_norm, new_black_tg_norm,
                "startpos",
                base_sec, inc_sec, stake_cents,
                white_token, black_token
            )
        finally:
            await db_release(conn)

        # Создаём Match объект и добавляем в память
        new_match = Match(mid=new_match_id, base_sec=base_sec, inc_sec=inc_sec)
        new_match.white_tg = new_white_tg_norm
        new_match.black_tg = new_black_tg_norm
        ACTIVE_MATCHES_IN_MEMORY[new_match_id] = new_match

        # 6. Отправляем уведомления
        white_link = game_link(new_match_id, white_token)
        black_link = game_link(new_match_id, black_token)
        stake_text = f"💰 Ставка: ${stake_cents/100:.2f}" if stake_cents > 0 else "🆓 Бесплатная игра"

        try:
            # Сообщение тому, кто принял (белые)
            await bot.send_message(
                chat_id=int(new_white_tg),
                text=f"✅ Реванш принят! Вы играете БЕЛЫМИ.\n\n{stake_text}\n🔗 Ссылка на игру:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🎮 Играть", url=white_link)]
                ])
            )
        except Exception as e:
            print(f"[Rematch] Ошибка отправки сообщения белым: {e}")

        try:
            # Сообщение тому, кто предложил (черные)
            await bot.send_message(
                chat_id=int(new_black_tg),
                text=f"✅ Реванш принят! Вы играете ЧЁРНЫМИ.\n\n{stake_text}\n🔗 Ссылка на игру:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🎮 Играть", url=black_link)]
                ])
            )
        except Exception as e:
            print(f"[Rematch] Ошибка отправки сообщения чёрным: {e}")

        # Обновляем сообщение с кнопками
        await callback.message.edit_text("✅ Вы приняли реванш! Игра создана.")

        # 7. Удаляем предложение из Redis
        await delete_rematch_offer(offer_id, creator_id, opponent_id)

        print(f"[Rematch] Реванш (FSM) создан: {new_match_id} (W:{new_white_tg}, B:{new_black_tg}), Ставка: {stake_cents}")

    except Exception as e:
        print(f"[Rematch Accept] Ошибка: {e}")
        await callback.message.edit_text(f"❌ Ошибка при создании реванша: {e}")
        # На всякий случай чистим предложение, если оно еще существует
        await delete_rematch_offer(offer_id)



@router.callback_query(F.data == "cancel_rematch")
async def handle_cancel_rematch(callback: types.CallbackQuery, state: FSMContext):
    """Отмена создания реванша"""
    try:
        await callback.answer()
    except:
        pass  # Игнорируем ошибку таймаута callback
    await state.clear()
    try:
        await callback.message.edit_text("❌ Создание реванша отменено.")
    except:
        await callback.message.answer("❌ Создание реванша отменено.")

@router.callback_query(F.data.startswith("rematch_stake:"), FSMStates.rematch_offer_enter_stake)
async def handle_rematch_stake_button(callback: types.CallbackQuery, state: FSMContext):
    """Обработчик кнопок выбора ставки для реванша"""
    try:
        await callback.answer()
    except:
        pass  # Игнорируем ошибку таймаута callback

    stake_cents = int(callback.data.split(":")[1])
    await process_rematch_stake(callback.from_user.id, stake_cents, state, callback.message)

@router.message(FSMStates.rematch_offer_enter_stake)
async def handle_rematch_stake_text(message: types.Message, state: FSMContext):
    """Обработчик текстового ввода ставки для реванша"""
    if message.text and message.text.startswith("/cancel"):
        await state.clear()
        await message.answer("❌ Создание реванша отменено.")
        return

    try:
        stake_usd = float(message.text.replace("$", "").replace(",", "."))
        if stake_usd < 0:
            await message.answer("❌ Ставка не может быть отрицательной. Попробуйте снова:")
            return
        if stake_usd > 10000:
            await message.answer("❌ Максимальная ставка: $10,000. Попробуйте снова:")
            return

        stake_cents = int(stake_usd * 100)
        await process_rematch_stake(message.from_user.id, stake_cents, state, message)
    except ValueError:
        await message.answer("❌ Неверный формат. Введите число (например: 10 или 25.50):")

async def process_rematch_stake(user_id: int, stake_cents: int, state: FSMContext, message):
    """Обрабатывает выбранную ставку и создает предложение реванша"""
    try:
        user_id_str = str(user_id)
        data = await state.get_data()
        opponent_id = data.get("rematch_opponent_id")
        match_id = data.get("rematch_match_id")

        if not opponent_id or not match_id:
            await message.answer("❌ Ошибка: данные реванша не найдены.")
            await state.clear()
            return

        # Проверяем баланс игрока
        if stake_cents > 0:
            from app.core.wallet import get_balance
            balance, _ = await get_balance(user_id_str)
            if balance < stake_cents:
                await message.answer(
                    f"❌ Недостаточно средств.\n\n"
                    f"Ваш баланс: ${balance/100:.2f}\n"
                    f"Требуется: ${stake_cents/100:.2f}\n\n"
                    f"Пополните баланс через /wallet"
                )
                await state.clear()
                return

        # Создаем предложение реванша
        import uuid
        offer_id = uuid.uuid4().hex[:12]

        from app.core.game_store import create_rematch_offer
        success = await create_rematch_offer(
            offer_id=offer_id,
            match_id=match_id,
            creator_id=user_id_str,
            opponent_id=opponent_id,
            stake_cents=stake_cents
        )

        if not success:
            await message.answer("❌ Не удалось создать предложение реванша. Попробуйте позже.")
            await state.clear()
            return

        await state.clear()

        # Получаем имя игрока
        conn = await db_connect()
        try:
            # ✅ ИСПРАВЛЕНИЕ: Запрос имени через 'name' вместо 'username'
            row = await conn.fetchrow("SELECT name FROM users WHERE tg_id=$1", user_id_str)
            player_name = row['name'] if row and row['name'] else f"Игрок {user_id_str[:4]}"
        finally:
            await db_release(conn)

        # Отправляем предложение оппоненту
        stake_text = "🆓 Бесплатная игра" if stake_cents == 0 else f"💰 Ставка: ${stake_cents/100:.2f}"

        try:
            await bot.send_message(
                chat_id=int(opponent_id),
                text=f"🎮 {player_name} предлагает реванш!\n\n{stake_text}\n\nВыберите действие:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="✅ Принять ставку", callback_data=f"rematch_accept:{offer_id}")],
                    [InlineKeyboardButton(text="💰 Изменить ставку", callback_data=f"rematch_change:{offer_id}")],
                    [InlineKeyboardButton(text="❌ Отклонить", callback_data=f"rematch_decline:{offer_id}")]
                ])
            )
            await message.answer(f"✅ Предложение реванша отправлено!\n\n{stake_text}\n\nОжидайте ответа соперника...")
        except Exception as e:
            print(f"[Rematch] Ошибка отправки предложения: {e}")
            await message.answer("⚠️ Не удалось отправить предложение сопернику (возможно, он заблокировал бота).")
            from app.core.game_store import delete_rematch_offer
            await delete_rematch_offer(offer_id, user_id_str, opponent_id)

    except Exception as e:
        print(f"[Rematch] Ошибка process_rematch_stake: {e}")
        error_msg = str(e).replace("<", "&lt;").replace(">", "&gt;")
        await message.answer(f"❌ Произошла ошибка: {error_msg}")
        await state.clear()

@router.callback_query(F.data.startswith("rematch_change:"), FSMStates.rematch_counter_enter_stake)
async def handle_rematch_counter_button(callback: types.CallbackQuery, state: FSMContext):
    """Обработчик кнопок выбора контр-ставки"""
    try:
        await callback.answer()
    except:
        pass  # Игнорируем ошибку таймаута callback

    stake_cents = int(callback.data.split(":")[1])
    await process_rematch_counter(callback.from_user.id, stake_cents, state, callback.message)

@router.message(FSMStates.rematch_counter_enter_stake)
async def handle_rematch_counter_text(message: types.Message, state: FSMContext):
    """Обработчик текстового ввода контр-ставки"""
    if message.text and message.text.startswith("/cancel"):
        await state.clear()
        await message.answer("❌ Изменение ставки отменено.")
        return

    try:
        stake_usd = float(message.text.replace("$", "").replace(",", "."))
        if stake_usd < 0:
            await message.answer("❌ Ставка не может быть отрицательной. Попробуйте снова:")
            return
        if stake_usd > 10000:
            await message.answer("❌ Максимальная ставка: $10,000. Попробуйте снова:")
            return

        stake_cents = int(stake_usd * 100)
        await process_rematch_counter(message.from_user.id, stake_cents, state, message)
    except ValueError:
        await message.answer("❌ Неверный формат. Введите число (например: 10 или 25.50):")

async def process_rematch_counter(user_id: int, stake_cents: int, state: FSMContext, message):
    """Обрабатывает контр-предложение ставки"""
    try:
        user_id_str = str(user_id)
        data = await state.get_data()
        offer_id = data.get("rematch_offer_id")

        from app.core.game_store import get_rematch_offer, update_rematch_offer
        offer = await get_rematch_offer(offer_id)

        if not offer:
            await message.answer("⏰ Предложение реванша истекло.")
            await state.clear()
            return

        # Проверяем баланс
        if stake_cents > 0:
            from app.core.wallet import get_balance
            balance, _ = await get_balance(user_id_str)
            if balance < stake_cents:
                await message.answer(
                    f"❌ Недостаточно средств.\n\n"
                    f"Ваш баланс: ${balance/100:.2f}\n"
                    f"Требуется: ${stake_cents/100:.2f}"
                )
                await state.clear()
                return

        # Обновляем предложение
        success = await update_rematch_offer(offer_id, stake_cents, user_id_str)
        if not success:
            await message.answer("❌ Не удалось обновить предложение.")
            await state.clear()
            return

        await state.clear()

        # Определяем кто создатель, кто оппонент
        creator_id = offer["creator_id"]
        opponent_id = offer["opponent_id"]
        other_id = creator_id if user_id_str == opponent_id else opponent_id

        # Получаем имя игрока
        conn = await db_connect()
        try:
            # ✅ ИСПРАВЛЕНИЕ: Запрос имени через 'name' вместо 'username'
            row = await conn.fetchrow("SELECT name FROM users WHERE tg_id=$1", user_id_str)
            player_name = row['name'] if row and row['name'] else f"Игрок {user_id_str[:4]}"
        finally:
            await db_release(conn)

        stake_text = "🆓 Бесплатная игра" if stake_cents == 0 else f"💰 Ставка: ${stake_cents/100:.2f}"

        try:
            # ✅ ИСПРАВЛЕНИЕ: Используем тот же offer_id для кнопок
            await bot.send_message(
                chat_id=int(other_id),
                text=f"🎮 {player_name} предложил новую ставку!\n\n{stake_text}\n\nВыберите действие:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="✅ Принять ставку", callback_data=f"rematch_accept:{offer_id}")],
                    [InlineKeyboardButton(text="💰 Изменить ставку", callback_data=f"rematch_change:{offer_id}")],
                    [InlineKeyboardButton(text="❌ Отклонить", callback_data=f"rematch_decline:{offer_id}")]
                ])
            )
            # ✅ ИСПРАВЛЕНИЕ: Обновляем сообщение с кнопками для отправителя тоже
            try:
                await message.edit_text(
                    f"✅ Контр-предложение отправлено!\n\n{stake_text}\n\nОжидайте ответа...",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text="❌ Отменить", callback_data=f"rematch_decline:{offer_id}")]
                    ])
                )
            except:
                await message.answer(f"✅ Контр-предложение отправлено!\n\n{stake_text}")

        except Exception as e:
            print(f"[Rematch] Ошибка отправки контр-предложения: {e}")
            await message.answer("⚠️ Не удалось отправить предложение сопернику.")

    except Exception as e:
        print(f"[Rematch] Ошибка process_rematch_counter: {e}")
        error_msg = str(e).replace("<", "&lt;").replace(">", "&gt;")
        await message.answer(f"❌ Произошла ошибка: {error_msg}")
        await state.clear()

@router.callback_query(F.data.startswith("rematch_decline:"))
async def handle_rematch_decline(callback: types.CallbackQuery):
    """✅ ОБНОВЛЕНО: Обработчик кнопки 'Отклонить реванш' с новой Redis структурой"""
    await callback.answer()

    offer_id = callback.data.split(":", 1)[1]
    user_id_str = str(callback.from_user.id)

    from app.core.game_store import get_rematch_offer, delete_rematch_offer

    try:
        offer = await get_rematch_offer(offer_id)
        if not offer:
            await callback.message.edit_text("⏰ Предложение реванша истекло или уже обработано.")
            return

        creator_id = offer["creator_id"]
        opponent_id = offer["opponent_id"]

        # Проверяем что пользователь участник предложения
        if user_id_str not in [creator_id, opponent_id]:
            await callback.message.edit_text("⚠️ Это предложение не для вас.")
            return

        other_id = creator_id if user_id_str == opponent_id else opponent_id

        # Уведомляем другого игрока
        try:
            conn = await db_connect()
            try:
                # ✅ ИСПРАВЛЕНИЕ: Запрос имени через 'name' вместо 'username'
                row = await conn.fetchrow("SELECT name FROM users WHERE tg_id=$1", user_id_str)
                player_name = row['name'] if row and row['name'] else f"Игрок {user_id_str[:4]}"
            finally:
                await db_release(conn)

            await bot.send_message(
                chat_id=int(other_id),
                text=f"❌ {player_name} отклонил предложение реванша."
            )
        except Exception as e:
            print(f"[Rematch] Ошибка отправки уведомления: {e}")

        # Обновляем сообщение
        await callback.message.edit_text("❌ Вы отклонили реванш.")

        # Удаляем предложение
        await delete_rematch_offer(offer_id, creator_id, opponent_id)

        print(f"[Rematch] Предложение отклонено: {offer_id}")

    except Exception as e:
        print(f"[Rematch Decline] Ошибка: {e}")
        await callback.message.edit_text(f"❌ Ошибка: {e}")

# --- Match Confirmation Handlers ---

@router.callback_query(F.data.startswith("match_confirm_"))
async def handle_match_confirm(callback: types.CallbackQuery):
    """Обработчик подтверждения участия в матче"""
    await callback.answer()

    match_id = callback.data.split("match_confirm_")[1]
    user_id = str(callback.from_user.id)

    from app.instances import redis as redis_client
    match_confirm_key = f"match_confirm:{match_id}"

    # Получаем данные подтверждения
    confirm_data_str = await redis_client.get(match_confirm_key)
    if not confirm_data_str:
        await callback.message.edit_text("⏰ Время на подтверждение истекло. Матч отменен.")
        return

    confirm_data = json.loads(confirm_data_str)
    white_id = confirm_data["white_id"]
    black_id = confirm_data["black_id"]

    # Определяем цвет игрока
    if user_id == white_id:
        confirm_data["white_confirmed"] = True
        color_text = "Белые"
    elif user_id == black_id:
        confirm_data["black_confirmed"] = True
        color_text = "Чёрные"
    else:
        await callback.message.edit_text("❌ Это не ваш матч")
        return

    # Сохраняем обновленные данные
    await redis_client.setex(match_confirm_key, 300, json.dumps(confirm_data))

    # Обновляем сообщение игрока
    await callback.message.edit_text(
        f"✅ Вы подтвердили участие ({color_text})\n\n"
        f"⏳ Ожидаем подтверждения соперника...",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="❌ Отменить", callback_data=f"match_decline_{match_id}")
        ]])
    )

    # Проверяем, подтвердили ли оба игрока
    if confirm_data["white_confirmed"] and confirm_data["black_confirmed"]:
        # ✅ ОБА ПОДТВЕРДИЛИ - НАЧИНАЕМ ИГРУ
        white_token = confirm_data["white_token"]
        black_token = confirm_data["black_token"]

        white_link = game_link(match_id, white_token)
        black_link = game_link(match_id, black_token)

        # Отправляем ссылки на игру
        kb_white = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="♟ Играть Белыми", url=white_link)
        ]])
        kb_black = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="♟ Играть Чёрными", url=black_link)
        ]])

        try:
            await bot.send_message(
                int(white_id),
                f"✅ <b>Оба игрока подтвердили участие!</b>\n\n"
                f"🎮 Игра началась. Удачи!",
                reply_markup=kb_white
            )
        except Exception as e:
            print(f"[Match Confirm] Ошибка отправки белым: {e}")

        try:
            await bot.send_message(
                int(black_id),
                f"✅ <b>Оба игрока подтвердили участие!</b>\n\n"
                f"🎮 Игра началась. Удачи!",
                reply_markup=kb_black
            )
        except Exception as e:
            print(f"[Match Confirm] Ошибка отправки черным: {e}")

        # Удаляем данные подтверждения
        await redis_client.delete(match_confirm_key)

        print(f"[Match Confirm] Матч {match_id} подтвержден обоими игроками")

@router.callback_query(F.data.startswith("match_decline_"))
async def handle_match_decline(callback: types.CallbackQuery):
    """Обработчик отклонения матча"""
    await callback.answer()

    match_id = callback.data.split("match_decline_")[1]
    user_id = str(callback.from_user.id)

    from app.instances import redis as redis_client
    match_confirm_key = f"match_confirm:{match_id}"

    # Получаем данные подтверждения
    confirm_data_str = await redis_client.get(match_confirm_key)
    if not confirm_data_str:
        await callback.message.edit_text("⏰ Матч уже отменен или завершен.")
        return

    confirm_data = json.loads(confirm_data_str)
    white_id = confirm_data["white_id"]
    black_id = confirm_data["black_id"]
    stake_cents = confirm_data["stake_cents"]

    # Определяем, кто отклонил
    if user_id == white_id:
        decliner_name = callback.from_user.full_name
        opponent_id = black_id
    elif user_id == black_id:
        decliner_name = callback.from_user.full_name
        opponent_id = white_id
    else:
        await callback.message.edit_text("❌ Это не ваш матч")
        return

    # ✅ ОТМЕНЯЕМ МАТЧ
    # 1. Возвращаем деньги обоим игрокам
    if stake_cents > 0:
        from app.core.wallet import wallet_unlock
        try:
            # Разблокируем ставки (если они были заблокированы)
            conn = await db_connect()
            try:
                # Проверяем, были ли заблокированы ставки
                locks = await conn.fetch(
                    "SELECT tg_id FROM wallet_tx WHERE match_id=$1 AND kind='stake_lock' AND status='completed'",
                    match_id
                )
                for lock in locks:
                    await wallet_unlock(lock['tg_id'], stake_cents, match_id, "match_declined")
            finally:
                await db_release(conn)
        except Exception as e:
            print(f"[Match Decline] Ошибка возврата ставок: {e}")

    # 2. Удаляем игру из БД
    conn = await db_connect()
    try:
        await conn.execute("DELETE FROM games WHERE match_id=$1", match_id)
    finally:
        await db_release(conn)

    # 3. Удаляем из Redis
    await redis_client.delete(match_confirm_key)
    from app.core.game_store import delete_game_state
    await delete_game_state(match_id)

    # 4. Уведомляем игроков
    await callback.message.edit_text(
        f"❌ <b>Матч отменен</b>\n\n"
        f"Вы отклонили участие в игре."
    )

    try:
        await bot.send_message(
            int(opponent_id),
            f"❌ <b>Матч отменен</b>\n\n"
            f"{decliner_name} отклонил участие в игре.\n"
            f"Ставки возвращены."
        )
    except Exception as e:
        print(f"[Match Decline] Ошибка уведомления оппонента: {e}")

    print(f"[Match Decline] Матч {match_id} отменен игроком {user_id}")

# --- Rematch Handlers ---

@router.callback_query(F.data.startswith("rematch_accept:"))
async def handle_rematch_accept_deprecated(callback: types.CallbackQuery, state: FSMContext):
    """УСТАРЕЛО: Реванш теперь только в игре"""
    await callback.answer("Используйте кнопку реванша в игре", show_alert=True)
    return

@router.callback_query(F.data.startswith("rematch_accept_old:"))
async def handle_rematch_accept(callback: types.CallbackQuery, state: FSMContext):
    """
    ✅ ОБНОВЛЕННЫЙ Обработчик кнопки 'Принять реванш'.
    Использует FSM-совместимую логику (get_rematch_offer)
    """
    await callback.answer()

    offer_id = callback.data.split(":", 1)[1]
    user_id_str = str(callback.from_user.id)

    from app.core.game_store import get_rematch_offer, delete_rematch_offer
    from app.handlers.web_handlers import ACTIVE_MATCHES_IN_MEMORY # Нам все еще нужен этот кэш
    from app.core.config import TIME_CONTROLS, DEFAULT_GAME_TIME_SECONDS, DEFAULT_INCREMENT_SECONDS

    try:
        # 1. Получаем предложение из Redis (правильным способом)
        offer = await get_rematch_offer(offer_id)
        if not offer:
            await callback.message.edit_text("⏰ Запрос на реванш истёк или уже обработан.")
            return

        creator_id = offer["creator_id"]
        opponent_id = offer["opponent_id"]
        old_match_id = offer["match_id"]
        stake_cents = int(offer["stake_cents"])

        # 2. Проверяем, что кнопку нажал оппонент
        if user_id_str != opponent_id:
            await callback.message.edit_text("⚠️ Этот запрос предназначен не вам.")
            return

        # 3. Проверяем баланс (если ставка > 0)
        if stake_cents > 0:
            bal_creator, _ = await get_balance(creator_id)
            bal_opponent, _ = await get_balance(opponent_id)

            if bal_creator < stake_cents:
                await callback.message.edit_text(f"❌ Не удалось начать: у создателя реванша недостаточно средств (${bal_creator/100:.2f}).")
                await bot.send_message(int(creator_id), f"❌ Реванш не начат: недостаточно средств (${bal_creator/100:.2f}) для ставки ${stake_cents/100:.2f}.")
                await delete_rematch_offer(offer_id, creator_id, opponent_id)
                return

            if bal_opponent < stake_cents:
                await callback.message.edit_text(f"❌ Не удалось начать: у вас недостаточно средств (${bal_opponent/100:.2f}) для ставки ${stake_cents/100:.2f}.")
                await delete_rematch_offer(offer_id, creator_id, opponent_id)
                return

        # 4. Получаем настройки старой игры (контроль времени)
        conn = await db_connect()
        try:
            old_game = await conn.fetchrow("SELECT base_sec, inc_sec FROM games WHERE match_id=$1", old_match_id)
            if not old_game:
                await callback.message.edit_text("❌ Не найдена информация о предыдущей игре.")
                return

            base_sec = int(old_game['base_sec'] or 300)
            inc_sec = int(old_game['inc_sec'] or 0)
        finally:
            await db_release(conn)

        # 5. Создаём новую игру
        new_match_id = uuid.uuid4().hex[:8]

        # Меняем цвета местами
        new_white_tg = opponent_id # Тот кто принял, играет белыми
        new_black_tg = creator_id # Тот кто предложил, играет черными
        new_white_tg_norm = normalize_tg_id(new_white_tg)
        new_black_tg_norm = normalize_tg_id(new_black_tg)

        white_token = uuid.uuid4().hex
        black_token = uuid.uuid4().hex

        # Сохраняем в БД
        conn = await db_connect()
        try:
            await conn.execute(
                """INSERT INTO games
                   (match_id, white_tg_id, black_tg_id, fen, base_sec, inc_sec,
                    stake_cents, ts_start, white_token, black_token)
                   VALUES ($1, $2, $3, $4, $5, $6, $7, NOW(), $8, $9)""",
                new_match_id, new_white_tg_norm, new_black_tg_norm,
                "startpos",
                base_sec, inc_sec, stake_cents,
                white_token, black_token
            )
        finally:
            await db_release(conn)

        # Создаём Match объект и добавляем в память
        new_match = Match(mid=new_match_id, base_sec=base_sec, inc_sec=inc_sec)
        new_match.white_tg = new_white_tg_norm
        new_match.black_tg = new_black_tg_norm
        ACTIVE_MATCHES_IN_MEMORY[new_match_id] = new_match

        # 6. Отправляем уведомления
        white_link = game_link(new_match_id, white_token)
        black_link = game_link(new_match_id, black_token)
        stake_text = f"💰 Ставка: ${stake_cents/100:.2f}" if stake_cents > 0 else "🆓 Бесплатная игра"

        try:
            # Сообщение тому, кто принял (белые)
            await bot.send_message(
                chat_id=int(new_white_tg),
                text=f"✅ Реванш принят! Вы играете БЕЛЫМИ.\n\n{stake_text}\n🔗 Ссылка на игру:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🎮 Играть", url=white_link)]
                ])
            )
        except Exception as e:
            print(f"[Rematch] Ошибка отправки сообщения белым: {e}")

        try:
            # Сообщение тому, кто предложил (черные)
            await bot.send_message(
                chat_id=int(new_black_tg),
                text=f"✅ Реванш принят! Вы играете ЧЁРНЫМИ.\n\n{stake_text}\n🔗 Ссылка на игру:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🎮 Играть", url=black_link)]
                ])
            )
        except Exception as e:
            print(f"[Rematch] Ошибка отправки сообщения чёрным: {e}")

        # Обновляем сообщение с кнопками
        await callback.message.edit_text("✅ Вы приняли реванш! Игра создана.")

        # 7. Удаляем предложение из Redis
        await delete_rematch_offer(offer_id, creator_id, opponent_id)

        print(f"[Rematch] Реванш (FSM) создан: {new_match_id} (W:{new_white_tg}, B:{new_black_tg}), Ставка: {stake_cents}")

    except Exception as e:
        print(f"[Rematch Accept] Ошибка: {e}")
        await callback.message.edit_text(f"❌ Ошибка при создании реванша: {e}")
        # На всякий случай чистим предложение, если оно еще существует
        await delete_rematch_offer(offer_id)



@router.callback_query(F.data == "cancel_rematch")
async def handle_cancel_rematch(callback: types.CallbackQuery, state: FSMContext):
    """Отмена создания реванша"""
    try:
        await callback.answer()
    except:
        pass  # Игнорируем ошибку таймаута callback
    await state.clear()
    try:
        await callback.message.edit_text("❌ Создание реванша отменено.")
    except:
        await callback.message.answer("❌ Создание реванша отменено.")

@router.callback_query(F.data.startswith("rematch_stake:"), FSMStates.rematch_offer_enter_stake)
async def handle_rematch_stake_button(callback: types.CallbackQuery, state: FSMContext):
    """Обработчик кнопок выбора ставки для реванша"""
    try:
        await callback.answer()
    except:
        pass  # Игнорируем ошибку таймаута callback

    stake_cents = int(callback.data.split(":")[1])
    await process_rematch_stake(callback.from_user.id, stake_cents, state, callback.message)

@router.message(FSMStates.rematch_offer_enter_stake)
async def handle_rematch_stake_text(message: types.Message, state: FSMContext):
    """Обработчик текстового ввода ставки для реванша"""
    if message.text and message.text.startswith("/cancel"):
        await state.clear()
        await message.answer("❌ Создание реванша отменено.")
        return

    try:
        stake_usd = float(message.text.replace("$", "").replace(",", "."))
        if stake_usd < 0:
            await message.answer("❌ Ставка не может быть отрицательной. Попробуйте снова:")
            return
        if stake_usd > 10000:
            await message.answer("❌ Максимальная ставка: $10,000. Попробуйте снова:")
            return

        stake_cents = int(stake_usd * 100)
        await process_rematch_stake(message.from_user.id, stake_cents, state, message)
    except ValueError:
        await message.answer("❌ Неверный формат. Введите число (например: 10 или 25.50):")

async def process_rematch_stake(user_id: int, stake_cents: int, state: FSMContext, message):
    """Обрабатывает выбранную ставку и создает предложение реванша"""
    try:
        user_id_str = str(user_id)
        data = await state.get_data()
        opponent_id = data.get("rematch_opponent_id")
        match_id = data.get("rematch_match_id")

        if not opponent_id or not match_id:
            await message.answer("❌ Ошибка: данные реванша не найдены.")
            await state.clear()
            return

        # Проверяем баланс игрока
        if stake_cents > 0:
            from app.core.wallet import get_balance
            balance, _ = await get_balance(user_id_str)
            if balance < stake_cents:
                await message.answer(
                    f"❌ Недостаточно средств.\n\n"
                    f"Ваш баланс: ${balance/100:.2f}\n"
                    f"Требуется: ${stake_cents/100:.2f}\n\n"
                    f"Пополните баланс через /wallet"
                )
                await state.clear()
                return

        # Создаем предложение реванша
        import uuid
        offer_id = uuid.uuid4().hex[:12]

        from app.core.game_store import create_rematch_offer
        success = await create_rematch_offer(
            offer_id=offer_id,
            match_id=match_id,
            creator_id=user_id_str,
            opponent_id=opponent_id,
            stake_cents=stake_cents
        )

        if not success:
            await message.answer("❌ Не удалось создать предложение реванша. Попробуйте позже.")
            await state.clear()
            return

        await state.clear()

        # Получаем имя игрока
        conn = await db_connect()
        try:
            # ✅ ИСПРАВЛЕНИЕ: Запрос имени через 'name' вместо 'username'
            row = await conn.fetchrow("SELECT name FROM users WHERE tg_id=$1", user_id_str)
            player_name = row['name'] if row and row['name'] else f"Игрок {user_id_str[:4]}"
        finally:
            await db_release(conn)

        # Отправляем предложение оппоненту
        stake_text = "🆓 Бесплатная игра" if stake_cents == 0 else f"💰 Ставка: ${stake_cents/100:.2f}"

        try:
            await bot.send_message(
                chat_id=int(opponent_id),
                text=f"🎮 {player_name} предлагает реванш!\n\n{stake_text}\n\nВыберите действие:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="✅ Принять ставку", callback_data=f"rematch_accept:{offer_id}")],
                    [InlineKeyboardButton(text="💰 Изменить ставку", callback_data=f"rematch_change:{offer_id}")],
                    [InlineKeyboardButton(text="❌ Отклонить", callback_data=f"rematch_decline:{offer_id}")]
                ])
            )
            await message.answer(f"✅ Предложение реванша отправлено!\n\n{stake_text}\n\nОжидайте ответа соперника...")
        except Exception as e:
            print(f"[Rematch] Ошибка отправки предложения: {e}")
            await message.answer("⚠️ Не удалось отправить предложение сопернику (возможно, он заблокировал бота).")
            from app.core.game_store import delete_rematch_offer
            await delete_rematch_offer(offer_id, user_id_str, opponent_id)

    except Exception as e:
        print(f"[Rematch] Ошибка process_rematch_stake: {e}")
        error_msg = str(e).replace("<", "&lt;").replace(">", "&gt;")
        await message.answer(f"❌ Произошла ошибка: {error_msg}")
        await state.clear()

@router.callback_query(F.data.startswith("rematch_change:"), FSMStates.rematch_counter_enter_stake)
async def handle_rematch_counter_button(callback: types.CallbackQuery, state: FSMContext):
    """Обработчик кнопок выбора контр-ставки"""
    try:
        await callback.answer()
    except:
        pass  # Игнорируем ошибку таймаута callback

    stake_cents = int(callback.data.split(":")[1])
    await process_rematch_counter(callback.from_user.id, stake_cents, state, callback.message)

@router.message(FSMStates.rematch_counter_enter_stake)
async def handle_rematch_counter_text(message: types.Message, state: FSMContext):
    """Обработчик текстового ввода контр-ставки"""
    if message.text and message.text.startswith("/cancel"):
        await state.clear()
        await message.answer("❌ Изменение ставки отменено.")
        return

    try:
        stake_usd = float(message.text.replace("$", "").replace(",", "."))
        if stake_usd < 0:
            await message.answer("❌ Ставка не может быть отрицательной. Попробуйте снова:")
            return
        if stake_usd > 10000:
            await message.answer("❌ Максимальная ставка: $10,000. Попробуйте снова:")
            return

        stake_cents = int(stake_usd * 100)
        await process_rematch_counter(message.from_user.id, stake_cents, state, message)
    except ValueError:
        await message.answer("❌ Неверный формат. Введите число (например: 10 или 25.50):")

async def process_rematch_counter(user_id: int, stake_cents: int, state: FSMContext, message):
    """Обрабатывает контр-предложение ставки"""
    try:
        user_id_str = str(user_id)
        data = await state.get_data()
        offer_id = data.get("rematch_offer_id")

        from app.core.game_store import get_rematch_offer, update_rematch_offer
        offer = await get_rematch_offer(offer_id)

        if not offer:
            await message.answer("⏰ Предложение реванша истекло.")
            await state.clear()
            return

        # Проверяем баланс
        if stake_cents > 0:
            from app.core.wallet import get_balance
            balance, _ = await get_balance(user_id_str)
            if balance < stake_cents:
                await message.answer(
                    f"❌ Недостаточно средств.\n\n"
                    f"Ваш баланс: ${balance/100:.2f}\n"
                    f"Требуется: ${stake_cents/100:.2f}"
                )
                await state.clear()
                return

        # Обновляем предложение
        success = await update_rematch_offer(offer_id, stake_cents, user_id_str)
        if not success:
            await message.answer("❌ Не удалось обновить предложение.")
            await state.clear()
            return

        await state.clear()

        # Определяем кто создатель, кто оппонент
        creator_id = offer["creator_id"]
        opponent_id = offer["opponent_id"]
        other_id = creator_id if user_id_str == opponent_id else opponent_id

        # Получаем имя игрока
        conn = await db_connect()
        try:
            # ✅ ИСПРАВЛЕНИЕ: Запрос имени через 'name' вместо 'username'
            row = await conn.fetchrow("SELECT name FROM users WHERE tg_id=$1", user_id_str)
            player_name = row['name'] if row and row['name'] else f"Игрок {user_id_str[:4]}"
        finally:
            await db_release(conn)

        stake_text = "🆓 Бесплатная игра" if stake_cents == 0 else f"💰 Ставка: ${stake_cents/100:.2f}"

        try:
            # ✅ ИСПРАВЛЕНИЕ: Используем тот же offer_id для кнопок
            await bot.send_message(
                chat_id=int(other_id),
                text=f"🎮 {player_name} предложил новую ставку!\n\n{stake_text}\n\nВыберите действие:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="✅ Принять ставку", callback_data=f"rematch_accept:{offer_id}")],
                    [InlineKeyboardButton(text="💰 Изменить ставку", callback_data=f"rematch_change:{offer_id}")],
                    [InlineKeyboardButton(text="❌ Отклонить", callback_data=f"rematch_decline:{offer_id}")]
                ])
            )
            # ✅ ИСПРАВЛЕНИЕ: Обновляем сообщение с кнопками для отправителя тоже
            try:
                await message.edit_text(
                    f"✅ Контр-предложение отправлено!\n\n{stake_text}\n\nОжидайте ответа...",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text="❌ Отменить", callback_data=f"rematch_decline:{offer_id}")]
                    ])
                )
            except:
                await message.answer(f"✅ Контр-предложение отправлено!\n\n{stake_text}")

        except Exception as e:
            print(f"[Rematch] Ошибка отправки контр-предложения: {e}")
            await message.answer("⚠️ Не удалось отправить предложение сопернику.")

    except Exception as e:
        print(f"[Rematch] Ошибка process_rematch_counter: {e}")
        error_msg = str(e).replace("<", "&lt;").replace(">", "&gt;")
        await message.answer(f"❌ Произошла ошибка: {error_msg}")
        await state.clear()

@router.callback_query(F.data.startswith("rematch_decline:"))
async def handle_rematch_decline(callback: types.CallbackQuery):
    """✅ ОБНОВЛЕНО: Обработчик кнопки 'Отклонить реванш' с новой Redis структурой"""
    await callback.answer()

    offer_id = callback.data.split(":", 1)[1]
    user_id_str = str(callback.from_user.id)

    from app.core.game_store import get_rematch_offer, delete_rematch_offer

    try:
        offer = await get_rematch_offer(offer_id)
        if not offer:
            await callback.message.edit_text("⏰ Предложение реванша истекло или уже обработано.")
            return

        creator_id = offer["creator_id"]
        opponent_id = offer["opponent_id"]

        # Проверяем что пользователь участник предложения
        if user_id_str not in [creator_id, opponent_id]:
            await callback.message.edit_text("⚠️ Это предложение не для вас.")
            return

        other_id = creator_id if user_id_str == opponent_id else opponent_id

        # Уведомляем другого игрока
        try:
            conn = await db_connect()
            try:
                # ✅ ИСПРАВЛЕНИЕ: Запрос имени через 'name' вместо 'username'
                row = await conn.fetchrow("SELECT name FROM users WHERE tg_id=$1", user_id_str)
                player_name = row['name'] if row and row['name'] else f"Игрок {user_id_str[:4]}"
            finally:
                await db_release(conn)

            await bot.send_message(
                chat_id=int(other_id),
                text=f"❌ {player_name} отклонил предложение реванша."
            )
        except Exception as e:
            print(f"[Rematch] Ошибка отправки уведомления: {e}")

        # Обновляем сообщение
        await callback.message.edit_text("❌ Вы отклонили реванш.")

        # Удаляем предложение
        await delete_rematch_offer(offer_id, creator_id, opponent_id)

        print(f"[Rematch] Предложение отклонено: {offer_id}")

    except Exception as e:
        print(f"[Rematch Decline] Ошибка: {e}")
        await callback.message.edit_text(f"❌ Ошибка: {e}")
</new_str>
</changes>
<replit_final_file>
import datetime
import uuid
import random
import math
import json
import time # Добавлен импорт time
from aiogram import Router, types, F
from aiogram.filters import CommandStart, Command, CommandObject, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, BotCommand, ReplyKeyboardRemove
import asyncpg # ❗️ НОВОЕ: Импортируем для аннотации типов
from typing import Optional

# Импорт главных объектов из app.instances
from app.instances import router, bot, dp, FSMStates

# Импорты из других частей приложения
from app.core.config import *
from app.core.database import *

# --- ❗️ ИСПРАВЛЕНИЕ ЗДЕСЬ ❗️ ---
# (Импорты в порядке)
from app.core.wallet import (
    _to_usd, get_balance, create_tx, wallet_lock,
    wallet_adjust, wallet_unlock
)
from app.core.game_store import (
    load_waiting_pool, save_waiting_pool, delete_cached_rating,
    delete_game_state
)
# --- ❗️ КОНЕЦ ИСПРАВЛЕНИЯ ❗️ ---

from app.game.state import Match, get_rating_pool
from app.game.logic import load_match_from_db

# --- FSM States (УДАЛЕНО - теперь в app.instances) ---

# --- Утилиты Бота ---

def game_link(mid: str, token: Optional[str] = None) -> str:
    """Генерирует веб-ссылку на игру."""
    base = f"{PUBLIC_BASE}/web/index.html?mid={mid}"
    if token: base += f"&token={token}"
    return base

# ❗️ ИЗМЕНЕНИЕ: Функция теперь принимает 'conn' (Connection) вместо 'cur' (Cursor)
# ✅ ИСПРАВЛЕНИЕ: Принимает normalized tg_id (str или None)
async def _get_player_cpl_stats(conn: asyncpg.Connection, tg_id: Optional[str]) -> (Optional[float], int):
    """(Для /check_player) Получает CPL-статистику по игроку."""
    # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1, $2'
    stats_row = await conn.fetchrow(
        """
        SELECT AVG(player_cpl) as avg_cpl, COUNT(match_id) as game_count
        FROM (
            SELECT
                g.match_id,
                a.white_cpl as player_cpl
            FROM games g
            JOIN analysis_queue a ON g.match_id = a.match_id
            WHERE g.white_tg_id = $1 AND a.status = 'done' AND a.white_cpl IS NOT NULL
            UNION ALL
            SELECT
                g.match_id,
                a.black_cpl as player_cpl
            FROM games g
            JOIN analysis_queue a ON g.match_id = a.match_id
            WHERE g.black_tg_id = $2 AND a.status = 'done' AND a.black_cpl IS NOT NULL
        ) AS PlayerCPLs
        """, # ❗️ SQL ИЗМЕНЕНИЕ: Добавлен псевдоним AS
        tg_id, tg_id
    )

    if stats_row and stats_row['avg_cpl'] is not None:
        return stats_row['avg_cpl'], stats_row['game_count']
    return None, 0

def _is_admin(user_id) -> bool:
    """(Для админ-команд) Проверяет, является ли user_id админом."""
    if not ADMIN_TG_ID:
        return False
    user_id_str = str(user_id).strip()
    admin_id_str = str(ADMIN_TG_ID).strip()
    return user_id_str == admin_id_str

# --- Основные Хэндлеры Команд ---

@router.message(CommandStart())
async def on_start_unified(m: types.Message, command: Optional[CommandObject] = None, state: FSMContext = None):
    """Обработчик /start, включая deep-link (приглашения)."""
    if state: await state.clear()

    user = m.from_user
    if not user:
        await m.answer("Не удалось получить информацию о вас.")
        return

    user_id_str = str(user.id)
    await ensure_user(user_id_str, user.full_name) # ❗️ await (OK)

    if command and command.args:
        # --- ❗️ ЛОГИКА DEEP LINK ❗️ ---
        payload = command.args
        print(f"[TG] Deep link start from {user.id} with payload: {payload}")

        # ✅ Обработка параметра "new" - запуск поиска игры
        if payload == "new":
            print(f"[TG] Auto-starting /new for {user.id}")
            # Перенаправляем на команду /new
            await cmd_new(m)
            return

        # Логика присоединения по токену
        if not (payload and payload.startswith("join_")):
            await m.answer("Неизвестная или устаревшая ссылка-приглашение.")
            return

        token = payload.split("join_", 1)[1]

        conn = await db_connect() # ❗️ await (OK)
        game_row = None
        creator_id = None
        my_color_text = ""
        is_white_token = False
        mid = ""

        try:
            # ❗️ ИЗМЕНЕНИЕ: Оборачиваем в транзакцию
            async with conn.transaction():
                # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1, $2', .fetchone() -> .fetchrow()
                game_row = await conn.fetchrow(
                    "SELECT match_id, white_tg_id, black_tg_id, white_token, stake_cents FROM games WHERE (white_token = $1 OR black_token = $2) AND result IS NULL",
                    token, token
                )

                if not game_row:
                    # ❗️ ВАЖНО: Мы не можем использовать await m.answer() внутри транзакции,
                    # поэтому мы просто выходим и обрабатываем None снаружи
                    game_row = None
                else:
                    mid = game_row['match_id']
                    is_white_token = (game_row['white_token'] == token)

                    if is_white_token and game_row['white_tg_id']:
                        await m.answer("Ошибка. Этот слот (Белые) в игре уже занят.")
                        return # ❗️ Прерываем транзакцию
                    if not is_white_token and game_row['black_tg_id']:
                        await m.answer("Ошибка. Этот слот (Черные) в игре уже занят.")
                        return # ❗️ Прерываем транзакцию

                    opponent_color_text = ""

                    # ✅ ИСПРАВЛЕНИЕ: Нормализуем tg_id для SQL
                    joiner_tg_id = normalize_tg_id(user_id_str)
                    stake_cents = int(game_row['stake_cents'] or 0)

                    if is_white_token:
                        my_color_text = "Белыми"
                        opponent_color_text = "Черными"
                        creator_id = game_row['black_tg_id']
                        # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1, $2'
                        await conn.execute("UPDATE games SET white_tg_id = $1, white_token = NULL WHERE match_id = $2", joiner_tg_id, mid)
                    else:
                        my_color_text = "Черными"
                        opponent_color_text = "Белыми"
                        creator_id = game_row['white_tg_id']
                        # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1, $2'
                        await conn.execute("UPDATE games SET black_tg_id = $1, black_token = NULL WHERE match_id = $2", joiner_tg_id, mid)

        except Exception as e:
            print(f"[TG] Ошибка /start join: {e}")
            await m.answer(f"Ошибка базы данных при присоединении к игре: {e}")
            await db_release(conn)
            return
        finally:
            await db_release(conn)

        # --- Обработка после транзакции ---
        if not game_row:
             await m.answer(f"Ошибка. Приглашение не найдено (возможно, оно уже принято или отменено).")
             return

        if not mid or not creator_id:
             # Этого не должно случиться, если транзакция прошла, но на всякий случай
             await m.answer("Критическая ошибка: не удалось активировать матч.")
             return

        # Проверяем баланс, если есть ставка
        if stake_cents > 0:
            conn_balance = await db_connect()
            try:
                row_balance = await conn_balance.fetchrow("SELECT balance_cents FROM users WHERE tg_id=$1", user_id_str)
                balance = int(row_balance['balance_cents']) if row_balance else 0
                if balance < stake_cents:
                    await m.answer(
                        f"❌ Недостаточно средств для ставки ${_to_usd(stake_cents)}\n"
                        f"Ваш баланс: ${_to_usd(balance)}\n\n"
                        f"Пополните кошелек командой /wallet",
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                            InlineKeyboardButton(text="💰 Кошелек", callback_data="cmd_wallet")
                        ]])
                    )
                    return
            finally:
                await db_release(conn_balance)


        print(f"[Invite] Игрок {user_id_str} присоединился к игре {mid} (играет {my_color_text})")

        try:
            creator_user_info = await bot.get_chat(int(creator_id))
            creator_name = f"@{creator_user_info.username}" if creator_user_info.username else creator_user_info.full_name
            joiner_name = f"@{user.username}" if user.username else user.full_name

            kb_joiner = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=f"♟ Играть {my_color_text}", url=game_link(mid, token=token))]])
            stake_text = f"\n💰 Ставка: ${_to_usd(stake_cents)}" if stake_cents > 0 else ""
            await m.answer(f"✅ Вы присоединились к игре против {creator_name}!{stake_text}\nВы играете **{my_color_text}**.", reply_markup=kb_joiner)
            await bot.send_message(int(creator_id), f"✅ {joiner_name} присоединился к вашей игре (ID: `{mid}`)!\nОн играет **{my_color_text}**.{stake_text}\n\nИгра начинается!")
        except Exception as e:
            print(f"[TG Error] Не смог уведомить игроков о старте приватной игры {mid}: {e}")

    else:
        # --- Обычный /start ---
        print("[TG] /start (normal) from", m.from_user.id)
        text = ("♟️ <b>Добро пожаловать в шахматный бот!</b>\n\n"
                "🎮 Выберите действие из меню ниже:\n\n"
                "⚠️ Начиная игру, вы автоматически соглашаетесь с правилами честной игры.")

        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🚀 Найти игру", callback_data="cmd_new")],
            [InlineKeyboardButton(text="🤖 Играть с ботом", callback_data="cmd_bot")],
            [InlineKeyboardButton(text="🤝 Создать игру для друга", callback_data="cmd_invite")],
            [InlineKeyboardButton(text="💼 Кошелек", callback_data="cmd_wallet")],
            [InlineKeyboardButton(text="🏆 Мой рейтинг", callback_data="cmd_rating")],
            [InlineKeyboardButton(text="🏅 Топ-10 игроков", callback_data="cmd_top")],
            [InlineKeyboardButton(text="💬 Поддержка", callback_data="cmd_support")],
            [InlineKeyboardButton(text="👥 Сообщество", callback_data="cmd_community")],
            [InlineKeyboardButton(text="📜 Правила игры", callback_data="cmd_tos")]
        ])

        await m.answer(text, reply_markup=keyboard)

        if _is_admin(m.from_user.id):
            admin_text = "<b>👑 Админ-панель</b>\n\nВыберите действие:"

            admin_keyboard = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="👑 Установить рейтинг", callback_data="admin_setrating")],
                [InlineKeyboardButton(text="🕵️ Досье игрока", callback_data="admin_check_player")],
                [InlineKeyboardButton(text="🚫 Забанить", callback_data="admin_ban")],
                [InlineKeyboardButton(text="✅ Разбанить", callback_data="admin_unban")],
                [InlineKeyboardButton(text="🔄 Пере-анализ", callback_data="admin_re_analyze")],
                [InlineKeyboardButton(text="📜 Список банов", callback_data="admin_banned_list")],
                [InlineKeyboardButton(text="🔍 Поиск по банам", callback_data="admin_search_banned")],
                [InlineKeyboardButton(text="🏆 Топ читеров", callback_data="admin_audit_cpl")],
                [InlineKeyboardButton(text="⏳ Заявки кошелька", callback_data="admin_pending")],
                [InlineKeyboardButton(text="💳 Зачислить токены", callback_data="admin_credit")],
                [InlineKeyboardButton(text="🎯 Установить ставку", callback_data="admin_setstake")]
            ])

            await m.answer(admin_text, reply_markup=admin_keyboard)

# --- Обработчики кнопок главного меню ---
@router.callback_query(F.data == "cmd_new")
async def cb_cmd_new(c: types.CallbackQuery, state: FSMContext):
    await c.answer()
    await cmd_new(c.message, state)

@router.callback_query(F.data == "cmd_invite")
async def cb_cmd_invite(c: types.CallbackQuery):
    await c.answer()
    await cmd_invite(c.message)

@router.message(Command("invite"))
async def cmd_invite(m: types.Message):
    """Команда /invite - создание игры для друга с выбором времени"""
    user = m.from_user
    if not user:
        await m.answer("Не удалось получить информацию о вас.")
        return

    user_id_str = str(user.id)
    await ensure_user(user_id_str, user.full_name)

    # Показываем выбор контроля времени
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⚡️ Блиц (3+0)", callback_data="invite_time_blitz_3_0")],
        [InlineKeyboardButton(text="⚡️ Блиц (5+0)", callback_data="invite_time_blitz_5_0")],
        [InlineKeyboardButton(text="⏱ Рапид (10+0)", callback_data="invite_time_rapid_10_0")],
        [InlineKeyboardButton(text="⏱ Рапид (15+10)", callback_data="invite_time_rapid_15_10")],
        [InlineKeyboardButton(text="🧐 Классика (30+0)", callback_data="invite_time_classical_30_0")],
        [InlineKeyboardButton(text="❌ Отмена", callback_data="cmd_start")]
    ])

    await m.answer(
        "🕒 <b>Выберите контроль времени для игры с другом</b>\n\n"
        "После этого вы выберете ставку и получите ссылку-приглашение.",
        reply_markup=kb
    )

@router.message(Command("invite"))
async def cmd_invite(m: types.Message):
    """Команда /invite - Создать игру для друга"""
    user = m.from_user
    if not user:
        await m.answer("Не удалось получить информацию о вас.")
        return

    user_id_str = str(user.id)
    await ensure_user(user_id_str, user.full_name)

    # Проверка на бан
    # ✅ ИСПРАВЛЕНИЕ: Нормализуем tg_id для SQL
    user_tg_id = normalize_tg_id(user_id_str)

    conn = await db_connect()
    user_data = None
    try:
        user_data = await conn.fetchrow("SELECT is_banned, temp_banned_until FROM users WHERE tg_id = $1", user_tg_id)
    except Exception as e:
        print(f"[TG] Ошибка /invite guard: {e}")
    finally:
        await db_release(conn)

    if user_data:
        if user_data['is_banned'] == 1:
            await m.answer("🚫 Доступ к играм заблокирован **навсегда**.")
            return
        if user_data['temp_banned_until']:
            ban_time = user_data['temp_banned_until']
            if ban_time and datetime.datetime.now(ban_time.tzinfo) < ban_time:
                remaining = ban_time - datetime.datetime.now(ban_time.tzinfo)
                await m.answer(f"🚫 Доступ к играм временно заблокирован.\nОсталось: {str(remaining).split('.')[0]}")
                return

    # Показываем выбор контроля времени
    kb_buttons = [
        [InlineKeyboardButton(text="⚡️ Блиц (3+0)", callback_data="invite_time_blitz_3_0")],
        [InlineKeyboardButton(text="⚡️ Блиц (5+0)", callback_data="invite_time_blitz_5_0")],
        [InlineKeyboardButton(text="⏱ Рапид (10+0)", callback_data="invite_time_rapid_10_0")],
        [InlineKeyboardButton(text="⏱ Рапид (15+10)", callback_data="invite_time_rapid_15_10")],
        [InlineKeyboardButton(text="🧐 Классика (30+0)", callback_data="invite_time_classical_30_0")],
        [InlineKeyboardButton(text="❌ Отмена", callback_data="cmd_start")]
    ]

    kb = InlineKeyboardMarkup(inline_keyboard=kb_buttons)

    await m.answer(
        "🕒 <b>Выберите контроль времени</b>\n\n"
        "После этого вы сможете выбрать ставку.",
        reply_markup=kb
    )

@router.callback_query(F.data == "cmd_rating")
async def cb_cmd_rating(c: types.CallbackQuery):
    await c.answer()
    await cmd_rating(c.message)

@router.callback_query(F.data == "cmd_top")
async def cb_cmd_top(c: types.CallbackQuery):
    await c.answer()
    await cmd_top(c.message)

@router.callback_query(F.data == "cmd_support")
async def cb_cmd_support(c: types.CallbackQuery, state: FSMContext):
    await c.answer()
    await cmd_support_start(c.message, state)

@router.callback_query(F.data == "cmd_community")
async def cb_cmd_community(c: types.CallbackQuery):
    await c.answer()
    await cmd_community(c.message)

@router.callback_query(F.data == "cmd_tos")
async def cb_cmd_tos(c: types.CallbackQuery):
    await c.answer()
    await cmd_tos(c.message)

@router.callback_query(F.data == "cmd_bot")
async def cb_cmd_bot(c: types.CallbackQuery):
    await c.answer()
    await cmd_bot(c.message)

@router.callback_query(F.data == "cmd_wallet")
async def cb_cmd_wallet(c: types.CallbackQuery):
    await c.answer()
    await cmd_wallet(c.message)

# --- Обработчики кнопок админ-панели ---
@router.callback_query(F.data == "admin_setrating")
async def cb_admin_setrating(c: types.CallbackQuery, state: FSMContext):
    await c.answer()
    if not _is_admin(c.from_user.id):
        await c.message.answer("❌ У вас нет доступа к этой функции")
        return
    await c.message.answer("👑 Введите TG ID игрока, которому меняем рейтинг:")
    await state.set_state(FSMStates.waiting_for_setrating_id)

@router.callback_query(F.data == "admin_check_player")
async def cb_admin_check_player(c: types.CallbackQuery, state: FSMContext):
    await c.answer()
    if not _is_admin(c.from_user.id):
        await c.message.answer("❌ У вас нет доступа к этой функции")
        return
    await c.message.answer("🕵️‍♂️ Введите TG ID игрока для проверки:")
    await state.set_state(FSMStates.waiting_for_check_player_id)

@router.callback_query(F.data == "admin_ban")
async def cb_admin_ban(c: types.CallbackQuery, state: FSMContext):
    await c.answer()
    if not _is_admin(c.from_user.id):
        await c.message.answer("❌ У вас нет доступа к этой функции")
        return
    await c.message.answer("🚫 Введите TG ID игрока для **перманентного** бана:")
    await state.set_state(FSMStates.waiting_for_ban_id)

@router.callback_query(F.data == "admin_unban")
async def cb_admin_unban(c: types.CallbackQuery, state: FSMContext):
    await c.answer()
    if not _is_admin(c.from_user.id):
        await c.message.answer("❌ У вас нет доступа к этой функции")
        return
    await c.message.answer("✅ Введите TG ID игрока для **полной разблокировки** (сбросит все счетчики):")
    await state.set_state(FSMStates.waiting_for_unban_id)

@router.callback_query(F.data == "admin_re_analyze")
async def cb_admin_re_analyze(c: types.CallbackQuery, state: FSMContext):
    await c.answer()
    if not _is_admin(c.from_user.id):
        await c.message.answer("❌ У вас нет доступа к этой функции")
        return
    await c.message.answer("🔄 Введите ID **матча** для повторного анализа:")
    await state.set_state(FSMStates.waiting_for_re_analyze_id)

@router.callback_query(F.data == "admin_banned_list")
async def cb_admin_banned_list(c: types.CallbackQuery):
    await c.answer()
    if not _is_admin(c.from_user.id):
        await c.message.answer("❌ У вас нет доступа к этой функции")
        return
    conn = await db_connect()
    try:
        rows = await conn.fetch("SELECT tg_id, name FROM users WHERE is_banned=TRUE ORDER BY tg_id")
        if not rows:
            await c.message.answer("📜 Список банов пуст.")
        else:
            lines = ["<b>📜 Список забаненных игроков:</b>\n"]
            for r in rows:
                lines.append(f"• ID <code>{r['tg_id']}</code> ({r['name']})")
            await c.message.answer("\n".join(lines))
    finally:
        await db_release(conn)

@router.callback_query(F.data == "admin_search_banned")
async def cb_admin_search_banned(c: types.CallbackQuery, state: FSMContext):
    await c.answer()
    if not _is_admin(c.from_user.id):
        await c.message.answer("❌ У вас нет доступа к этой функции")
        return
    await c.message.answer("🔍 Введите ID или часть Ника для поиска по **забаненным** игрокам:")
    await state.set_state(FSMStates.waiting_for_search_banned_query)

@router.callback_query(F.data == "admin_audit_cpl")
async def cb_admin_audit_cpl(c: types.CallbackQuery):
    await c.answer()
    if not _is_admin(c.from_user.id):
        await c.message.answer("❌ У вас нет доступа к этой функции")
        return
    conn = await db_connect()
    try:
        rows = await conn.fetch("SELECT tg_id, name, rating, suspicion_score FROM users WHERE is_banned=FALSE AND suspicion_score > 0 ORDER BY suspicion_score DESC LIMIT 10")
        if not rows:
            await c.message.answer("🏆 Топ читеров пуст (нет подозрительных).")
        else:
            lines = ["<b>🏆 Топ-10 подозрительных игроков (не забаненных):</b>\n"]
            for idx, r in enumerate(rows, 1):
                lines.append(f"{idx}. <code>{r['tg_id']}</code> {r['name']} — ELO={r['rating']} — Suspicion={r['suspicion_score']}")
            await c.message.answer("\n".join(lines))
    finally:
        await db_release(conn)

@router.callback_query(F.data == "admin_pending")
async def cb_admin_pending(c: types.CallbackQuery):
    await c.answer()
    if not _is_admin(c.from_user.id):
        await c.message.answer("❌ У вас нет доступа к этой функции")
        return
    conn = await db_connect()
    try:
        deps = await conn.fetch("SELECT * FROM wallet_tx WHERE kind='pending_deposit' AND status='pending' ORDER BY created_at DESC LIMIT 10")
        wds = await conn.fetch("SELECT * FROM wallet_tx WHERE kind='pending_withdraw' AND status='pending' ORDER BY created_at DESC LIMIT 10")
        if not deps and not wds:
            await c.message.answer("⏳ Нет ожидающих заявок.")
        else:
            lines = []
            if deps:
                lines.append("<b>💰 Депозиты (ожидают):</b>")
                for d in deps:
                    lines.append(f"  ID tx={d['id']} user={d['tg_id']} сумма={_to_usd(d['amount_cents'])}")
            if wds:
                lines.append("\n<b>💸 Выводы (ожидают):</b>")
                for w in wds:
                    lines.append(f"  ID tx={w['id']} user={w['tg_id']} сумма={_to_usd(w['amount_cents'])}")
            await c.message.answer("\n".join(lines))
    finally:
        await db_release(conn)

@router.callback_query(F.data == "admin_credit")
async def cb_admin_credit(c: types.CallbackQuery):
    await c.answer()
    if not _is_admin(c.from_user.id):
        await c.message.answer("❌ У вас нет доступа к этой функции")
        return
    await c.message.answer("💳 Используйте команду:\n<code>/credit USER_ID СУММА_USD</code>\nНапример: /credit 123456 10.00")

@router.callback_query(F.data == "admin_setstake")
async def cb_admin_setstake(c: types.CallbackQuery):
    await c.answer()
    if not _is_admin(c.from_user.id):
        await c.message.answer("❌ У вас нет доступа к этой функции")
        return
    await c.message.answer("🎯 Используйте команду:\n<code>/setstake MATCH_ID СУММА_USD</code>\nНапример: /setstake abc123 5.00")

# --- Хэндлеры Кошелька (Wallet) ---

@router.message(Command("wallet"))
async def cmd_wallet(m: types.Message):
    await ensure_user(str(m.from_user.id), m.from_user.full_name) # ❗️ await (OK)
    bal, locked = await get_balance(str(m.from_user.id)) # ❗️ await (OK)
    text = (f"💼 <b>Кошелек</b>\n"
            f"• Баланс: <b>{_to_usd(bal)}</b>\n"
            f"• Заморожено: <b>{_to_usd(locked)}</b>\n\n"
            f"➕ /deposit — пополнить (минимум {_to_usd(MIN_DEPOSIT_CENTS)})\n"
            f"➖ /withdraw — вывести (минимум {_to_usd(MIN_WITHDRAW_CENTS)})\n"
            f"🧾 /tx — последние операции\n\n"
            f"💡 Пополнение и вывод обрабатываются через платёжный сервис.\n"
            f"Создайте заявку, и вам будет предоставлена ссылка для оплаты.")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Пополнить", callback_data="wallet_deposit")],
        [InlineKeyboardButton(text="➖ Вывести", callback_data="wallet_withdraw")],
        [InlineKeyboardButton(text="🧾 Операции", callback_data="wallet_tx")]
    ])
    await m.answer(text, reply_markup=kb)

@router.callback_query(F.data == "wallet_deposit")
async def cb_wallet_deposit(c: types.CallbackQuery, state: FSMContext):
    await cb_wallet_start_deposit(c.message, state)
    await c.answer()

@router.callback_query(F.data == "wallet_withdraw")
async def cb_wallet_withdraw(c: types.CallbackQuery, state: FSMContext):
    await cb_wallet_start_withdraw(c.message, state)
    await c.answer()

@router.callback_query(F.data == "wallet_tx")
async def cb_wallet_tx(c: types.CallbackQuery):
    await cmd_tx(c.message)
    await c.answer()

@router.message(Command("deposit"))
async def cb_wallet_start_deposit(m: types.Message, state: FSMContext):
    await m.answer(f"➕ Введите сумму пополнения в долларах (минимум {_to_usd(MIN_DEPOSIT_CENTS)}). Пример: <code>15</code>")
    await state.set_state(FSMStates.waiting_for_deposit_amount)

@router.message(FSMStates.waiting_for_deposit_amount)
async def on_deposit_amount(m: types.Message, state: FSMContext):
    txt = m.text.strip().replace(",", ".")
    try:
        usd = float(txt)
        cents = int(round(usd * 100))
    except:
        await m.answer("Введите число, например: <code>10</code>")
        return
    if cents < MIN_DEPOSIT_CENTS:
        await m.answer(f"Минимум для пополнения: {_to_usd(MIN_DEPOSIT_CENTS)}")
        return

    user_id = str(m.from_user.id)
    txid = await create_tx(user_id, "deposit", cents, status="pending", comment="payment_pending")
    await state.clear()

    await m.answer(
        f"✅ Заявка на пополнение создана.\n"
        f"ID: <code>{txid}</code>\n"
        f"Сумма: <b>{_to_usd(cents)}</b>\n\n"
        f"🔗 Платёжная ссылка будет отправлена администратором.\n"
        f"После оплаты средства автоматически зачислятся на ваш баланс."
    )

    if ADMIN_TG_ID:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ Зачислить", callback_data=f"adm_dep_ok_{txid}"),
            InlineKeyboardButton(text="❌ Отклонить", callback_data=f"adm_dep_no_{txid}")
        ]])
        await bot.send_message(
            int(ADMIN_TG_ID),
            f"💳 <b>Новая заявка на пополнение</b>\n"
            f"User: <code>{user_id}</code>\n"
            f"Сумма: {_to_usd(cents)}\n"
            f"ID: <code>{txid}</code>\n\n"
            f"👉 Отправьте игроку ссылку на оплату через платёжный сервис",
            reply_markup=kb
        )


@router.message(Command("withdraw"))
async def cb_wallet_start_withdraw(m: types.Message, state: FSMContext):
    bal, locked = await get_balance(str(m.from_user.id)) # ❗️ await (OK)
    await m.answer(f"➖ Введите сумму вывода в долларах (минимум {_to_usd(MIN_WITHDRAW_CENTS)}). Доступно: {_to_usd(bal)}")
    await state.set_state(FSMStates.waiting_for_withdraw_amount)

@router.message(FSMStates.waiting_for_withdraw_amount)
async def on_withdraw_amount(m: types.Message, state: FSMContext):
    user_id = str(m.from_user.id)
    bal, _ = await get_balance(user_id)
    txt = m.text.strip().replace(",", ".")
    try:
        usd = float(txt)
        cents = int(round(usd * 100))
    except:
        await m.answer("Введите число, например: <code>25</code>")
        return
    if cents < MIN_WITHDRAW_CENTS:
        await m.answer(f"Минимум для вывода: {_to_usd(MIN_WITHDRAW_CENTS)}")
        return
    if bal < cents:
        await m.answer("Недостаточно средств на балансе.")
        return

    await state.clear()

    try:
        await wallet_lock(user_id, cents, match_id=None, comment="withdraw_lock")
    except Exception as e:
        await m.answer(f"Ошибка: {e}")
        return

    txid = await create_tx(user_id, "withdraw", cents, status="pending", comment="payout_pending")

    await m.answer(
        f"✅ Заявка на вывод создана.\n"
        f"ID: <code>{txid}</code>\n"
        f"Сумма: <b>{_to_usd(cents)}</b>\n\n"
        f"💰 Средства заморожены на вашем балансе.\n"
        f"Администратор свяжется с вами для уточнения платёжных данных и выполнит вывод."
    )

    if ADMIN_TG_ID:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ Выплачено", callback_data=f"adm_wd_ok_{txid}"),
            InlineKeyboardButton(text="❌ Отклонить", callback_data=f"adm_wd_no_{txid}")
        ]])
        await bot.send_message(
            int(ADMIN_TG_ID),
            f"🏧 <b>Заявка на вывод</b>\n"
            f"User: <code>{user_id}</code>\n"
            f"Сумма: {_to_usd(cents)}\n"
            f"ID: <code>{txid}</code>\n\n"
            f"👉 Свяжитесь с игроком для уточнения платёжных данных и выполните вывод через платёжный сервис",
            reply_markup=kb
        )

@router.message(Command("tx"))
async def cmd_tx(m: types.Message):
    user_id = str(m.from_user.id)
    conn = await db_connect()
    rows = []
    try:
        # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1', .fetchall() -> .fetch()
        rows = await conn.fetch(
            """SELECT id, kind, amount_cents, status, created_at FROM wallet_tx
               WHERE tg_id=$1 ORDER BY created_at DESC LIMIT 10""",
            user_id
        )
    except Exception as e:
        print(f"[TG] Ошибка cmd_tx: {e}")
    finally:
        await db_release(conn)

    if not rows:
        await m.answer("🧾 У вас пока нет операций.")
        return
    lines=["🧾 <b>Последние операции</b>"]
    for r in rows:
        # ❗️ ИЗМЕНЕНИЕ: Форматируем TIMESTAMPTZ
        ts_str = r['created_at'].strftime("%Y-%m-%d %H:%M")
        lines.append(f"• {ts_str} — {r['kind']} — {_to_usd(int(r['amount_cents']))} — <b>{r['status']}</b> (ID: <code>{r['id']}</code>)")
    await m.answer("\n".join(lines))

# --- Хэндлеры Админки Кошелька ---

@router.message(Command("pending"))
async def cmd_pending(m: types.Message):
    if not _is_admin(m.from_user.id): return
    conn = await db_connect()
    rows = []
    try:
        # ❗️ SQL ИЗМЕНЕНИЕ: Убраны from_address и to_address
        rows = await conn.fetch(
            """SELECT id, tg_id, kind, amount_cents, created_at
               FROM wallet_tx WHERE status='pending' ORDER BY created_at ASC LIMIT 20"""
        )
    except Exception as e:
        print(f"[TG] Ошибка cmd_pending: {e}")
    finally:
        await db_release(conn)

    if not rows:
        await m.answer("⏳ В очереди нет заявок.")
        return
    for r in rows:
        txid=r['id']; uid=r['tg_id']; kind=r['kind']; amt=_to_usd(int(r['amount_cents']))
        ts_str = r['created_at'].strftime("%Y-%m-%d %H:%M")
        kb = None
        if kind=="deposit":
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="✅ Зачислить", callback_data=f"adm_dep_ok_{txid}"),
                InlineKeyboardButton(text="❌ Отклонить", callback_data=f"adm_dep_no_{txid}")
            ]])
        elif kind=="withdraw":
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="✅ Выплачено", callback_data=f"adm_wd_ok_{txid}"),
                InlineKeyboardButton(text="❌ Отклонить", callback_data=f"adm_wd_no_{txid}")
            ]])
        await m.answer(f"ID: <code>{txid}</code>\nДата: {ts_str}\nUser: <code>{uid}</code>\nТип: <b>{kind}</b>\nСумма: {amt}", reply_markup=kb)

@router.callback_query(F.data.startswith("adm_dep_ok_"))
async def cb_adm_dep_ok(c: types.CallbackQuery):
    if not _is_admin(c.from_user.id):
        await c.answer("Только для админа", show_alert=True); return
    txid = c.data.split("adm_dep_ok_")[1]

    conn = await db_connect()
    try:
        # ❗️ ИЗМЕНЕНИЕ: Оборачиваем в транзакцию
        async with conn.transaction():
            # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1'
            row = await conn.fetchrow("SELECT tg_id, amount_cents, status FROM wallet_tx WHERE id=$1 FOR UPDATE", txid)
            if not row:
                await c.answer("Не найдено"); return
            if row['status']!="pending":
                await c.answer("Статус не pending"); return

            uid=row['tg_id']; cents=int(row['amount_cents'])
            # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1, $2'
            await conn.execute("UPDATE users SET balance_cents = balance_cents + $1 WHERE tg_id=$2", cents, uid)
            # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1'
            await conn.execute("UPDATE wallet_tx SET status='approved' WHERE id=$1", txid)

        # Если транзакция успешна:
        await c.message.edit_text(c.message.text + "\n\n✅ Одобрено и зачислено")
        try: await bot.send_message(int(uid), f"💳 Пополнение {_to_usd(cents)} одобрено и зачислено.")
        except: pass
        await c.answer("OK")

    except Exception as e:
        print(f"[TG] Ошибка cb_adm_dep_ok: {e}")
        await c.answer(f"Ошибка: {e}", show_alert=True)
    finally:
        await db_release(conn)

@router.callback_query(F.data.startswith("adm_dep_no_"))
async def cb_adm_dep_no(c: types.CallbackQuery):
    if not _is_admin(c.from_user.id):
        await c.answer("Только для админа", show_alert=True); return
    txid = c.data.split("adm_dep_no_")[1]

    conn = await db_connect()
    try:
        # Получаем информацию о транзакции для уведомления пользователя
        row = await conn.fetchrow("SELECT tg_id, amount_cents FROM wallet_tx WHERE id=$1", txid)
        if not row:
            await c.answer("Транзакция не найдена", show_alert=True)
            return

        uid = row['tg_id']
        cents = int(row['amount_cents'])

        # Обновляем статус транзакции
        await conn.execute("UPDATE wallet_tx SET status='rejected' WHERE id=$1 AND status='pending'", txid)
        await c.message.edit_text(c.message.text + "\n\n❌ Отклонено")

        # Отправляем уведомление игроку
        try:
            await bot.send_message(
                int(uid),
                f"⛔️ Запрос на пополнение {_to_usd(cents)} отклонен.\n\n"
                f"Обратитесь к администратору для уточнения."
            )
        except Exception as e:
            print(f"[TG] Не удалось отправить уведомление пользователю {uid}: {e}")

        await c.answer("Отклонено")
    except Exception as e:
        print(f"[TG] Ошибка cb_adm_dep_no: {e}")
        await c.answer(f"Ошибка: {e}", show_alert=True)
    finally:
        await db_release(conn)

# ✅ НОВЫЙ ОБРАБОТЧИК (для кнопок времени /invite)
@router.callback_query(F.data.startswith("invite_time_"))
async def cb_invite_time(c: types.CallbackQuery):
    """
    Ловит выбор времени для /invite и показывает выбор ставки.
    """
    await c.answer()
    time_code = c.data.replace("invite_time_", "")
    user_id = str(c.from_user.id)

    # Показываем выбор ставки (5 фиксированных вариантов + своя ставка)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🆓 Бесплатно", callback_data=f"invite_stake_{time_code}_0")],
        [InlineKeyboardButton(text="💵 $1", callback_data=f"invite_stake_{time_code}_100")],
        [InlineKeyboardButton(text="💰 $5", callback_data=f"invite_stake_{time_code}_500")],
        [InlineKeyboardButton(text="💎 $10", callback_data=f"invite_stake_{time_code}_1000")],
        [InlineKeyboardButton(text="✏️ Своя ставка", callback_data=f"invite_custom_stake_{time_code}")],
        [InlineKeyboardButton(text="🔙 Назад", callback_data="cmd_invite")]
    ])
    await c.message.edit_text("💰 Выберите ставку для игры:", reply_markup=kb)

# ✅ НОВЫЙ ОБРАБОТЧИК: Своя ставка для приглашения
@router.callback_query(F.data.startswith("invite_custom_stake_"))
async def cb_invite_custom_stake(c: types.CallbackQuery, state: FSMContext):
    """Запрашивает ввод пользовательской ставки для приглашения"""
    await c.answer()
    time_code = c.data.replace("invite_custom_stake_", "")

    user_id_str = str(c.from_user.id)
    balance, _ = await get_balance(user_id_str)

    await state.update_data(invite_time_code=time_code)
    await state.set_state(FSMStates.waiting_for_invite_custom_stake)

    await c.message.edit_text(
        f"✏️ <b>Введите свою ставку</b>\n\n"
        f"💼 Ваш баланс: <b>${balance/100:.2f}</b>\n\n"
        f"Введите сумму в долларах (например: 2.50 или 15)\n"
        f"Минимум: $0.50\n"
        f"Максимум: ${balance/100:.2f}\n\n"
        f"Отправьте /cancel для отмены"
    )

@router.message(FSMStates.waiting_for_invite_custom_stake)
async def process_invite_custom_stake(m: types.Message, state: FSMContext):
    """Обрабатывает введенную пользовательскую ставку для приглашения"""
    fsm_data = await state.get_data()
    time_code = fsm_data.get("invite_time_code")

    if not time_code:
        await m.answer("Ошибка: данные приглашения не найдены. Начните заново /invite")
        await state.clear()
        return

    user = m.from_user
    if not user:
        await m.answer("Ошибка идентификации")
        await state.clear()
        return

    user_id_str = str(user.id)
    balance, _ = await get_balance(user_id_str)

    # Парсим ввод пользователя
    try:
        stake_input = m.text.strip().replace('$', '').replace(',', '.')
        stake_usd = float(stake_input)
        stake_cents = int(stake_usd * 100)
    except:
        await m.answer(
            "❌ Неверный формат суммы.\n\n"
            "Пожалуйста, введите число (например: 2.50 или 15)\n"
            "Попробуйте снова через /invite"
        )
        await state.clear()
        return

    # Валидация
    if stake_cents < 50:  # Минимум $0.50
        await m.answer(
            "❌ Минимальная ставка: $0.50\n\n"
            "Попробуйте снова через /invite"
        )
        await state.clear()
        return

    if stake_cents > balance:
        await m.answer(
            f"❌ Недостаточно средств\n\n"
            f"Ставка: ${stake_cents/100:.2f}\n"
            f"Ваш баланс: ${balance/100:.2f}\n\n"
            f"Используйте /deposit для пополнения."
        )
        await state.clear()
        return

    await state.clear()

    # Вызываем основной обработчик создания приглашения
    await m.answer(f"✅ Ставка установлена: ${stake_cents/100:.2f}")

    # Создаем CallbackQuery-подобный объект для повторного использования логики
    class FakeCallbackQuery:
        def __init__(self, message, from_user, data):
            self.message = message
            self.from_user = from_user
            self.data = data
        async def answer(self): pass

    fake_callback = FakeCallbackQuery(m, user, f"invite_stake_{time_code}_{stake_cents}")
    await cb_invite_stake(fake_callback)

@router.callback_query(F.data.startswith("invite_stake_"))
async def cb_invite_stake(c: types.CallbackQuery):
    """Обработчик выбора ставки для приглашения"""
    await c.answer()
    parts = c.data.replace("invite_stake_", "").split("_")
    time_code = "_".join(parts[:-1])
    stake_cents = int(parts[-1])
    user_id = str(c.from_user.id)

    # --- Обновить создание игры с учетом ставки ---
    time_data = {
        "bullet_1_0": (180, 0, "Блиц (3+0)"), # Изменено с "Пуля (1+0)" на "Блиц (3+0)" для соответствия
        "blitz_3_0": (180, 0, "Блиц (3+0)"), # Добавлено для полноты
        "blitz_5_0": (300, 0, "Блиц (5+0)"),
        "rapid_10_0": (600, 0, "Рапид (10+0)"),
        "rapid_15_10": (900, 10, "Рапид (15+10)"),
        "classical_30_0": (1800, 0, "Классика (30+0)")
    }

    if time_code not in time_data:
        await c.message.edit_text("❌ Неверный выбор времени. Попробуйте /invite снова.")
        return

    base_sec, inc_sec, time_name = time_data[time_code]

    # Проверяем баланс если есть ставка
    if stake_cents > 0:
        conn_balance = await db_connect()
        try:
            row = await conn_balance.fetchrow("SELECT balance_cents FROM users WHERE tg_id=$1", user_id)
            balance = int(row['balance_cents']) if row else 0
            if balance < stake_cents:
                await c.message.edit_text(
                    f"❌ Недостаточно средств для ставки ${stake_cents/100:.2f}\n"
                    f"Ваш баланс: ${balance/100:.2f}\n\n"
                    "Пополните кошелек командой /wallet",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text="💰 Кошелек", callback_data="cmd_wallet"),
                         InlineKeyboardButton(text="🔙 Назад", callback_data="cmd_invite")]
                    ])
                )
                return
        finally:
            await db_release(conn_balance)

    # Создаём игру в БД
    match_id = uuid.uuid4().hex[:8]
    black_token = uuid.uuid4().hex
    white_token = uuid.uuid4().hex

    try:
        # Проверяем, нет ли уже активного приглашения от этого игрока
        conn_check = await db_connect()
        try:
            existing = await conn_check.fetchrow(
                "SELECT match_id FROM games WHERE black_tg_id = $1 AND result IS NULL AND white_tg_id IS NULL", # ✅ ИСПРАВЛЕНИЕ: Добавлено white_tg_id IS NULL
                user_id
            )
            if existing:
                await c.message.edit_text(
                    f"⚠️ У вас уже есть активное приглашение (игра {existing['match_id']}).\n"
                    "Дождитесь, пока соперник присоединится, или отмените его командой /cancel.",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text="🔙 Назад", callback_data="cmd_invite")] # Было cmd_start
                    ])
                )
                return
        except Exception as e:
            print(f"[TG] Ошибка /invite check existing: {e}")
        finally:
            await db_release(conn_check)

        conn = await db_connect()
        try:
            await conn.execute(
                """INSERT INTO games
                   (match_id, white_tg_id, black_tg_id, base_sec, inc_sec, fen, stake_cents, white_token, black_token, ts_start)
                   VALUES ($1, NULL, $2, $3, $4, 'startpos', $5, $6, $7, NOW())""",
                match_id, user_id, base_sec, inc_sec, stake_cents, white_token, black_token
            )
        except Exception as e:
             print(f"[TG] Ошибка /invite create game: {e}")
             await c.message.edit_text(f"Ошибка создания игры: {e}")
             return
        finally:
            await db_release(conn)

        # --- Обновить сообщение с информацией о ставке ---
        stake_text = f"💰 Ставка: ${stake_cents/100:.2f}" if stake_cents > 0 else "🎯 Без ставки"
        print(f"[Invite] Игрок {user_id} создал игру {match_id} (играет Черными, время {time_name}, ставка ${stake_cents/100:.2f})")

        invite_link = f"https://t.me/{BOT_USERNAME}?start=join_{white_token}"
        msg = (
            f"✅ Игра создана!\n\n"
            f"🎯 Время: {time_name}\n"
            f"{stake_text}\n"
            f"🎨 Вы играете: Чёрными\n\n"
            f"Отправьте эту ссылку другу:\n{invite_link}\n\n"
            f"Или используйте кнопку ниже:"
        )

        kb_invite = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⚔️ Принять вызов", url=invite_link)]
        ])
        await c.message.edit_text(
            msg,
            reply_markup=kb_invite
        )

        # Отправляем кнопку для создателя игры
        my_color_text = "Черными" # Создатель всегда играет Черными в этом сценарии
        kb_creator_play = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"♟ Играть {my_color_text} (когда друг примет)", url=game_link(match_id, token=white_token))]
        ])
        await c.message.answer("Это ваша кнопка для входа в игру:", reply_markup=kb_creator_play)
    except Exception as e:
        print(f"[TG] Ошибка /invite create: {e}")
        await c.message.edit_text(f"❌ Ошибка создания игры: {e}")

@router.message(Command("new"))
async def cmd_new(m: types.Message, state: FSMContext):
    # --- ❗️ НОВОЕ: ЗАПРОС ВРЕМЕНИ ПЕРЕД СТАВКОЙ ❗️ ---
    user = m.from_user
    if not user:
        await m.answer("Не удалось получить информацию о вас.")
        return

    user_id_str = str(user.id)
    await ensure_user(user_id_str, user.full_name)

    # ✅ ИСПРАВЛЕНИЕ: Нормализуем tg_id для SQL
    user_tg_id = normalize_tg_id(user_id_str)

    # --- (Начало) Блок проверки банов ---
    conn = await db_connect()
    user_data = None
    try:
        # ❗️ ИЗМЕНЕНО: Заодно получаем баланс
        user_data = await conn.fetchrow("SELECT is_banned, temp_banned_until, balance_cents FROM users WHERE tg_id = $1", user_tg_id)
    except Exception as e:
         print(f"[TG] Ошибка /new guard: {e}")
    finally:
        await db_release(conn)

    if user_data:
        if user_data['is_banned'] == 1:
            await m.answer("🚫 Доступ к играм заблокирован **навсегда**.")
            return
        if user_data['temp_banned_until']:
            ban_time = user_data['temp_banned_until']
            if ban_time and datetime.datetime.now(ban_time.tzinfo) < ban_time:
                remaining = ban_time - datetime.datetime.now(ban_time.tzinfo)
                await m.answer(f"🚫 Доступ к играм временно заблокирован.\nОсталось: {str(remaining).split('.')[0]}")
                return
    # --- (Конец) Блок проверки банов ---

    # --- (Начало) Блок очистки старых приглашений/очередей ---
    existing_invite_mid = None
    conn = await db_connect()
    try:
        row = await conn.fetchrow(
            "SELECT match_id FROM games WHERE ((white_tg_id = $1 AND black_tg_id IS NULL) OR (black_tg_id = $2 AND white_tg_id IS NULL)) AND result IS NULL",
            user_tg_id, user_tg_id
        )
        if row:
            existing_invite_mid = row[0]
            await conn.execute("DELETE FROM games WHERE match_id = $1", existing_invite_mid)
            print(f"[New] Автоматически отменено старое приглашение {existing_invite_mid} для {user_id_str}")
    except Exception as e:
         print(f"[TG] Ошибка /new check existing: {e}")
    finally:
        await db_release(conn)

    waiting_pools = await load_waiting_pool()
    for pool, player_data in waiting_pools.items():
        if player_data and player_data.get("user_id") == user.id:
            await m.answer(
                f"⏳ <b>Вы уже в очереди поиска</b>\n\n"
                f"📊 Пул: <code>{pool}</code>\n\n"
                f"Нажмите /cancel для отмены поиска."
            )
            return
    # --- (Конец) Блок очистки ---

    # ✅ НОВОЕ: Показываем выбор КОНТРОЛЯ ВРЕМЕНИ
    kb_buttons = [
        [InlineKeyboardButton(text="🔫 Пуля (1+0)", callback_data="time_bullet_1_0")],
        [InlineKeyboardButton(text="⚡️ Блиц (5+0)", callback_data="time_blitz_5_0")],
        [InlineKeyboardButton(text="⏱ Рапид (10+0)", callback_data="time_rapid_10_0")], # <--- ✅ ИСПРАВЛЕНО ЗДЕСЬ
        [InlineKeyboardButton(text="🧐 Классика (30+0)", callback_data="time_classical_30_0")],
        [InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_matchmaking")]
    ]

    kb = InlineKeyboardMarkup(inline_keyboard=kb_buttons)

    await m.answer(
        "🕒 <b>Выберите контроль времени</b>\n\n"
        "Вы будете подобраны с игроком из той же категории.",
        reply_markup=kb
    )

    # Устанавливаем новый стейт
    await state.set_state(FSMStates.waiting_for_time_control)

# ✅ НОВЫЙ ОБРАБОТЧИК (для кнопок времени)
@router.callback_query(F.data.startswith("time_"), FSMStates.waiting_for_time_control)
async def cb_time_selected(c: types.CallbackQuery, state: FSMContext):
    """Ловит выбор времени и показывает выбор ставки"""
    await c.answer()
    time_control_key = c.data.split("time_")[1]

    # Сохраняем выбор времени в FSM
    await state.update_data(time_control=time_control_key)

    user_id_str = str(c.from_user.id)
    balance, _ = await get_balance(user_id_str)

    # --- Теперь показываем ВЫБОР СТАВКИ (код из старой cmd_new) ---
    stake_options = [
        ("Бесплатно (0)", 0),
        ("$1 ставка", 100),
        ("$5 ставка", 500),
        ("$10 ставка", 1000),
    ]

    kb_buttons = []
    for label, stake_cents in stake_options:
        if stake_cents == 0:
            kb_buttons.append([InlineKeyboardButton(
                text=f"🆓 {label}",
                callback_data=f"stake_{stake_cents}"
            )])
        elif balance >= stake_cents:
            kb_buttons.append([InlineKeyboardButton(
                text=f"💰 {label}",
                callback_data=f"stake_{stake_cents}"
            )])
        else:
            kb_buttons.append([InlineKeyboardButton(
                text=f"🔒 {label} (недостаточно средств)",
                callback_data="insufficient_balance"
            )])

    kb_buttons.append([InlineKeyboardButton(
        text="✏️ Своя ставка",
        callback_data="custom_stake"
    )])

    kb = InlineKeyboardMarkup(inline_keyboard=kb_buttons)

    await c.message.edit_text(
        f"🎯 <b>Выберите ставку для игры</b>\n\n"
        f"💼 Ваш баланс: <b>{_to_usd(balance)}</b>\n\n"
        f"ℹ️ Вы будете подобраны с игроком той же ставки.",
        reply_markup=kb
    )

    # Переводим на следующий стейт
    await state.set_state(FSMStates.waiting_for_stake_selection)

# ✅ НОВЫЙ ОБРАБОТЧИК (для кнопки Отмена)
@router.callback_query(F.data == "cancel_matchmaking", FSMStates.waiting_for_time_control)
async def cb_cancel_matchmaking(c: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await c.message.edit_text("❌ Поиск отменен.")
    await c.answer()

@router.callback_query(F.data.startswith("stake_"), FSMStates.waiting_for_stake_selection)
async def cb_stake_selected(c: types.CallbackQuery, state: FSMContext):
    """Обработка выбора ставки и запуск matchmaking"""

    # ✅ ИЗМЕНЕНО: Получаем time_control из FSM
    fsm_data = await state.get_data()
    time_control_key = fsm_data.get("time_control")

    if not time_control_key:
        await c.answer("Ошибка: контроль времени не найден. Начните заново /new", show_alert=True)
        await state.clear()
        return

    # Извлекаем ставку из callback data
    stake_cents_str = c.data.split("stake_")[1]
    try:
        stake_cents = int(stake_cents_str)
    except:
        await c.answer("Ошибка выбора ставки", show_alert=True)
        return

    user = c.from_user
    if not user:
        await c.answer("Ошибка идентификации", show_alert=True)
        return

    user_id_str = str(user.id)

    # Проверяем баланс для платных игр
    if stake_cents > 0:
        balance, _ = await get_balance(user_id_str)
        if balance < stake_cents:
            await c.answer("❌ Недостаточно средств для этой ставки", show_alert=True)
            await c.message.edit_text(
                f"💼 Недостаточно средств!\n\n"
                f"Необходимо: ${stake_cents/100:.2f}\n"
                f"Ваш баланс: ${balance/100:.2f}\n\n"
                f"Используйте /deposit для пополнения."
            )
            await state.clear() # Очищаем стейт, так как FSM завершен
            return

    await state.clear() # Очищаем FSM

    # ✅ ИЗМЕНЕНО: Передаем time_control_key в функцию
    await c.answer(f"✅ Ставка: ${stake_cents/100:.2f}")
    # Убираем старое сообщение с кнопками
    await c.message.delete()
    await start_matchmaking_with_stake(c.message, user, user_id_str, stake_cents, time_control_key)

@router.callback_query(F.data == "insufficient_balance")
async def cb_insufficient_balance(c: types.CallbackQuery):
    """Уведомление о недостатке средств"""
    await c.answer("Недостаточно средств для этой ставки. Пополните баланс через /deposit", show_alert=True)

# ✅ НОВОЕ: Обработчик для кнопки "Своя ставка"
@router.callback_query(F.data == "custom_stake")
async def cb_custom_stake(c: types.CallbackQuery, state: FSMContext):
    """Запрашивает ввод пользовательской ставки"""
    await c.answer()

    user = c.from_user
    if not user:
        await c.message.answer("Ошибка идентификации")
        return

    user_id_str = str(user.id)
    balance, _ = await get_balance(user_id_str)

    await c.message.answer(
        f"✏️ <b>Введите свою ставку</b>\n\n"
        f"💼 Ваш баланс: <b>${balance/100:.2f}</b>\n\n"
        f"Введите сумму в долларах (например: 2.50 или 15)\n"
        f"Минимум: $0.50\n"
        f"Максимум: ${balance/100:.2f}\n\n"
        f"Отправьте /cancel для отмены"
    )

    await state.set_state(FSMStates.waiting_for_custom_stake)

@router.message(FSMStates.waiting_for_custom_stake)
async def process_custom_stake(m: types.Message, state: FSMContext):
    """Обрабатывает введенную пользовательскую ставку"""

    # ✅ ИЗМЕНЕНО: Получаем time_control из FSM
    fsm_data = await state.get_data()
    time_control_key = fsm_data.get("time_control")

    if not time_control_key:
        await m.answer("Ошибка: контроль времени не найден. Начните заново /new")
        await state.clear()
        return

    await state.clear()

    user = m.from_user
    if not user:
        await m.answer("Ошибка идентификации")
        return

    user_id_str = str(user.id)
    balance, _ = await get_balance(user_id_str)

    # Парсим ввод пользователя
    try:
        stake_input = m.text.strip().replace('$', '').replace(',', '.')
        stake_usd = float(stake_input)
        stake_cents = int(stake_usd * 100)
    except:
        await m.answer(
            "❌ Неверный формат суммы.\n\n"
            "Пожалуйста, введите число (например: 2.50 или 15)\n"
            "Попробуйте снова через /new" # было /play
        )
        return

    # Валидация
    if stake_cents < 50: # Минимум $0.50
        await m.answer(
            "❌ Минимальная ставка: $0.50\n\n"
            "Попробуйте снова через /new" # было /play
        )
        return

    if stake_cents > balance:
        await m.answer(
            f"❌ Недостаточно средств\n\n"
            f"Ставка: ${stake_cents/100:.2f}\n"
            f"Ваш баланс: ${balance/100:.2f}\n\n"
            f"Используйте /deposit для пополнения."
        )
        return

    # ✅ ИЗМЕНЕНО: Передаем time_control_key в функцию
    await m.answer(f"✅ Ставка установлена: ${stake_cents/100:.2f}")
    await start_matchmaking_with_stake(m, user, user_id_str, stake_cents, time_control_key)

# ✅ ИЗМЕНЕНО: Добавлен 'time_control_key'
async def start_matchmaking_with_stake(message: types.Message, user: types.User, user_id_str: str, stake_cents: int, time_control_key: str):
    """
    ✅ НОВОЕ: Запускает matchmaking с учетом ставки И ВРЕМЕНИ.
    Игроки подбираются только с той же ставкой и временем.
    """
    user_rating = await get_rating(user_id_str)
    rating_pool = get_rating_pool(user_rating)

    # ✅ ИЗМЕНЕНО: Создаем комбинированный pool_key: "rating_pool_time_stake"
    pool_key = f"{rating_pool}_{time_control_key}_{stake_cents}"

    waiting_pools = await load_waiting_pool()
    opponent_data = waiting_pools.get(pool_key)

    if not opponent_data:
        # --- (Начало) Код постановки в очередь ---
        def _to_usd(cents):
            return f"${cents / 100:.2f}"

        stake_info = "🆓 Бесплатная игра" if stake_cents == 0 else f"💰 Ставка: {_to_usd(stake_cents)}"

        # ✅ ИЗМЕНЕНО: Добавляем инфо о времени
        time_info_map = {
            "bullet_1_0": "🔫 Пуля (1+0)",
            "blitz_5_0": "⚡️ Блиц (5+0)",
            "rapid_10_0": "⏱ Рапид (10+0)",
            "classical_30_0": "🧐 Классика (30+0)"
        }
        time_info = time_info_map.get(time_control_key, time_control_key)

        queue_message = await message.answer(
            f"🔍 <b>Поиск соперника...</b>\n\n"
            f"⭐️ Ваш рейтинг: <code>{user_rating}</code>\n"
            f"📊 Пул: <code>{rating_pool}</code>\n"
            f"🕒 {time_info}\n" # ✅ ДОБАВЛЕНО
            f"💵 {stake_info}\n\n"
            f"⏱ Ищу достойного противника для вас!\n\n"
            f"💡 Нажмите /cancel для отмены"
        )

        waiting_pools[pool_key] = {
            "user_id": user.id,
            "user_fullname": user.full_name,
            "user_username": user.username,
            "chat_id": queue_message.chat.id,
            "message_id": queue_message.message_id,
            "stake_cents": stake_cents,
            "time_control_key": time_control_key # ✅ ДОБАВЛЕНО
        }
        await save_waiting_pool(waiting_pools)

        print(f"[Matchmaking] Игрок {user.id} (рейтинг {user_rating}, ставка ${stake_cents/100:.2f}, время {time_control_key}) встал в очередь (пул: {pool_key}).")
        return
        # --- (Конец) Код постановки в очередь ---

    # --- (Начало) Код, если соперник найден ---
    print(f"[Matchmaking] Игрок {user.id} (рейтинг {user_rating}, ставка ${stake_cents/100:.2f}) нашел соперника в пуле {pool_key}.")
    temp_message_p2 = await message.answer("⌛️ Соперник найден! Создаю игру...")

    opponent_user_id = opponent_data["user_id"]
    opponent_username = opponent_data["user_username"]
    opponent_fullname = opponent_data["user_fullname"]
    opponent_chat_id = opponent_data["chat_id"]
    opponent_message_id = opponent_data["message_id"]

    # ✅ ИЗМЕНЕНО: Достаем time_control_key из данных оппонента
    opponent_time_control_key = opponent_data.get("time_control_key", time_control_key)

    waiting_pools[pool_key] = None
    await save_waiting_pool(waiting_pools)

    # ... (Код назначения цветов - без изменений) ...
    if random.choice([True, False]):
        white_user_id = user_id_str
        black_user_id = str(opponent_user_id)
        white_user_name = user.full_name
        black_user_name = opponent_fullname
        white_token = uuid.uuid4().hex
        black_token = uuid.uuid4().hex
        white_msg_to_edit = temp_message_p2
        black_chat_id = opponent_chat_id
        black_message_id = opponent_message_id
        black_msg_to_edit = None
    else:
        white_user_id = str(opponent_user_id)
        black_user_id = user_id_str
        white_user_name = opponent_fullname
        black_user_name = user.full_name
        white_token = uuid.uuid4().hex
        black_token = uuid.uuid4().hex
        white_msg_to_edit = None
        white_chat_id = opponent_chat_id
        white_message_id = opponent_message_id
        black_msg_to_edit = temp_message_p2

    mid = uuid.uuid4().hex[:8]

    # ✅ ИЗМЕНЕНО: Получаем base_sec и inc_sec из конфига
    from app.core.config import TIME_CONTROLS, DEFAULT_GAME_TIME_SECONDS, DEFAULT_INCREMENT_SECONDS
    base_sec, inc_sec = TIME_CONTROLS.get(opponent_time_control_key, (DEFAULT_GAME_TIME_SECONDS, DEFAULT_INCREMENT_SECONDS))

    # ✅ ИСПРАВЛЕНИЕ: Нормализуем tg_id для SQL
    white_tg_id = normalize_tg_id(white_user_id)
    black_tg_id = normalize_tg_id(black_user_id)

    conn = await db_connect()
    try:
        await conn.execute(
            """INSERT INTO games(match_id, white_tg_id, black_tg_id, base_sec, inc_sec, fen, stake_cents, white_token, black_token)
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)""",
            mid, white_tg_id, black_tg_id, base_sec, inc_sec, 'startpos', stake_cents, white_token, black_token
        )
    except Exception as e:
         print(f"[TG] Ошибка создания игры: {e}")
         await message.answer(f"Ошибка создания игры: {e}")
         return
    finally:
        await db_release(conn)

    # Создаём Match объект и добавляем в память
    new_match = Match(mid=mid, base_sec=base_sec, inc_sec=inc_sec)
    new_match.white_tg = white_tg_id
    new_match.black_tg = black_tg_id
    # Добавляем игру в словарь активных игр (для дальнейшего управления)
    from app.handlers.web_handlers import ACTIVE_MATCHES_IN_MEMORY
    ACTIVE_MATCHES_IN_MEMORY[mid] = new_match

    print(f"[MatchMaking] Игра {mid} создана: {white_user_id} (W) vs {black_user_id} (B), ставка: ${stake_cents/100:.2f}, время: {base_sec}+{inc_sec}")

    # ✅ НОВОЕ: Сохраняем информацию о подтверждении матча в Redis
    from app.instances import redis as redis_client
    match_confirm_key = f"match_confirm:{mid}"
    match_confirm_data = {
        "white_id": white_user_id,
        "black_id": black_user_id,
        "white_confirmed": False,
        "black_confirmed": False,
        "white_token": white_token,
        "black_token": black_token,
        "stake_cents": stake_cents,
        "created_at": time.time()
    }
    await redis_client.setex(match_confirm_key, 300, json.dumps(match_confirm_data))  # 5 минут на подтверждение

    # Отправляем уведомления игроков с кнопками подтверждения
    def _to_usd(cents):
        return f"${cents / 100:.2f}"

    stake_info = f"💰 Ставка: {_to_usd(stake_cents)} (банк: {_to_usd(stake_cents * 2)})" if stake_cents > 0 else "🆓 Бесплатная игра"

    # ✅ НОВОЕ: Кнопки подтверждения вместо прямой ссылки
    kb_confirm = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Согласен играть", callback_data=f"match_confirm_{mid}")],
        [InlineKeyboardButton(text="❌ Отклонить", callback_data=f"match_decline_{mid}")]
    ])

    try:
        if white_msg_to_edit:
            await bot.edit_message_text(
                f"⚔️ <b>Соперник найден!</b>\n\n"
                f"👤 Противник: {black_user_name}\n"
                f"🎨 Ваш цвет: <b>Белые</b>\n"
                f"{stake_info}\n"
                f"🆔 ID партии: <code>{mid}</code>\n\n"
                f"⏰ Подтвердите участие в течение 5 минут:",
                chat_id=white_msg_to_edit.chat.id, 
                message_id=white_msg_to_edit.message_id, 
                reply_markup=kb_confirm
            )
        else:
            await bot.send_message(
                white_chat_id,
                f"⚔️ <b>Соперник найден!</b>\n\n"
                f"👤 Противник: {black_user_name}\n"
                f"🎨 Ваш цвет: <b>Белые</b>\n"
                f"{stake_info}\n"
                f"🆔 ID партии: <code>{mid}</code>\n\n"
                f"⏰ Подтвердите участие в течение 5 минут:",
                reply_markup=kb_confirm
            )
            try:
                await bot.delete_message(chat_id=white_chat_id, message_id=white_message_id)
            except:
                pass
    except Exception as e:
        print(f"[TG Error] Не смог уведомить Белых ({white_user_id}): {e}")

    try:
        if black_msg_to_edit:
            await bot.edit_message_text(
                f"⚔️ <b>Соперник найден!</b>\n\n"
                f"👤 Противник: {white_user_name}\n"
                f"🎨 Ваш цвет: <b>Чёрные</b>\n"
                f"{stake_info}\n"
                f"🆔 ID партии: <code>{mid}</code>\n\n"
                f"⏰ Подтвердите участие в течение 5 минут:",
                chat_id=black_msg_to_edit.chat.id, 
                message_id=black_msg_to_edit.message_id, 
                reply_markup=kb_confirm
            )
        else:
            await bot.send_message(
                black_chat_id,
                f"⚔️ <b>Соперник найден!</b>\n\n"
                f"👤 Противник: {white_user_name}\n"
                f"🎨 Ваш цвет: <b>Чёрные</b>\n"
                f"{stake_info}\n"
                f"🆔 ID партии: <code>{mid}</code>\n\n"
                f"⏰ Подтвердите участие в течение 5 минут:",
                reply_markup=kb_confirm
            )
            try:
                await bot.delete_message(chat_id=black_chat_id, message_id=black_message_id)
            except:
                pass
    except Exception as e:
        print(f"[TG Error] Не смог уведомить Черных ({black_user_id}): {e}")
    # --- (Конец) Код, если соперник найден ---


@router.message(Command("bot"))
async def cmd_bot(m: types.Message):
    """Команда /bot - Игра с компьютером"""
    user = m.from_user
    if not user:
        await m.answer("Не удалось получить информацию о вас.")
        return

    user_id_str = str(user.id)
    await ensure_user(user_id_str, user.full_name)

    # Проверка на бан
    # ✅ ИСПРАВЛЕНИЕ: Нормализуем tg_id для SQL
    user_tg_id = normalize_tg_id(user_id_str)

    conn = await db_connect()
    user_data = None
    try:
        user_data = await conn.fetchrow("SELECT is_banned, temp_banned_until FROM users WHERE tg_id = $1", user_tg_id)
    except Exception as e:
        print(f"[TG] Ошибка /bot guard: {e}")
    finally:
        await db_release(conn)

    if user_data:
        if user_data['is_banned'] == 1:
            await m.answer("🚫 Доступ к играм заблокирован **навсегда**.")
            return
        if user_data['temp_banned_until']:
            ban_time = user_data['temp_banned_until']
            if ban_time and datetime.datetime.now(ban_time.tzinfo) < ban_time:
                remaining = ban_time - datetime.datetime.now(ban_time.tzinfo)
                await m.answer(f"🚫 Доступ к играм временно заблокирован.\nОсталось: {str(remaining).split('.')[0]}")
                return

    # Создаем игру с ботом
    mid = uuid.uuid4().hex[:8]
    white_token = uuid.uuid4().hex
    black_token = uuid.uuid4().hex

    # Игрок всегда играет белыми, бот - черными
    white_user_id = user_id_str
    black_user_id = "BOT"  # Специальный ID для бота

    # ✅ ИСПРАВЛЕНИЕ: Нормализуем tg_id для SQL
    white_tg_id = normalize_tg_id(white_user_id)
    black_tg_id = "BOT"  # Сохраняем "BOT" как есть для совместимости с results table (NOT NULL constraint)

    conn = await db_connect()
    try:
        await conn.execute(
            """
            INSERT INTO games(match_id, white_tg_id, black_tg_id, base_sec, inc_sec, fen, stake_cents, white_token, black_token, is_bot_game)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
            ON CONFLICT (match_id) DO NOTHING
            """,
            mid, white_tg_id, black_tg_id, DEFAULT_GAME_TIME_SECONDS, DEFAULT_INCREMENT_SECONDS, 'startpos', 0, white_token, black_token, True
        )
        print(f"[Bot Game] Игра {mid} создана: {white_user_id} (Игрок) vs BOT")
    except Exception as e:
        print(f"[TG] Ошибка /bot create game: {e}")
        await m.answer(f"⚠️ Ошибка создания игры с ботом. Возможно нужно добавить колонку is_bot_game в БД.")
        return
    finally:
        await db_release(conn)

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🤖 Играть с Ботом", url=game_link(mid, token=white_token))]
    ])

    await m.answer(
        f"🤖 **Игра с компьютером создана!**\n\n"
        f"🎮 Вы играете **белыми**\n"
        f"🤖 Противник: **Stockfish Bot**\n"
        f"🆔 ID партии: <code>{mid}</code>\n\n"
        f"💡 Это тренировочный режим - ставки не работают",
        reply_markup=kb
    )

@router.message(Command("cancel"))
async def cmd_cancel(m: types.Message, state: FSMContext):
    """Отмена текущего действия или поиска игры"""
    current_state = await state.get_state()
    if current_state is not None:
        await state.clear()
        await m.answer("Действие отменено.")
        return

    user = m.from_user
    if not user:
        await m.answer("Не удалось получить информацию о вас.")
        return

    user_id_str = str(user.id)

    waiting_pools = await load_waiting_pool()
    found_in_pool = None
    player_data_to_clear = None

    for pool, player_data in waiting_pools.items():
        if player_data and player_data["user_id"] == user.id:
            found_in_pool = pool
            player_data_to_clear = player_data
            break

    if found_in_pool:
        queue_message_id = player_data_to_clear["message_id"]
        queue_chat_id = player_data_to_clear["chat_id"]

        waiting_pools[found_in_pool] = None
        await save_waiting_pool(waiting_pools)

        print(f"[Matchmaking] Игрок {user_id_str} отменил поиск (пул: {found_in_pool}).")
        await m.answer("✅ Поиск отменен.")
        try:
            await bot.edit_message_text("❌ Поиск отменен.", chat_id=queue_chat_id, message_id=queue_message_id, reply_markup=None)
        except Exception as e:
            print(f"[TG Error] Не смог отредактировать старое сообщение об отмене: {e}")
        return

    invite_mid_to_cancel = None
    conn = await db_connect()
    try:
        row = await conn.fetchrow(
            "SELECT match_id FROM games WHERE ((white_tg_id = $1 AND black_tg_id IS NULL) OR (black_tg_id = $2 AND white_tg_id IS NULL)) AND result IS NULL",
            user_id_str, user_id_str
        )
        if row:
            invite_mid_to_cancel = row[0]
            await conn.execute("DELETE FROM games WHERE match_id = $1", invite_mid_to_cancel)
    except Exception as e:
        print(f"[TG] Ошибка /cancel delete invite: {e}")
    finally:
        await db_release(conn)

    if invite_mid_to_cancel:
        await delete_game_state(invite_mid_to_cancel)
        print(f"[Invite] Игрок {user_id_str} отменил свое приглашение {invite_mid_to_cancel}.")
        await m.answer(f"✅ Ваше приглашение в игру (ID: `{invite_mid_to_cancel}`) отменено.")
        return

    await m.answer("Вы не находитесь в очереди и у вас нет активных приглашений.")

# --- Хэндлеры Игры (внутри игры) ---

# --- Хэндлеры для /check_player (админская команда) ---
@router.message(Command("check_player"))
async def cmd_check_player_start(m: types.Message, state: FSMContext):
    if not _is_admin(m.from_user.id): return
    await m.answer("🕵️‍♂️ Введите TG ID игрока для проверки:")
    await state.set_state(FSMStates.waiting_for_check_player_id)

@router.message(FSMStates.waiting_for_check_player_id)
async def cmd_check_player_receive_id(m: types.Message, state: FSMContext):
    await state.clear()

    # ✅ ИСПРАВЛЕНИЕ: Нормализуем tg_id для SQL (сохраняем raw для отображения)
    raw_target_id = m.text.strip()
    target_tg_id = normalize_tg_id(raw_target_id, allow_bot=True)

    conn = await db_connect()
    try:
        # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1'
        user_row = await conn.fetchrow("SELECT * FROM users WHERE tg_id=$1", target_tg_id)
        if not user_row:
            await m.answer(f"Игрок с ID <code>{raw_target_id}</code> не найден в базе.")
            await db_release(conn)
            return

        # ❗️ ИЗМЕНЕНИЕ: Передаем normalized tg_id
        avg_cpl, game_count = await _get_player_cpl_stats(conn, target_tg_id) # ❗️ await (OK)
        text = (
            f"🕵️‍♂️ **Досье на игрока:** <code>{raw_target_id}</code>\n"
            f"**Ник:** {user_row['name']}\n"
            f"**Текущий Рейтинг:** {user_row['rating']} ELO\n\n"
        )
        ban_status = "✅ Активен"
        if user_row['is_banned'] == 1:
            ban_status = "🚫 **ЗАБЛОКИРОВАН (НАВСЕГДА)**"
        elif user_row['temp_banned_until']:
            # ❗️ ИЗМЕНЕНИЕ: PostgreSQL возвращает datetime.datetime
            ban_time = user_row['temp_banned_until']
            if ban_time and datetime.datetime.now(ban_time.tzinfo) < ban_time: # ❗️ Сравниваем с учетом таймзоны
                remaining = ban_time - datetime.datetime.now(ban_time.tzinfo)
                ban_status = f"⚠️ **ВРЕМЕННО ЗАБАНЕН** (до {str(remaining).split('.')[0]})"
        text += (
            f"**Статус:** {ban_status}\n"
            f"**Счетчик CPL:** {user_row['suspicion_score']} / {SUSPICION_SCORE_BAN_THRESHOLD}\n"
            f"**Счетчик Штрафов (Stall):** {user_row['temp_ban_count']} (из 3)\n\n"
        )
        text += "📊 **Статистика Анти-Чита (CPL):**\n"
        if game_count > 0 and avg_cpl is not None:
            cpl_verdict = "Норма"
            if avg_cpl < 20: cpl_verdict = "🚩 **ЭКСТРЕМАЛЬНО НИЗКИЙ!**"
            elif avg_cpl < 35: cpl_verdict = "🚩 **Очень Низкий**"
            elif avg_cpl < 50: cpl_verdict = "Подозрительно"
            text += (
                f"• **Игр проанализировано:** {game_count}\n"
                f"• **Средний CPL:** **{avg_cpl:.2f}**\n"
                f"• **Вердикт:** {cpl_verdict}\n\n"
            )
        else:
            text += "• *Нет проанализированных игр.*\n\n"

        text += "⏳ **Анализ последней игры (CPL/Время):**\n"
        # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1, $2'
        last_game_row = await conn.fetchrow(
            """
            SELECT g.match_id FROM games g
            JOIN analysis_queue a ON g.match_id = a.match_id
            WHERE (g.white_tg_id = $1 OR g.black_tg_id = $2) AND a.status = 'done'
            ORDER BY g.ts_end DESC
            LIMIT 1
            """,
            target_tg_id, target_tg_id
        )

        if not last_game_row:
            text += "• *Нет записей.*\n"
        else:
            last_match_id = last_game_row['match_id']
            text += f"Матч: <code>{last_match_id}</code>\n"

            # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1, $2'
            moves = await conn.fetch(
                "SELECT move_number, color, move_san, duration_ms, cpl FROM game_moves WHERE match_id = $1 AND tg_id = $2 ORDER BY move_id ASC",
                last_match_id, target_tg_id
            )
            if not moves:
                text += "• *Нет данных о ходах.*\n"
            else:
                for move in moves:
                    cpl_text = f"{move['cpl']:.0f}" if move['cpl'] is not None else "N/A"
                    ms_text = f"{move['duration_ms']/1000.0:.1f}s"
                    text += f"    • {move['move_number']}{'.' if move['color'] == 'w' else '...'} {move['move_san']} (CPL: {cpl_text}) - **{ms_text}**\n"

        await m.answer(text)
    except Exception as e:
        await m.answer(f"Ошибка получения досье: {e}")
    finally:
        if conn: await db_release(conn)

@router.message(Command("ban"))
async def cmd_ban_start(m: types.Message, state: FSMContext):
    if not _is_admin(m.from_user.id): return
    await m.answer("🚫 Введите TG ID игрока для **перманентного** бана:")
    await state.set_state(FSMStates.waiting_for_ban_id)

@router.message(FSMStates.waiting_for_ban_id)
async def cmd_ban_receive_id(m: types.Message, state: FSMContext):
    await state.clear()
    target_id = m.text.strip()

    # ✅ ИСПРАВЛЕНИЕ: Нормализуем tg_id для SQL
    target_tg_id = normalize_tg_id(target_id)

    conn = await db_connect()
    try:
        # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1'
        status_str = await conn.execute("UPDATE users SET is_banned = 1 WHERE tg_id = $1", target_tg_id)
        rowcount = 0
        if status_str and status_str.startswith("UPDATE"):
             rowcount = int(status_str.split()[-1])

        if rowcount > 0:
            await m.answer(f"🚫 Игрок <code>{target_id}</code> **заблокирован (навсегда)**.")
        else:
            await m.answer(f"Игрок <code>{target_id}</code> не найден.")
    except Exception as e:
        await m.answer(f"Ошибка: {e}")
    finally:
        if conn: await db_release(conn)

@router.message(Command("unban"))
async def cmd_unban_start(m: types.Message, state: FSMContext):
    if not _is_admin(m.from_user.id): return
    await m.answer("✅ Введите TG ID игрока для **полной разблокировки** (сбросит все счетчики):")
    await state.set_state(FSMStates.waiting_for_unban_id)

@router.message(FSMStates.waiting_for_unban_id)
async def cmd_unban_receive_id(m: types.Message, state: FSMContext):
    await state.clear()
    target_id = m.text.strip()

    # ✅ ИСПРАВЛЕНИЕ: Нормализуем tg_id для SQL
    target_tg_id = normalize_tg_id(target_id)

    conn = await db_connect()
    try:
        # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1', temp_banned_until = NULL
        status_str = await conn.execute(
            "UPDATE users SET is_banned = 0, suspicion_score = 0, temp_ban_count = 0, temp_banned_until = NULL WHERE tg_id = $1",
            target_tg_id
        )
        rowcount = 0
        if status_str and status_str.startswith("UPDATE"):
             rowcount = int(status_str.split()[-1])

        if rowcount > 0:
            await m.answer(f"✅ Игрок <code>{target_id}</code> **полностью разблокирован**. Все счетчики сброшены.")
        else:
            await m.answer(f"Игрок <code>{target_id}</code> не найден.")
    except Exception as e:
        await m.answer(f"Ошибка: {e}")
    finally:
        if conn: await db_release(conn)

@router.message(Command("re_analyze"))
async def cmd_re_analyze_start(m: types.Message, state: FSMContext):
    if not _is_admin(m.from_user.id): return
    await m.answer("🔄 Введите ID **матча** для повторного анализа:")
    await state.set_state(FSMStates.waiting_for_re_analyze_id)

@router.message(FSMStates.waiting_for_re_analyze_id)
async def cmd_re_analyze_receive_id(m: types.Message, state: FSMContext):
    await state.clear()
    target_id = m.text.strip()
    conn = await db_connect()
    try:
        # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1'
        status_str = await conn.execute("UPDATE analysis_queue SET status = 'pending' WHERE match_id = $1", target_id)
        rowcount = 0
        if status_str and status_str.startswith("UPDATE"):
             rowcount = int(status_str.split()[-1])

        if rowcount > 0:
            await m.answer(f"🔄 Матч <code>{target_id}</code> отправлен на **повторный анализ**.")
        else:
            await m.answer(f"Матч <code>{target_id}</code> не найден в очереди анализа.")
    except Exception as e:
        await m.answer(f"Ошибка: {e}")
    finally:
        if conn: await db_release(conn)

@router.message(Command("search_banned"))
async def cmd_search_banned_start(m: types.Message, state: FSMContext):
    if not _is_admin(m.from_user.id): return
    await m.answer("🔍 Введите ID или часть Ника для поиска по **забаненным** игрокам:")
    await state.set_state(FSMStates.waiting_for_search_banned_query)

@router.message(FSMStates.waiting_for_search_banned_query)
async def cmd_search_banned_receive_query(m: types.Message, state: FSMContext):
    await state.clear()
    query = m.text.strip()
    conn = await db_connect()
    try:
        search_query = f"%{query}%"
        # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1, $2'
        found_users = await conn.fetch(
            "SELECT tg_id, name, rating, suspicion_score FROM users WHERE is_banned = 1 AND (tg_id = $1 OR name LIKE $2)",
            query, search_query
        )
        text = f"🔍 **Результаты поиска по банам (по '{query}')**\n\n"
        if not found_users:
            text += "• *Ничего не найдено.*\n"
        else:
            for user in found_users:
                text += (
                    f"• `{user['tg_id']}` - {user['name'] or 'Без имени'} ({user['rating']} ELO) - CPL Score: {user['suspicion_score']}\n"
                )
        text += f"\nИспользуйте <code>/banned_list {page + 1}</code> для след. страницы."
        await m.answer(text)
    except Exception as e:
        await m.answer(f"Ошибка: {e}")
    finally:
        if conn: await db_release(conn)

@router.message(Command("setrating"))
async def cmd_set_rating_start(m: types.Message, state: FSMContext):
    if not _is_admin(m.from_user.id):
        print(f"[ADMIN] User {m.from_user.id} не является админом")
        return
    print(f"[ADMIN] cmd_set_rating_start вызван для {m.from_user.id}")
    try:
        await m.answer("👑 Введите TG ID игрока, которому меняем рейтинг:")
        await state.set_state(FSMStates.waiting_for_setrating_id)
        print(f"[ADMIN] Сообщение отправлено, FSM состояние установлено")
    except Exception as e:
        print(f"[ADMIN ERROR] Ошибка в cmd_set_rating_start: {e}")
        import traceback
        traceback.print_exc()

@router.message(FSMStates.waiting_for_setrating_id)
async def handle_setrating_id(m: types.Message, state: FSMContext):
    target_id = m.text.strip()
    await state.update_data(target_id=target_id)
    await m.answer(f"✅ ID <code>{target_id}</code> принят. Теперь введите **новый рейтинг** (только цифры):")
    await state.set_state(FSMStates.waiting_for_setrating_rating)

@router.message(FSMStates.waiting_for_setrating_rating)
async def handle_setrating_rating(m: types.Message, state: FSMContext):
    data = await state.get_data()
    target_id = data.get('target_id')
    new_rating_str = m.text.strip()
    await state.clear()

    if not target_id:
        await m.answer("Ошибка: ID игрока был потерян. Попробуйте /setrating заново.")
        return

    try:
        new_rating = int(new_rating_str)
    except ValueError:
        await m.answer("Ошибка. Рейтинг должен быть числом. Действие отменено.")
        return

    try:
        # ✅ ИСПРАВЛЕНИЕ: Нормализуем tg_id для SQL
        target_tg_id = normalize_tg_id(target_id)
        await set_rating(target_tg_id, new_rating) # ❗️ await (OK)
        updated_rating = await get_rating(target_tg_id) # ❗️ await (OK)
        await m.answer(f"✅ Готово.\nРейтинг для <code>{target_id}</code> теперь <b>{updated_rating}</b>.")
        print(f"[Admin] {m.from_user.id} установил рейтинг {new_rating} для {target_id}.")
    except Exception as e:
        await m.answer(f"Произошла ошибка базы данных: {e}")

# --- Хэндлеры поддержки (для /support) ---

@router.message(Command("support"))
async def cmd_support_start(m: types.Message, state: FSMContext):
    if not ADMIN_TG_ID:
        await m.answer("К сожалению, функция поддержки не настроена администратором.")
        return
    await m.answer("💬 Пожалуйста, опишите вашу проблему или вопрос одним сообщением. Я перешлю его Администратору.\n\n(Для отмены введите /cancel)")
    await state.set_state(FSMStates.waiting_for_support_message)

@router.message(FSMStates.waiting_for_support_message)
async def handle_support_message(m: types.Message, state: FSMContext):
    await state.clear()
    if not ADMIN_TG_ID:
        await m.answer("Ошибка: не удалось найти администратора.")
        return

    user_id_str = str(m.from_user.id)
    user_name = m.from_user.full_name
    user_rating = 1200

    conn = await db_connect()
    try:
        # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1'
        user_row = await conn.fetchrow("SELECT username, elo FROM users WHERE tg_id=$1", user_id_str)
        if user_row:
            user_name = user_row['username'] or user_name
            user_rating = user_row['elo']
    except Exception:
        pass
    finally:
        await db_release(conn)

    admin_text = (
        f"💬 **Новый запрос в поддержку!**\n\n"
        f"**От:** {user_name} ({user_rating} ELO)\n"
        f"**ID:** <code>{user_id_str}</code>\n"
        f"--- (Сообщение) ---\n"
        f"{m.text or m.caption or '(Нет текста)'}" # ❗️ Добавил .caption
    )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✍️ Ответить игроку", callback_data=f"support_reply_{user_id_str}")]
    ])

    try:
        await bot.send_message(int(ADMIN_TG_ID), admin_text, reply_markup=kb)
        await m.answer("✅ Ваше сообщение отправлено Администратору. Ожидайте ответа.")
    except Exception as e:
        print(f"[Support] Не удалось отправить тикет админу: {e}")
        await m.answer("Произошла ошибка при отправке сообщения. Попробуйте позже.")



@router.callback_query(F.data.startswith("support_reply_"), StateFilter("*"))
async def cb_support_reply_start(c: types.CallbackQuery, state: FSMContext):
    if not _is_admin(c.from_user.id):
        await c.answer("Это кнопка только для Админа!", show_alert=True)
        return

    target_id = c.data.split("support_reply_")[1]
    await state.clear()
    await state.update_data(support_target_id=target_id)
    await state.set_state(FSMStates.waiting_for_support_reply)
    await c.message.answer(f"✍️ Введите ваш ответ для пользователя <code>{target_id}</code>.\n\n(Для отмены: /cancel)")
    await c.answer("Ожидаю ваш ответ...")

@router.message(FSMStates.waiting_for_support_reply)
async def handle_support_reply_text(m: types.Message, state: FSMContext):
    data = await state.get_data()
    target_id = data.get('support_target_id')
    await state.clear()

    if not target_id:
        await m.answer("Ошибка: ID игрока был потерян. Попробуйте заново.")
        return

    try:
        await bot.send_message(int(target_id), "**Сообщение от Администратора:**\n\n" + (m.text or m.caption or ''))
        await m.answer(f"✅ Сообщение успешно отправлено пользователю <code>{target_id}</code>.")
    except Exception as e:
        print(f"[Support Reply] Не смог отправить ответ игроку {target_id}: {e}")
        await m.answer(f"⚠️ **Ошибка!** Не удалось отправить сообщение пользователю <code>{target_id}</code>. (Возможно, он заблокировал бота).")

# --- Хэндлеры Статики ---

@router.message(Command("tos"))
async def cmd_tos(m: types.Message):
    text = (
        "📜 **Политика Честной Игры (Terms of Service)**\n\n"
        "Мы верим в честные шахматы. Играя в нашем боте, вы соглашаетесь соблюдать следующие правила.\n\n"
        "Нарушение этих правил приведет к автоматической блокировке вашего аккаунта (временной или постоянной).\n\n"
        "--- \n"
        "🚫 **1. ЗАПРЕЩЕНО: Использование Подсказок (Читерство)**\n\n"
        "Запрещено использование ЛЮБОЙ внешней помощи во время рейтинговой игры. Это включает, но не ограничивается:\n"
        "• Шахматными движками (Stockfish, Chess.com, Lichess и т.д.)\n"
        "• Приложениями для анализа\n"
        "• Помощью от других игроков\n"
        "• \"Opening books\" (Дебютными книгами)\n\n"
        "**Как мы это ловим:** Наша система (CPL-анализ) автоматически проверяет *каждую* игру. Если ваши ходы аномально совпадают с ходами движка, ваш \"Счетчик Подозрений\" будет расти. При достижении порога вы будете забанены навсегда.\n\n"
        "--- \n"
        "🚫 **2. ЗАПРЕЩЕНО: Намеренное Затягивание Времени (\"Stalling\")\n\n"
        "Запрещено намеренно \"зависать\" и не делать ходов, чтобы заставить оппонента ждать.\n\n"
        "**Как мы это ловим:** Наша система (3-Факторный Детектор) автоматически определяет это.\n"
        "• Штраф 1: Временный бан на 24 часа.\n"
        "• Штраф 2: Временный бан на 7 дней.\n"
        "• Штраф 3: Бан навгда.\n\n"
        "(Примечание: Если вы *честно* думали в сложной позиции или у вас было мало времени, система НЕ будет считать это нарушением).\n\n"
        "--- \n"
        "🚫 **3. ЗАПРЕЩЕНО: Намеренный Выход из Игры**\n\n"
        "Если вы отключаетесь от игры (закрыли вкладку или пропал интернет), у вас есть **1 минута (60 секунд)**, чтобы вернуться.\n\n"
        "Если вы не вернетесь, вам будет засчитано **поражение** в этой партии.\n\n"
        "(Примечание: Мы не баним за это. Но если вы делаете это постоянно, ваш рейтинг ELO быстро упадет).\n\n"
        "--- \n"
        "✅ **СОГЛАСИЕ**\n\n"
        "Начиная игру (start), вы подтверждаете, что прочитали, поняли и приняли эти правила.\n\n"
        "Для связи с администратором используйте /support."
    )
    await m.answer(text)

@router.message(Command("community"))
async def cmd_community(m: types.Message):
    COMMUNITY_LINK = "https://t.me/MyChessNews" # <--- ВАША ССЫЛКА
    text = (
        "👥 <b>Наше Сообщество</b>\n\n"
        "Присоединяйтесь к нашему главному Telegram-каналу, чтобы "
        "следить за новостями, обновлениями бота и обсуждать партии!"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➡️ Присоединиться", url=COMMUNITY_LINK)]
    ])
    await m.answer(text, reply_markup=kb)

# --- Rematch Handlers ---

@router.callback_query(F.data.startswith("rematch_accept:"))
async def handle_rematch_accept_deprecated(callback: types.CallbackQuery, state: FSMContext):
    """УСТАРЕЛО: Реванш теперь только в игре"""
    await callback.answer("Используйте кнопку реванша в игре", show_alert=True)
    return

@router.callback_query(F.data.startswith("rematch_accept_old:"))
async def handle_rematch_accept(callback: types.CallbackQuery, state: FSMContext):
    """
    ✅ ОБНОВЛЕННЫЙ Обработчик кнопки 'Принять реванш'.
    Использует FSM-совместимую логику (get_rematch_offer)
    """
    await callback.answer()

    offer_id = callback.data.split(":", 1)[1]
    user_id_str = str(callback.from_user.id)

    from app.core.game_store import get_rematch_offer, delete_rematch_offer
    from app.handlers.web_handlers import ACTIVE_MATCHES_IN_MEMORY # Нам все еще нужен этот кэш
    from app.core.config import TIME_CONTROLS, DEFAULT_GAME_TIME_SECONDS, DEFAULT_INCREMENT_SECONDS

    try:
        # 1. Получаем предложение из Redis (правильным способом)
        offer = await get_rematch_offer(offer_id)
        if not offer:
            await callback.message.edit_text("⏰ Запрос на реванш истёк или уже обработан.")
            return

        creator_id = offer["creator_id"]
        opponent_id = offer["opponent_id"]
        old_match_id = offer["match_id"]
        stake_cents = int(offer["stake_cents"])

        # 2. Проверяем, что кнопку нажал оппонент
        if user_id_str != opponent_id:
            await callback.message.edit_text("⚠️ Этот запрос предназначен не вам.")
            return

        # 3. Проверяем баланс (если ставка > 0)
        if stake_cents > 0:
            bal_creator, _ = await get_balance(creator_id)
            bal_opponent, _ = await get_balance(opponent_id)

            if bal_creator < stake_cents:
                await callback.message.edit_text(f"❌ Не удалось начать: у создателя реванша недостаточно средств (${bal_creator/100:.2f}).")
                await bot.send_message(int(creator_id), f"❌ Реванш не начат: недостаточно средств (${bal_creator/100:.2f}) для ставки ${stake_cents/100:.2f}.")
                await delete_rematch_offer(offer_id, creator_id, opponent_id)
                return

            if bal_opponent < stake_cents:
                await callback.message.edit_text(f"❌ Не удалось начать: у вас недостаточно средств (${bal_opponent/100:.2f}) для ставки ${stake_cents/100:.2f}.")
                await delete_rematch_offer(offer_id, creator_id, opponent_id)
                return

        # 4. Получаем настройки старой игры (контроль времени)
        conn = await db_connect()
        try:
            old_game = await conn.fetchrow("SELECT base_sec, inc_sec FROM games WHERE match_id=$1", old_match_id)
            if not old_game:
                await callback.message.edit_text("❌ Не найдена информация о предыдущей игре.")
                return

            base_sec = int(old_game['base_sec'] or 300)
            inc_sec = int(old_game['inc_sec'] or 0)
        finally:
            await db_release(conn)

        # 5. Создаём новую игру
        new_match_id = uuid.uuid4().hex[:8]

        # Меняем цвета местами
        new_white_tg = opponent_id # Тот кто принял, играет белыми
        new_black_tg = creator_id # Тот кто предложил, играет черными
        new_white_tg_norm = normalize_tg_id(new_white_tg)
        new_black_tg_norm = normalize_tg_id(new_black_tg)

        white_token = uuid.uuid4().hex
        black_token = uuid.uuid4().hex

        # Сохраняем в БД
        conn = await db_connect()
        try:
            await conn.execute(
                """INSERT INTO games
                   (match_id, white_tg_id, black_tg_id, fen, base_sec, inc_sec,
                    stake_cents, ts_start, white_token, black_token)
                   VALUES ($1, $2, $3, $4, $5, $6, $7, NOW(), $8, $9)""",
                new_match_id, new_white_tg_norm, new_black_tg_norm,
                "startpos",
                base_sec, inc_sec, stake_cents,
                white_token, black_token
            )
        finally:
            await db_release(conn)

        # Создаём Match объект и добавляем в память
        new_match = Match(mid=new_match_id, base_sec=base_sec, inc_sec=inc_sec)
        new_match.white_tg = new_white_tg_norm
        new_match.black_tg = new_black_tg_norm
        ACTIVE_MATCHES_IN_MEMORY[new_match_id] = new_match

        # 6. Отправляем уведомления
        white_link = game_link(new_match_id, white_token)
        black_link = game_link(new_match_id, black_token)
        stake_text = f"💰 Ставка: ${stake_cents/100:.2f}" if stake_cents > 0 else "🆓 Бесплатная игра"

        try:
            # Сообщение тому, кто принял (белые)
            await bot.send_message(
                chat_id=int(new_white_tg),
                text=f"✅ Реванш принят! Вы играете БЕЛЫМИ.\n\n{stake_text}\n🔗 Ссылка на игру:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🎮 Играть", url=white_link)]
                ])
            )
        except Exception as e:
            print(f"[Rematch] Ошибка отправки сообщения белым: {e}")

        try:
            # Сообщение тому, кто предложил (черные)
            await bot.send_message(
                chat_id=int(new_black_tg),
                text=f"✅ Реванш принят! Вы играете ЧЁРНЫМИ.\n\n{stake_text}\n🔗 Ссылка на игру:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🎮 Играть", url=black_link)]
                ])
            )
        except Exception as e:
            print(f"[Rematch] Ошибка отправки сообщения чёрным: {e}")

        # Обновляем сообщение с кнопками
        await callback.message.edit_text("✅ Вы приняли реванш! Игра создана.")

        # 7. Удаляем предложение из Redis
        await delete_rematch_offer(offer_id, creator_id, opponent_id)

        print(f"[Rematch] Реванш (FSM) создан: {new_match_id} (W:{new_white_tg}, B:{new_black_tg}), Ставка: {stake_cents}")

    except Exception as e:
        print(f"[Rematch Accept] Ошибка: {e}")
        await callback.message.edit_text(f"❌ Ошибка при создании реванша: {e}")
        # На всякий случай чистим предложение, если оно еще существует
        await delete_rematch_offer(offer_id)



@router.callback_query(F.data == "cancel_rematch")
async def handle_cancel_rematch(callback: types.CallbackQuery, state: FSMContext):
    """Отмена создания реванша"""
    try:
        await callback.answer()
    except:
        pass  # Игнорируем ошибку таймаута callback
    await state.clear()
    try:
        await callback.message.edit_text("❌ Создание реванша отменено.")
    except:
        await callback.message.answer("❌ Создание реванша отменено.")

@router.callback_query(F.data.startswith("rematch_stake:"), FSMStates.rematch_offer_enter_stake)
async def handle_rematch_stake_button(callback: types.CallbackQuery, state: FSMContext):
    """Обработчик кнопок выбора ставки для реванша"""
    try:
        await callback.answer()
    except:
        pass  # Игнорируем ошибку таймаута callback

    stake_cents = int(callback.data.split(":")[1])
    await process_rematch_stake(callback.from_user.id, stake_cents, state, callback.message)

@router.message(FSMStates.rematch_offer_enter_stake)
async def handle_rematch_stake_text(message: types.Message, state: FSMContext):
    """Обработчик текстового ввода ставки для реванша"""
    if message.text and message.text.startswith("/cancel"):
        await state.clear()
        await message.answer("❌ Создание реванша отменено.")
        return

    try:
        stake_usd = float(message.text.replace("$", "").replace(",", "."))
        if stake_usd < 0:
            await message.answer("❌ Ставка не может быть отрицательной. Попробуйте снова:")
            return
        if stake_usd > 10000:
            await message.answer("❌ Максимальная ставка: $10,000. Попробуйте снова:")
            return

        stake_cents = int(stake_usd * 100)
        await process_rematch_stake(message.from_user.id, stake_cents, state, message)
    except ValueError:
        await message.answer("❌ Неверный формат. Введите число (например: 10 или 25.50):")

async def process_rematch_stake(user_id: int, stake_cents: int, state: FSMContext, message):
    """Обрабатывает выбранную ставку и создает предложение реванша"""
    try:
        user_id_str = str(user_id)
        data = await state.get_data()
        opponent_id = data.get("rematch_opponent_id")
        match_id = data.get("rematch_match_id")

        if not opponent_id or not match_id:
            await message.answer("❌ Ошибка: данные реванша не найдены.")
            await state.clear()
            return

        # Проверяем баланс игрока
        if stake_cents > 0:
            from app.core.wallet import get_balance
            balance, _ = await get_balance(user_id_str)
            if balance < stake_cents:
                await message.answer(
                    f"❌ Недостаточно средств.\n\n"
                    f"Ваш баланс: ${balance/100:.2f}\n"
                    f"Требуется: ${stake_cents/100:.2f}\n\n"
                    f"Пополните баланс через /wallet"
                )
                await state.clear()
                return

        # Создаем предложение реванша
        import uuid
        offer_id = uuid.uuid4().hex[:12]

        from app.core.game_store import create_rematch_offer
        success = await create_rematch_offer(
            offer_id=offer_id,
            match_id=match_id,
            creator_id=user_id_str,
            opponent_id=opponent_id,
            stake_cents=stake_cents
        )

        if not success:
            await message.answer("❌ Не удалось создать предложение реванша. Попробуйте позже.")
            await state.clear()
            return

        await state.clear()

        # Получаем имя игрока
        conn = await db_connect()
        try:
            # ✅ ИСПРАВЛЕНИЕ: Запрос имени через 'name' вместо 'username'
            row = await conn.fetchrow("SELECT name FROM users WHERE tg_id=$1", user_id_str)
            player_name = row['name'] if row and row['name'] else f"Игрок {user_id_str[:4]}"
        finally:
            await db_release(conn)

        # Отправляем предложение оппоненту
        stake_text = "🆓 Бесплатная игра" if stake_cents == 0 else f"💰 Ставка: ${stake_cents/100:.2f}"

        try:
            await bot.send_message(
                chat_id=int(opponent_id),
                text=f"🎮 {player_name} предлагает реванш!\n\n{stake_text}\n\nВыберите действие:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="✅ Принять ставку", callback_data=f"rematch_accept:{offer_id}")],
                    [InlineKeyboardButton(text="💰 Изменить ставку", callback_data=f"rematch_change:{offer_id}")],
                    [InlineKeyboardButton(text="❌ Отклонить", callback_data=f"rematch_decline:{offer_id}")]
                ])
            )
            await message.answer(f"✅ Предложение реванша отправлено!\n\n{stake_text}\n\nОжидайте ответа соперника...")
        except Exception as e:
            print(f"[Rematch] Ошибка отправки предложения: {e}")
            await message.answer("⚠️ Не удалось отправить предложение сопернику (возможно, он заблокировал бота).")
            from app.core.game_store import delete_rematch_offer
            await delete_rematch_offer(offer_id, user_id_str, opponent_id)

    except Exception as e:
        print(f"[Rematch] Ошибка process_rematch_stake: {e}")
        error_msg = str(e).replace("<", "&lt;").replace(">", "&gt;")
        await message.answer(f"❌ Произошла ошибка: {error_msg}")
        await state.clear()

@router.callback_query(F.data.startswith("rematch_change:"), FSMStates.rematch_counter_enter_stake)
async def handle_rematch_counter_button(callback: types.CallbackQuery, state: FSMContext):
    """Обработчик кнопок выбора контр-ставки"""
    try:
        await callback.answer()
    except:
        pass  # Игнорируем ошибку таймаута callback

    stake_cents = int(callback.data.split(":")[1])
    await process_rematch_counter(callback.from_user.id, stake_cents, state, callback.message)

@router.message(FSMStates.rematch_counter_enter_stake)
async def handle_rematch_counter_text(message: types.Message, state: FSMContext):
    """Обработчик текстового ввода контр-ставки"""
    if message.text and message.text.startswith("/cancel"):
        await state.clear()
        await message.answer("❌ Изменение ставки отменено.")
        return

    try:
        stake_usd = float(message.text.replace("$", "").replace(",", "."))
        if stake_usd < 0:
            await message.answer("❌ Ставка не может быть отрицательной. Попробуйте снова:")
            return
        if stake_usd > 10000:
            await message.answer("❌ Максимальная ставка: $10,000. Попробуйте снова:")
            return

        stake_cents = int(stake_usd * 100)
        await process_rematch_counter(message.from_user.id, stake_cents, state, message)
    except ValueError:
        await message.answer("❌ Неверный формат. Введите число (например: 10 или 25.50):")

async def process_rematch_counter(user_id: int, stake_cents: int, state: FSMContext, message):
    """Обрабатывает контр-предложение ставки"""
    try:
        user_id_str = str(user_id)
        data = await state.get_data()
        offer_id = data.get("rematch_offer_id")

        from app.core.game_store import get_rematch_offer, update_rematch_offer
        offer = await get_rematch_offer(offer_id)

        if not offer:
            await message.answer("⏰ Предложение реванша истекло.")
            await state.clear()
            return

        # Проверяем баланс
        if stake_cents > 0:
            from app.core.wallet import get_balance
            balance, _ = await get_balance(user_id_str)
            if balance < stake_cents:
                await message.answer(
                    f"❌ Недостаточно средств.\n\n"
                    f"Ваш баланс: ${balance/100:.2f}\n"
                    f"Требуется: ${stake_cents/100:.2f}"
                )
                await state.clear()
                return

        # Обновляем предложение
        success = await update_rematch_offer(offer_id, stake_cents, user_id_str)
        if not success:
            await message.answer("❌ Не удалось обновить предложение.")
            await state.clear()
            return

        await state.clear()

        # Определяем кто создатель, кто оппонент
        creator_id = offer["creator_id"]
        opponent_id = offer["opponent_id"]
        other_id = creator_id if user_id_str == opponent_id else opponent_id

        # Получаем имя игрока
        conn = await db_connect()
        try:
            # ✅ ИСПРАВЛЕНИЕ: Запрос имени через 'name' вместо 'username'
            row = await conn.fetchrow("SELECT name FROM users WHERE tg_id=$1", user_id_str)
            player_name = row['name'] if row and row['name'] else f"Игрок {user_id_str[:4]}"
        finally:
            await db_release(conn)

        stake_text = "🆓 Бесплатная игра" if stake_cents == 0 else f"💰 Ставка: ${stake_cents/100:.2f}"

        try:
            # ✅ ИСПРАВЛЕНИЕ: Используем тот же offer_id для кнопок
            await bot.send_message(
                chat_id=int(other_id),
                text=f"🎮 {player_name} предложил новую ставку!\n\n{stake_text}\n\nВыберите действие:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="✅ Принять ставку", callback_data=f"rematch_accept:{offer_id}")],
                    [InlineKeyboardButton(text="💰 Изменить ставку", callback_data=f"rematch_change:{offer_id}")],
                    [InlineKeyboardButton(text="❌ Отклонить", callback_data=f"rematch_decline:{offer_id}")]
                ])
            )
            # ✅ ИСПРАВЛЕНИЕ: Обновляем сообщение с кнопками для отправителя тоже
            try:
                await message.edit_text(
                    f"✅ Контр-предложение отправлено!\n\n{stake_text}\n\nОжидайте ответа...",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text="❌ Отменить", callback_data=f"rematch_decline:{offer_id}")]
                    ])
                )
            except:
                await message.answer(f"✅ Контр-предложение отправлено!\n\n{stake_text}")

        except Exception as e:
            print(f"[Rematch] Ошибка отправки контр-предложения: {e}")
            await message.answer("⚠️ Не удалось отправить предложение сопернику.")

    except Exception as e:
        print(f"[Rematch] Ошибка process_rematch_counter: {e}")
        error_msg = str(e).replace("<", "&lt;").replace(">", "&gt;")
        await message.answer(f"❌ Произошла ошибка: {error_msg}")
        await state.clear()

@router.callback_query(F.data.startswith("rematch_decline:"))
async def handle_rematch_decline(callback: types.CallbackQuery):
    """✅ ОБНОВЛЕНО: Обработчик кнопки 'Отклонить реванш' с новой Redis структурой"""
    await callback.answer()

    offer_id = callback.data.split(":", 1)[1]
    user_id_str = str(callback.from_user.id)

    from app.core.game_store import get_rematch_offer, delete_rematch_offer

    try:
        offer = await get_rematch_offer(offer_id)
        if not offer:
            await callback.message.edit_text("⏰ Предложение реванша истекло или уже обработано.")
            return

        creator_id = offer["creator_id"]
        opponent_id = offer["opponent_id"]

        # Проверяем что пользователь участник предложения
        if user_id_str not in [creator_id, opponent_id]:
            await callback.message.edit_text("⚠️ Это предложение не для вас.")
            return

        other_id = creator_id if user_id_str == opponent_id else opponent_id

        # Уведомляем другого игрока
        try:
            conn = await db_connect()
            try:
                # ✅ ИСПРАВЛЕНИЕ: Запрос имени через 'name' вместо 'username'
                row = await conn.fetchrow("SELECT name FROM users WHERE tg_id=$1", user_id_str)
                player_name = row['name'] if row and row['name'] else f"Игрок {user_id_str[:4]}"
            finally:
                await db_release(conn)

            await bot.send_message(
                chat_id=int(other_id),
                text=f"❌ {player_name} отклонил предложение реванша."
            )
        except Exception as e:
            print(f"[Rematch] Ошибка отправки уведомления: {e}")

        # Обновляем сообщение
        await callback.message.edit_text("❌ Вы отклонили реванш.")

        # Удаляем предложение
        await delete_rematch_offer(offer_id, creator_id, opponent_id)

        print(f"[Rematch] Предложение отклонено: {offer_id}")

    except Exception as e:
        print(f"[Rematch Decline] Ошибка: {e}")
        await callback.message.edit_text(f"❌ Ошибка: {e}")

# --- Match Confirmation Handlers ---

@router.callback_query(F.data.startswith("match_confirm_"))
async def handle_match_confirm(callback: types.CallbackQuery):
    """Обработчик подтверждения участия в матче"""
    await callback.answer()

    match_id = callback.data.split("match_confirm_")[1]
    user_id = str(callback.from_user.id)

    from app.instances import redis as redis_client
    match_confirm_key = f"match_confirm:{match_id}"

    # Получаем данные подтверждения
    confirm_data_str = await redis_client.get(match_confirm_key)
    if not confirm_data_str:
        await callback.message.edit_text("⏰ Время на подтверждение истекло. Матч отменен.")
        return

    confirm_data = json.loads(confirm_data_str)
    white_id = confirm_data["white_id"]
    black_id = confirm_data["black_id"]

    # Определяем цвет игрока
    if user_id == white_id:
        confirm_data["white_confirmed"] = True
        color_text = "Белые"
    elif user_id == black_id:
        confirm_data["black_confirmed"] = True
        color_text = "Чёрные"
    else:
        await callback.message.edit_text("❌ Это не ваш матч")
        return

    # Сохраняем обновленные данные
    await redis_client.setex(match_confirm_key, 300, json.dumps(confirm_data))

    # Обновляем сообщение игрока
    await callback.message.edit_text(
        f"✅ Вы подтвердили участие ({color_text})\n\n"
        f"⏳ Ожидаем подтверждения соперника...",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="❌ Отменить", callback_data=f"match_decline_{match_id}")
        ]])
    )

    # Проверяем, подтвердили ли оба игрока
    if confirm_data["white_confirmed"] and confirm_data["black_confirmed"]:
        # ✅ ОБА ПОДТВЕРДИЛИ - НАЧИНАЕМ ИГРУ
        white_token = confirm_data["white_token"]
        black_token = confirm_data["black_token"]

        white_link = game_link(match_id, white_token)
        black_link = game_link(match_id, black_token)

        # Отправляем ссылки на игру
        kb_white = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="♟ Играть Белыми", url=white_link)
        ]])
        kb_black = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="♟ Играть Чёрными", url=black_link)
        ]])

        try:
            await bot.send_message(
                int(white_id),
                f"✅ <b>Оба игрока подтвердили участие!</b>\n\n"
                f"🎮 Игра началась. Удачи!",
                reply_markup=kb_white
            )
        except Exception as e:
            print(f"[Match Confirm] Ошибка отправки белым: {e}")

        try:
            await bot.send_message(
                int(black_id),
                f"✅ <b>Оба игрока подтвердили участие!</b>\n\n"
                f"🎮 Игра началась. Удачи!",
                reply_markup=kb_black
            )
        except Exception as e:
            print(f"[Match Confirm] Ошибка отправки черным: {e}")

        # Удаляем данные подтверждения
        await redis_client.delete(match_confirm_key)

        print(f"[Match Confirm] Матч {match_id} подтвержден обоими игроками")

@router.callback_query(F.data.startswith("match_decline_"))
async def handle_match_decline(callback: types.CallbackQuery):
    """Обработчик отклонения матча"""
    await callback.answer()

    match_id = callback.data.split("match_decline_")[1]
    user_id = str(callback.from_user.id)

    from app.instances import redis as redis_client
    match_confirm_key = f"match_confirm:{match_id}"

    # Получаем данные подтверждения
    confirm_data_str = await redis_client.get(match_confirm_key)
    if not confirm_data_str:
        await callback.message.edit_text("⏰ Матч уже отменен или завершен.")
        return

    confirm_data = json.loads(confirm_data_str)
    white_id = confirm_data["white_id"]
    black_id = confirm_data["black_id"]
    stake_cents = confirm_data["stake_cents"]

    # Определяем, кто отклонил
    if user_id == white_id:
        decliner_name = callback.from_user.full_name
        opponent_id = black_id
    elif user_id == black_id:
        decliner_name = callback.from_user.full_name
        opponent_id = white_id
    else:
        await callback.message.edit_text("❌ Это не ваш матч")
        return

    # ✅ ОТМЕНЯЕМ МАТЧ
    # 1. Возвращаем деньги обоим игрокам
    if stake_cents > 0:
        from app.core.wallet import wallet_unlock
        try:
            # Разблокируем ставки (если они были заблокированы)
            conn = await db_connect()
            try:
                # Проверяем, были ли заблокированы ставки
                locks = await conn.fetch(
                    "SELECT tg_id FROM wallet_tx WHERE match_id=$1 AND kind='stake_lock' AND status='completed'",
                    match_id
                )
                for lock in locks:
                    await wallet_unlock(lock['tg_id'], stake_cents, match_id, "match_declined")
            finally:
                await db_release(conn)
        except Exception as e:
            print(f"[Match Decline] Ошибка возврата ставок: {e}")

    # 2. Удаляем игру из БД
    conn = await db_connect()
    try:
        await conn.execute("DELETE FROM games WHERE match_id=$1", match_id)
    finally:
        await db_release(conn)

    # 3. Удаляем из Redis
    await redis_client.delete(match_confirm_key)
    from app.core.game_store import delete_game_state
    await delete_game_state(match_id)

    # 4. Уведомляем игроков
    await callback.message.edit_text(
        f"❌ <b>Матч отменен</b>\n\n"
        f"Вы отклонили участие в игре."
    )

    try:
        await bot.send_message(
            int(opponent_id),
            f"❌ <b>Матч отменен</b>\n\n"
            f"{decliner_name} отклонил участие в игре.\n"
            f"Ставки возвращены."
        )
    except Exception as e:
        print(f"[Match Decline] Ошибка уведомления оппонента: {e}")

    print(f"[Match Decline] Матч {match_id} отменен игроком {user_id}")

# --- Rematch Handlers ---

@router.callback_query(F.data.startswith("rematch_accept:"))
async def handle_rematch_accept_deprecated(callback: types.CallbackQuery, state: FSMContext):
    """УСТАРЕЛО: Реванш теперь только в игре"""
    await callback.answer("Используйте кнопку реванша в игре", show_alert=True)
    return

@router.callback_query(F.data.startswith("rematch_accept_old:"))
async def handle_rematch_accept(callback: types.CallbackQuery, state: FSMContext):
    """
    ✅ ОБНОВЛЕННЫЙ Обработчик кнопки 'Принять реванш'.
    Использует FSM-совместимую логику (get_rematch_offer)
    """
    await callback.answer()

    offer_id = callback.data.split(":", 1)[1]
    user_id_str = str(callback.from_user.id)

    from app.core.game_store import get_rematch_offer, delete_rematch_offer
    from app.handlers.web_handlers import ACTIVE_MATCHES_IN_MEMORY # Нам все еще нужен этот кэш
    from app.core.config import TIME_CONTROLS, DEFAULT_GAME_TIME_SECONDS, DEFAULT_INCREMENT_SECONDS

    try:
        # 1. Получаем предложение из Redis (правильным способом)
        offer = await get_rematch_offer(offer_id)
        if not offer:
            await callback.message.edit_text("⏰ Запрос на реванш истёк или уже обработан.")
            return

        creator_id = offer["creator_id"]
        opponent_id = offer["opponent_id"]
        old_match_id = offer["match_id"]
        stake_cents = int(offer["stake_cents"])

        # 2. Проверяем, что кнопку нажал оппонент
        if user_id_str != opponent_id:
            await callback.message.edit_text("⚠️ Этот запрос предназначен не вам.")
            return

        # 3. Проверяем баланс (если ставка > 0)
        if stake_cents > 0:
            bal_creator, _ = await get_balance(creator_id)
            bal_opponent, _ = await get_balance(opponent_id)

            if bal_creator < stake_cents:
                await callback.message.edit_text(f"❌ Не удалось начать: у создателя реванша недостаточно средств (${bal_creator/100:.2f}).")
                await bot.send_message(int(creator_id), f"❌ Реванш не начат: недостаточно средств (${bal_creator/100:.2f}) для ставки ${stake_cents/100:.2f}.")
                await delete_rematch_offer(offer_id, creator_id, opponent_id)
                return

            if bal_opponent < stake_cents:
                await callback.message.edit_text(f"❌ Не удалось начать: у вас недостаточно средств (${bal_opponent/100:.2f}) для ставки ${stake_cents/100:.2f}.")
                await delete_rematch_offer(offer_id, creator_id, opponent_id)
                return

        # 4. Получаем настройки старой игры (контроль времени)
        conn = await db_connect()
        try:
            old_game = await conn.fetchrow("SELECT base_sec, inc_sec FROM games WHERE match_id=$1", old_match_id)
            if not old_game:
                await callback.message.edit_text("❌ Не найдена информация о предыдущей игре.")
                return

            base_sec = int(old_game['base_sec'] or 300)
            inc_sec = int(old_game['inc_sec'] or 0)
        finally:
            await db_release(conn)

        # 5. Создаём новую игру
        new_match_id = uuid.uuid4().hex[:8]

        # Меняем цвета местами
        new_white_tg = opponent_id # Тот кто принял, играет белыми
        new_black_tg = creator_id # Тот кто предложил, играет черными
        new_white_tg_norm = normalize_tg_id(new_white_tg)
        new_black_tg_norm = normalize_tg_id(new_black_tg)

        white_token = uuid.uuid4().hex
        black_token = uuid.uuid4().hex

        # Сохраняем в БД
        conn = await db_connect()
        try:
            await conn.execute(
                """INSERT INTO games
                   (match_id, white_tg_id, black_tg_id, fen, base_sec, inc_sec,
                    stake_cents, ts_start, white_token, black_token)
                   VALUES ($1, $2, $3, $4, $5, $6, $7, NOW(), $8, $9)""",
                new_match_id, new_white_tg_norm, new_black_tg_norm,
                "startpos",
                base_sec, inc_sec, stake_cents,
                white_token, black_token
            )
        finally:
            await db_release(conn)

        # Создаём Match объект и добавляем в память
        new_match = Match(mid=new_match_id, base_sec=base_sec, inc_sec=inc_sec)
        new_match.white_tg = new_white_tg_norm
        new_match.black_tg = new_black_tg_norm
        ACTIVE_MATCHES_IN_MEMORY[new_match_id] = new_match

        # 6. Отправляем уведомления
        white_link = game_link(new_match_id, white_token)
        black_link = game_link(new_match_id, black_token)
        stake_text = f"💰 Ставка: ${stake_cents/100:.2f}" if stake_cents > 0 else "🆓 Бесплатная игра"

        try:
            # Сообщение тому, кто принял (белые)
            await bot.send_message(
                chat_id=int(new_white_tg),
                text=f"✅ Реванш принят! Вы играете БЕЛЫМИ.\n\n{stake_text}\n🔗 Ссылка на игру:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🎮 Играть", url=white_link)]
                ])
            )
        except Exception as e:
            print(f"[Rematch] Ошибка отправки сообщения белым: {e}")

        try:
            # Сообщение тому, кто предложил (черные)
            await bot.send_message(
                chat_id=int(new_black_tg),
                text=f"✅ Реванш принят! Вы играете ЧЁРНЫМИ.\n\n{stake_text}\n🔗 Ссылка на игру:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🎮 Играть", url=black_link)]
                ])
            )
        except Exception as e:
            print(f"[Rematch] Ошибка отправки сообщения чёрным: {e}")

        # Обновляем сообщение с кнопками
        await callback.message.edit_text("✅ Вы приняли реванш! Игра создана.")

        # 7. Удаляем предложение из Redis
        await delete_rematch_offer(offer_id, creator_id, opponent_id)

        print(f"[Rematch] Реванш (FSM) создан: {new_match_id} (W:{new_white_tg}, B:{new_black_tg}), Ставка: {stake_cents}")

    except Exception as e:
        print(f"[Rematch Accept] Ошибка: {e}")
        await callback.message.edit_text(f"❌ Ошибка при создании реванша: {e}")
        # На всякий случай чистим предложение, если оно еще существует
        await delete_rematch_offer(offer_id)



@router.callback_query(F.data == "cancel_rematch")
async def handle_cancel_rematch(callback: types.CallbackQuery, state: FSMContext):
    """Отмена создания реванша"""
    try:
        await callback.answer()
    except:
        pass  # Игнорируем ошибку таймаута callback
    await state.clear()
    try:
        await callback.message.edit_text("❌ Создание реванша отменено.")
    except:
        await callback.message.answer("❌ Создание реванша отменено.")

@router.callback_query(F.data.startswith("rematch_stake:"), FSMStates.rematch_offer_enter_stake)
async def handle_rematch_stake_button(callback: types.CallbackQuery, state: FSMContext):
    """Обработчик кнопок выбора ставки для реванша"""
    try:
        await callback.answer()
    except:
        pass  # Игнорируем ошибку таймаута callback

    stake_cents = int(callback.data.split(":")[1])
    await process_rematch_stake(callback.from_user.id, stake_cents, state, callback.message)

@router.message(FSMStates.rematch_offer_enter_stake)
async def handle_rematch_stake_text(message: types.Message, state: FSMContext):
    """Обработчик текстового ввода ставки для реванша"""
    if message.text and message.text.startswith("/cancel"):
        await state.clear()
        await message.answer("❌ Создание реванша отменено.")
        return

    try:
        stake_usd = float(message.text.replace("$", "").replace(",", "."))
        if stake_usd < 0:
            await message.answer("❌ Ставка не может быть отрицательной. Попробуйте снова:")
            return
        if stake_usd > 10000:
            await message.answer("❌ Максимальная ставка: $10,000. Попробуйте снова:")
            return

        stake_cents = int(stake_usd * 100)
        await process_rematch_stake(message.from_user.id, stake_cents, state, message)
    except ValueError:
        await message.answer("❌ Неверный формат. Введите число (например: 10 или 25.50):")

async def process_rematch_stake(user_id: int, stake_cents: int, state: FSMContext, message):
    """Обрабатывает выбранную ставку и создает предложение реванша"""
    try:
        user_id_str = str(user_id)
        data = await state.get_data()
        opponent_id = data.get("rematch_opponent_id")
        match_id = data.get("rematch_match_id")

        if not opponent_id or not match_id:
            await message.answer("❌ Ошибка: данные реванша не найдены.")
            await state.clear()
            return

        # Проверяем баланс игрока
        if stake_cents > 0:
            from app.core.wallet import get_balance
            balance, _ = await get_balance(user_id_str)
            if balance < stake_cents:
                await message.answer(
                    f"❌ Недостаточно средств.\n\n"
                    f"Ваш баланс: ${balance/100:.2f}\n"
                    f"Требуется: ${stake_cents/100:.2f}\n\n"
                    f"Пополните баланс через /wallet"
                )
                await state.clear()
                return

        # Создаем предложение реванша
        import uuid
        offer_id = uuid.uuid4().hex[:12]

        from app.core.game_store import create_rematch_offer
        success = await create_rematch_offer(
            offer_id=offer_id,
            match_id=match_id,
            creator_id=user_id_str,
            opponent_id=opponent_id,
            stake_cents=stake_cents
        )

        if not success:
            await message.answer("❌ Не удалось создать предложение реванша. Попробуйте позже.")
            await state.clear()
            return

        await state.clear()

        # Получаем имя игрока
        conn = await db_connect()
        try:
            # ✅ ИСПРАВЛЕНИЕ: Запрос имени через 'name' вместо 'username'
            row = await conn.fetchrow("SELECT name FROM users WHERE tg_id=$1", user_id_str)
            player_name = row['name'] if row and row['name'] else f"Игрок {user_id_str[:4]}"
        finally:
            await db_release(conn)

        # Отправляем предложение оппоненту
        stake_text = "🆓 Бесплатная игра" if stake_cents == 0 else f"💰 Ставка: ${stake_cents/100:.2f}"

        try:
            await bot.send_message(
                chat_id=int(opponent_id),
                text=f"🎮 {player_name} предлагает реванш!\n\n{stake_text}\n\nВыберите действие:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="✅ Принять ставку", callback_data=f"rematch_accept:{offer_id}")],
                    [InlineKeyboardButton(text="💰 Изменить ставку", callback_data=f"rematch_change:{offer_id}")],
                    [InlineKeyboardButton(text="❌ Отклонить", callback_data=f"rematch_decline:{offer_id}")]
                ])
            )
            await message.answer(f"✅ Предложение реванша отправлено!\n\n{stake_text}\n\nОжидайте ответа соперника...")
        except Exception as e:
            print(f"[Rematch] Ошибка отправки предложения: {e}")
            await message.answer("⚠️ Не удалось отправить предложение сопернику (возможно, он заблокировал бота).")
            from app.core.game_store import delete_rematch_offer
            await delete_rematch_offer(offer_id, user_id_str, opponent_id)

    except Exception as e:
        print(f"[Rematch] Ошибка process_rematch_stake: {e}")
        error_msg = str(e).replace("<", "&lt;").replace(">", "&gt;")
        await message.answer(f"❌ Произошла ошибка: {error_msg}")
        await state.clear()

@router.callback_query(F.data.startswith("rematch_change:"), FSMStates.rematch_counter_enter_stake)
async def handle_rematch_counter_button(callback: types.CallbackQuery, state: FSMContext):
    """Обработчик кнопок выбора контр-ставки"""
    try:
        await callback.answer()
    except:
        pass  # Игнорируем ошибку таймаута callback

    stake_cents = int(callback.data.split(":")[1])
    await process_rematch_counter(callback.from_user.id, stake_cents, state, callback.message)

@router.message(FSMStates.rematch_counter_enter_stake)
async def handle_rematch_counter_text(message: types.Message, state: FSMContext):
    """Обработчик текстового ввода контр-ставки"""
    if message.text and message.text.startswith("/cancel"):
        await state.clear()
        await message.answer("❌ Изменение ставки отменено.")
        return

    try:
        stake_usd = float(message.text.replace("$", "").replace(",", "."))
        if stake_usd < 0:
            await message.answer("❌ Ставка не может быть отрицательной. Попробуйте снова:")
            return
        if stake_usd > 10000:
            await message.answer("❌ Максимальная ставка: $10,000. Попробуйте снова:")
            return

        stake_cents = int(stake_usd * 100)
        await process_rematch_counter(message.from_user.id, stake_cents, state, message)
    except ValueError:
        await message.answer("❌ Неверный формат. Введите число (например: 10 или 25.50):")

async def process_rematch_counter(user_id: int, stake_cents: int, state: FSMContext, message):
    """Обрабатывает контр-предложение ставки"""
    try:
        user_id_str = str(user_id)
        data = await state.get_data()
        offer_id = data.get("rematch_offer_id")

        from app.core.game_store import get_rematch_offer, update_rematch_offer
        offer = await get_rematch_offer(offer_id)

        if not offer:
            await message.answer("⏰ Предложение реванша истекло.")
            await state.clear()
            return

        # Проверяем баланс
        if stake_cents > 0:
            from app.core.wallet import get_balance
            balance, _ = await get_balance(user_id_str)
            if balance < stake_cents:
                await message.answer(
                    f"❌ Недостаточно средств.\n\n"
                    f"Ваш баланс: ${balance/100:.2f}\n"
                    f"Требуется: ${stake_cents/100:.2f}"
                )
                await state.clear()
                return

        # Обновляем предложение
        success = await update_rematch_offer(offer_id, stake_cents, user_id_str)
        if not success:
            await message.answer("❌ Не удалось обновить предложение.")
            await state.clear()
            return

        await state.clear()

        # Определяем кто создатель, кто оппонент
        creator_id = offer["creator_id"]
        opponent_id = offer["opponent_id"]
        other_id = creator_id if user_id_str == opponent_id else opponent_id

        # Получаем имя игрока
        conn = await db_connect()
        try:
            # ✅ ИСПРАВЛЕНИЕ: Запрос имени через 'name' вместо 'username'
            row = await conn.fetchrow("SELECT name FROM users WHERE tg_id=$1", user_id_str)
            player_name = row['name'] if row and row['name'] else f"Игрок {user_id_str[:4]}"
        finally:
            await db_release(conn)

        stake_text = "🆓 Бесплатная игра" if stake_cents == 0 else f"💰 Ставка: ${stake_cents/100:.2f}"

        try:
            # ✅ ИСПРАВЛЕНИЕ: Используем тот же offer_id для кнопок
            await bot.send_message(
                chat_id=int(other_id),
                text=f"🎮 {player_name} предложил новую ставку!\n\n{stake_text}\n\nВыберите действие:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="✅ Принять ставку", callback_data=f"rematch_accept:{offer_id}")],
                    [InlineKeyboardButton(text="💰 Изменить ставку", callback_data=f"rematch_change:{offer_id}")],
                    [InlineKeyboardButton(text="❌ Отклонить", callback_data=f"rematch_decline:{offer_id}")]
                ])
            )
            # ✅ ИСПРАВЛЕНИЕ: Обновляем сообщение с кнопками для отправителя тоже
            try:
                await message.edit_text(
                    f"✅ Контр-предложение отправлено!\n\n{stake_text}\n\nОжидайте ответа...",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text="❌ Отменить", callback_data=f"rematch_decline:{offer_id}")]
                    ])
                )
            except:
                await message.answer(f"✅ Контр-предложение отправлено!\n\n{stake_text}")

        except Exception as e:
            print(f"[Rematch] Ошибка отправки контр-предложения: {e}")
            await message.answer("⚠️ Не удалось отправить предложение сопернику.")

    except Exception as e:
        print(f"[Rematch] Ошибка process_rematch_counter: {e}")
        error_msg = str(e).replace("<", "&lt;").replace(">", "&gt;")
        await message.answer(f"❌ Произошла ошибка: {error_msg}")
        await state.clear()

@router.callback_query(F.data.startswith("rematch_decline:"))
async def handle_rematch_decline(callback: types.CallbackQuery):
    """✅ ОБНОВЛЕНО: Обработчик кнопки 'Отклонить реванш' с новой Redis структурой"""
    await callback.answer()

    offer_id = callback.data.split(":", 1)[1]
    user_id_str = str(callback.from_user.id)

    from app.core.game_store import get_rematch_offer, delete_rematch_offer

    try:
        offer = await get_rematch_offer(offer_id)
        if not offer:
            await callback.message.edit_text("⏰ Предложение реванша истекло или уже обработано.")
            return

        creator_id = offer["creator_id"]
        opponent_id = offer["opponent_id"]

        # Проверяем что пользователь участник предложения
        if user_id_str not in [creator_id, opponent_id]:
            await callback.message.edit_text("⚠️ Это предложение не для вас.")
            return

        other_id = creator_id if user_id_str == opponent_id else opponent_id

        # Уведомляем другого игрока
        try:
            conn = await db_connect()
            try:
                # ✅ ИСПРАВЛЕНИЕ: Запрос имени через 'name' вместо 'username'
                row = await conn.fetchrow("SELECT name FROM users WHERE tg_id=$1", user_id_str)
                player_name = row['name'] if row and row['name'] else f"Игрок {user_id_str[:4]}"
            finally:
                await db_release(conn)

            await bot.send_message(
                chat_id=int(other_id),
                text=f"❌ {player_name} отклонил предложение реванша."
            )
        except Exception as e:
            print(f"[Rematch] Ошибка отправки уведомления: {e}")

        # Обновляем сообщение
        await callback.message.edit_text("❌ Вы отклонили реванш.")

        # Удаляем предложение
        await delete_rematch_offer(offer_id, creator_id, opponent_id)

        print(f"[Rematch] Предложение отклонено: {offer_id}")

    except Exception as e:
        print(f"[Rematch Decline] Ошибка: {e}")
        await callback.message.edit_text(f"❌ Ошибка: {e}")

# --- Match Confirmation Handlers ---

@router.callback_query(F.data.startswith("match_confirm_"))
async def handle_match_confirm(callback: types.CallbackQuery):
    """Обработчик подтверждения участия в матче"""
    await callback.answer()

    match_id = callback.data.split("match_confirm_")[1]
    user_id = str(callback.from_user.id)

    from app.instances import redis as redis_client
    match_confirm_key = f"match_confirm:{match_id}"

    # Получаем данные подтверждения
    confirm_data_str = await redis_client.get(match_confirm_key)
    if not confirm_data_str:
        await callback.message.edit_text("⏰ Время на подтверждение истекло. Матч отменен.")
        return

    confirm_data = json.loads(confirm_data_str)
    white_id = confirm_data["white_id"]
    black_id = confirm_data["black_id"]

    # Определяем цвет игрока
    if user_id == white_id:
        confirm_data["white_confirmed"] = True
        color_text = "Белые"
    elif user_id == black_id:
        confirm_data["black_confirmed"] = True
        color_text = "Чёрные"
    else:
        await callback.message.edit_text("❌ Это не ваш матч")
        return

    # Сохраняем обновленные данные
    await redis_client.setex(match_confirm_key, 300, json.dumps(confirm_data))

    # Обновляем сообщение игрока
    await callback.message.edit_text(
        f"✅ Вы подтвердили участие ({color_text})\n\n"
        f"⏳ Ожидаем подтверждения соперника...",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="❌ Отменить", callback_data=f"match_decline_{match_id}")
        ]])
    )

    # Проверяем, подтвердили ли оба игрока
    if confirm_data["white_confirmed"] and confirm_data["black_confirmed"]:
        # ✅ ОБА ПОДТВЕРДИЛИ - НАЧИНАЕМ ИГРУ
        white_token = confirm_data["white_token"]
        black_token = confirm_data["black_token"]

        white_link = game_link(match_id, white_token)
        black_link = game_link(match_id, black_token)

        # Отправляем ссылки на игру
        kb_white = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="♟ Играть Белыми", url=white_link)
        ]])
        kb_black = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="♟ Играть Чёрными", url=black_link)
        ]])

        try:
            await bot.send_message(
                int(white_id),
                f"✅ <b>Оба игрока подтвердили участие!</b>\n\n"
                f"🎮 Игра началась. Удачи!",
                reply_markup=kb_white
            )
        except Exception as e:
            print(f"[Match Confirm] Ошибка отправки белым: {e}")

        try:
            await bot.send_message(
                int(black_id),
                f"✅ <b>Оба игрока подтвердили участие!</b>\n\n"
                f"🎮 Игра началась. Удачи!",
                reply_markup=kb_black
            )
        except Exception as e:
            print(f"[Match Confirm] Ошибка отправки черным: {e}")

        # Удаляем данные подтверждения
        await redis_client.delete(match_confirm_key)

        print(f"[Match Confirm] Матч {match_id} подтвержден обоими игроками")

@router.callback_query(F.data.startswith("match_decline_"))
async def handle_match_decline(callback: types.CallbackQuery):
    """Обработчик отклонения матча"""
    await callback.answer()

    match_id = callback.data.split("match_decline_")[1]
    user_id = str(callback.from_user.id)

    from app.instances import redis as redis_client
    match_confirm_key = f"match_confirm:{match_id}"

    # Получаем данные подтверждения
    confirm_data_str = await redis_client.get(match_confirm_key)
    if not confirm_data_str:
        await callback.message.edit_text("⏰ Матч уже отменен или завершен.")
        return

    confirm_data = json.loads(confirm_data_str)
    white_id = confirm_data["white_id"]
    black_id = confirm_data["black_id"]
    stake_cents = confirm_data["stake_cents"]

    # Определяем, кто отклонил
    if user_id == white_id:
        decliner_name = callback.from_user.full_name
        opponent_id = black_id
    elif user_id == black_id:
        decliner_name = callback.from_user.full_name
        opponent_id = white_id
    else:
        await callback.message.edit_text("❌ Это не ваш матч")
        return

    # ✅ ОТМЕНЯЕМ МАТЧ
    # 1. Возвращаем деньги обоим игрокам
    if stake_cents > 0:
        from app.core.wallet import wallet_unlock
        try:
            # Разблокируем ставки (если они были заблокированы)
            conn = await db_connect()
            try:
                # Проверяем, были ли заблокированы ставки
                locks = await conn.fetch(
                    "SELECT tg_id FROM wallet_tx WHERE match_id=$1 AND kind='stake_lock' AND status='completed'",
                    match_id
                )
                for lock in locks:
                    await wallet_unlock(lock['tg_id'], stake_cents, match_id, "match_declined")
            finally:
                await db_release(conn)
        except Exception as e:
            print(f"[Match Decline] Ошибка возврата ставок: {e}")

    # 2. Удаляем игру из БД
    conn = await db_connect()
    try:
        await conn.execute("DELETE FROM games WHERE match_id=$1", match_id)
    finally:
        await db_release(conn)

    # 3. Удаляем из Redis
    await redis_client.delete(match_confirm_key)
    from app.core.game_store import delete_game_state
    await delete_game_state(match_id)

    # 4. Уведомляем игроков
    await callback.message.edit_text(
        f"❌ <b>Матч отменен</b>\n\n"
        f"Вы отклонили участие в игре."
    )

    try:
        await bot.send_message(
            int(opponent_id),
            f"❌ <b>Матч отменен</b>\n\n"
            f"{decliner_name} отклонил участие в игре.\n"
            f"Ставки возвращены."
        )
    except Exception as e:
        print(f"[Match Decline] Ошибка уведомления оппонента: {e}")

    print(f"[Match Decline] Матч {match_id} отменен игроком {user_id}")

# --- Rematch Handlers ---

@router.callback_query(F.data.startswith("rematch_accept:"))
async def handle_rematch_accept_deprecated(callback: types.CallbackQuery, state: FSMContext):
    """УСТАРЕЛО: Реванш теперь только в игре"""
    await callback.answer("Используйте кнопку реванша в игре", show_alert=True)
    return

@router.callback_query(F.data.startswith("rematch_accept_old:"))
async def handle_rematch_accept(callback: types.CallbackQuery, state: FSMContext):
    """
    ✅ ОБНОВЛЕННЫЙ Обработчик кнопки 'Принять реванш'.
    Использует FSM-совместимую логику (get_rematch_offer)
    """
    await callback.answer()

    offer_id = callback.data.split(":", 1)[1]
    user_id_str = str(callback.from_user.id)

    from app.core.game_store import get_rematch_offer, delete_rematch_offer
    from app.handlers.web_handlers import ACTIVE_MATCHES_IN_MEMORY # Нам все еще нужен этот кэш
    from app.core.config import TIME_CONTROLS, DEFAULT_GAME_TIME_SECONDS, DEFAULT_INCREMENT_SECONDS

    try:
        # 1. Получаем предложение из Redis (правильным способом)
        offer = await get_rematch_offer(offer_id)
        if not offer:
            await callback.message.edit_text("⏰ Запрос на реванш истёк или уже обработан.")
            return

        creator_id = offer["creator_id"]
        opponent_id = offer["opponent_id"]
        old_match_id = offer["match_id"]
        stake_cents = int(offer["stake_cents"])

        # 2. Проверяем, что кнопку нажал оппонент
        if user_id_str != opponent_id:
            await callback.message.edit_text("⚠️ Этот запрос предназначен не вам.")
            return

        # 3. Проверяем баланс (если ставка > 0)
        if stake_cents > 0:
            bal_creator, _ = await get_balance(creator_id)
            bal_opponent, _ = await get_balance(opponent_id)

            if bal_creator < stake_cents:
                await callback.message.edit_text(f"❌ Не удалось начать: у создателя реванша недостаточно средств (${bal_creator/100:.2f}).")
                await bot.send_message(int(creator_id), f"❌ Реванш не начат: недостаточно средств (${bal_creator/100:.2f}) для ставки ${stake_cents/100:.2f}.")
                await delete_rematch_offer(offer_id, creator_id, opponent_id)
                return

            if bal_opponent < stake_cents:
                await callback.message.edit_text(f"❌ Не удалось начать: у вас недостаточно средств (${bal_opponent/100:.2f}) для ставки ${stake_cents/100:.2f}.")
                await delete_rematch_offer(offer_id, creator_id, opponent_id)
                return

        # 4. Получаем настройки старой игры (контроль времени)
        conn = await db_connect()
        try:
            old_game = await conn.fetchrow("SELECT base_sec, inc_sec FROM games WHERE match_id=$1", old_match_id)
            if not old_game:
                await callback.message.edit_text("❌ Не найдена информация о предыдущей игре.")
                return

            base_sec = int(old_game['base_sec'] or 300)
            inc_sec = int(old_game['inc_sec'] or 0)
        finally:
            await db_release(conn)

        # 5. Создаём новую игру
        new_match_id = uuid.uuid4().hex[:8]

        # Меняем цвета местами
        new_white_tg = opponent_id # Тот кто принял, играет белыми
        new_black_tg = creator_id # Тот кто предложил, играет черными
        new_white_tg_norm = normalize_tg_id(new_white_tg)
        new_black_tg_norm = normalize_tg_id(new_black_tg)

        white_token = uuid.uuid4().hex
        black_token = uuid.uuid4().hex

        # Сохраняем в БД
        conn = await db_connect()
        try:
            await conn.execute(
                """INSERT INTO games
                   (match_id, white_tg_id, black_tg_id, fen, base_sec, inc_sec,
                    stake_cents, ts_start, white_token, black_token)
                   VALUES ($1, $2, $3, $4, $5, $6, $7, NOW(), $8, $9)""",
                new_match_id, new_white_tg_norm, new_black_tg_norm,
                "startpos",
                base_sec, inc_sec, stake_cents,
                white_token, black_token
            )
        finally:
            await db_release(conn)

        # Создаём Match объект и добавляем в память
        new_match = Match(mid=new_match_id, base_sec=base_sec, inc_sec=inc_sec)
        new_match.white_tg = new_white_tg_norm
        new_match.black_tg = new_black_tg_norm
        ACTIVE_MATCHES_IN_MEMORY[new_match_id] = new_match

        # 6. Отправляем уведомления
        white_link = game_link(new_match_id, white_token)
        black_link = game_link(new_match_id, black_token)
        stake_text = f"💰 Ставка: ${stake_cents/100:.2f}" if stake_cents > 0 else "🆓 Бесплатная игра"

        try:
            # Сообщение тому, кто принял (белые)
            await bot.send_message(
                chat_id=int(new_white_tg),
                text=f"✅ Реванш принят! Вы играете БЕЛЫМИ.\n\n{stake_text}\n🔗 Ссылка на игру:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🎮 Играть", url=white_link)]
                ])
            )
        except Exception as e:
            print(f"[Rematch] Ошибка отправки сообщения белым: {e}")

        try:
            # Сообщение тому, кто предложил (черные)
            await bot.send_message(
                chat_id=int(new_black_tg),
                text=f"✅ Реванш принят! Вы играете ЧЁРНЫМИ.\n\n{stake_text}\n🔗 Ссылка на игру:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🎮 Играть", url=black_link)]
                ])
            )
        except Exception as e:
            print(f"[Rematch] Ошибка отправки сообщения чёрным: {e}")

        # Обновляем сообщение с кнопками
        await callback.message.edit_text("✅ Вы приняли реванш! Игра создана.")

        # 7. Удаляем предложение из Redis
        await delete_rematch_offer(offer_id, creator_id, opponent_id)

        print(f"[Rematch] Реванш (FSM) создан: {new_match_id} (W:{new_white_tg}, B:{new_black_tg}), Ставка: {stake_cents}")

    except Exception as e:
        print(f"[Rematch Accept] Ошибка: {e}")
        await callback.message.edit_text(f"❌ Ошибка при создании реванша: {e}")
        # На всякий случай чистим предложение, если оно еще существует
        await delete_rematch_offer(offer_id)



@router.callback_query(F.data == "cancel_rematch")
async def handle_cancel_rematch(callback: types.CallbackQuery, state: FSMContext):
    """Отмена создания реванша"""
    try:
        await callback.answer()
    except:
        pass  # Игнорируем ошибку таймаута callback
    await state.clear()
    try:
        await callback.message.edit_text("❌ Создание реванша отменено.")
    except:
        await callback.message.answer("❌ Создание реванша отменено.")

@router.callback_query(F.data.startswith("rematch_stake:"), FSMStates.rematch_offer_enter_stake)
async def handle_rematch_stake_button(callback: types.CallbackQuery, state: FSMContext):
    """Обработчик кнопок выбора ставки для реванша"""
    try:
        await callback.answer()
    except:
        pass  # Игнорируем ошибку таймаута callback

    stake_cents = int(callback.data.split(":")[1])
    await process_rematch_stake(callback.from_user.id, stake_cents, state, callback.message)

@router.message(FSMStates.rematch_offer_enter_stake)
async def handle_rematch_stake_text(message: types.Message, state: FSMContext):
    """Обработчик текстового ввода ставки для реванша"""
    if message.text and message.text.startswith("/cancel"):
        await state.clear()
        await message.answer("❌ Создание реванша отменено.")
        return

    try:
        stake_usd = float(message.text.replace("$", "").replace(",", "."))
        if stake_usd < 0:
            await message.answer("❌ Ставка не может быть отрицательной. Попробуйте снова:")
            return
        if stake_usd > 10000:
            await message.answer("❌ Максимальная ставка: $10,000. Попробуйте снова:")
            return

        stake_cents = int(stake_usd * 100)
        await process_rematch_stake(message.from_user.id, stake_cents, state, message)
    except ValueError:
        await message.answer("❌ Неверный формат. Введите число (например: 10 или 25.50):")

async def process_rematch_stake(user_id: int, stake_cents: int, state: FSMContext, message):
    """Обрабатывает выбранную ставку и создает предложение реванша"""
    try:
        user_id_str = str(user_id)
        data = await state.get_data()
        opponent_id = data.get("rematch_opponent_id")
        match_id = data.get("rematch_match_id")

        if not opponent_id or not match_id:
            await message.answer("❌ Ошибка: данные реванша не найдены.")
            await state.clear()
            return

        # Проверяем баланс игрока
        if stake_cents > 0:
            from app.core.wallet import get_balance
            balance, _ = await get_balance(user_id_str)
            if balance < stake_cents:
                await message.answer(
                    f"❌ Недостаточно средств.\n\n"
                    f"Ваш баланс: ${balance/100:.2f}\n"
                    f"Требуется: ${stake_cents/100:.2f}"
                )
                await state.clear()
                return

        # Создаем предложение реванша
        import uuid
        offer_id = uuid.uuid4().hex[:12]

        from app.core.game_store import create_rematch_offer
        success = await create_rematch_offer(
            offer_id=offer_id,
            match_id=match_id,
            creator_id=user_id_str,
            opponent_id=opponent_id,
            stake_cents=stake_cents
        )

        if not success:
            await message.answer("❌ Не удалось создать предложение реванша. Попробуйте позже.")
            await state.clear()
            return

        await state.clear()

        # Получаем имя игрока
        conn = await db_connect()
        try:
            # ✅ ИСПРАВЛЕНИЕ: Запрос имени через 'name' вместо 'username'
            row = await conn.fetchrow("SELECT name FROM users WHERE tg_id=$1", user_id_str)
            player_name = row['name'] if row and row['name'] else f"Игрок {user_id_str[:4]}"
        finally:
            await db_release(conn)

        # Отправляем предложение оппоненту
        stake_text = "🆓 Бесплатная игра" if stake_cents == 0 else f"💰 Ставка: ${stake_cents/100:.2f}"

        try:
            await bot.send_message(
                chat_id=int(opponent_id),
                text=f"🎮 {player_name} предлагает реванш!\n\n{stake_text}\n\nВыберите действие:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="✅ Принять ставку", callback_data=f"rematch_accept:{offer_id}")],
                    [InlineKeyboardButton(text="💰 Изменить ставку", callback_data=f"rematch_change:{offer_id}")],
                    [InlineKeyboardButton(text="❌ Отклонить", callback_data=f"rematch_decline:{offer_id}")]
                ])
            )
            await message.answer(f"✅ Предложение реванша отправлено!\n\n{stake_text}\n\nОжидайте ответа соперника...")
        except Exception as e:
            print(f"[Rematch] Ошибка отправки предложения: {e}")
            await message.answer("⚠️ Не удалось отправить предложение сопернику (возможно, он заблокировал бота).")
            from app.core.game_store import delete_rematch_offer
            await delete_rematch_offer(offer_id, user_id_str, opponent_id)

    except Exception as e:
        print(f"[Rematch] Ошибка process_rematch_stake: {e}")
        error_msg = str(e).replace("<", "&lt;").replace(">", "&gt;")
        await message.answer(f"❌ Произошла ошибка: {error_msg}")
        await state.clear()

@router.callback_query(F.data.startswith("rematch_change:"), FSMStates.rematch_counter_enter_stake)
async def handle_rematch_counter_button(callback: types.CallbackQuery, state: FSMContext):
    """Обработчик кнопок выбора контр-ставки"""
    try:
        await callback.answer()
    except:
        pass  # Игнорируем ошибку таймаута callback

    stake_cents = int(callback.data.split(":")[1])
    await process_rematch_counter(callback.from_user.id, stake_cents, state, callback.message)

@router.message(FSMStates.rematch_counter_enter_stake)
async def handle_rematch_counter_text(message: types.Message, state: FSMContext):
    """Обработчик текстового ввода контр-ставки"""
    if message.text and message.text.startswith("/cancel"):
        await state.clear()
        await message.answer("❌ Изменение ставки отменено.")
        return

    try:
        stake_usd = float(message.text.replace("$", "").replace(",", "."))
        if stake_usd < 0:
            await message.answer("❌ Ставка не может быть отрицательной. Попробуйте снова:")
            return
        if stake_usd > 10000:
            await message.answer("❌ Максимальная ставка: $10,000. Попробуйте снова:")
            return

        stake_cents = int(stake_usd * 100)
        await process_rematch_counter(message.from_user.id, stake_cents, state, message)
    except ValueError:
        await message.answer("❌ Неверный формат. Введите число (например: 10 или 25.50):")

async def process_rematch_counter(user_id: int, stake_cents: int, state: FSMContext, message):
    """Обрабатывает контр-предложение ставки"""
    try:
        user_id_str = str(user_id)
        data = await state.get_data()
        offer_id = data.get("rematch_offer_id")

        from app.core.game_store import get_rematch_offer, update_rematch_offer
        offer = await get_rematch_offer(offer_id)

        if not offer:
            await message.answer("⏰ Предложение реванша истекло.")
            await state.clear()
            return

        # Проверяем баланс
        if stake_cents > 0:
            from app.core.wallet import get_balance
            balance, _ = await get_balance(user_id_str)
            if balance < stake_cents:
                await message.answer(
                    f"❌ Недостаточно средств.\n\n"
                    f"Ваш баланс: ${balance/100:.2f}\n"
                    f"Требуется: ${stake_cents/100:.2f}"
                )
                await state.clear()
                return

        # Обновляем предложение
        success = await update_rematch_offer(offer_id, stake_cents, user_id_str)
        if not success:
            await message.answer("❌ Не удалось обновить предложение.")
            await state.clear()
            return

        await state.clear()

        # Определяем кто создатель, кто оппонент
        creator_id = offer["creator_id"]
        opponent_id = offer["opponent_id"]
        other_id = creator_id if user_id_str == opponent_id else opponent_id

        # Получаем имя игрока
        conn = await db_connect()
        try:
            # ✅ ИСПРАВЛЕНИЕ: Запрос имени через 'name' вместо 'username'
            row = await conn.fetchrow("SELECT name FROM users WHERE tg_id=$1", user_id_str)
            player_name = row['name'] if row and row['name'] else f"Игрок {user_id_str[:4]}"
        finally:
            await db_release(conn)

        stake_text = "🆓 Бесплатная игра" if stake_cents == 0 else f"💰 Ставка: ${stake_cents/100:.2f}"

        try:
            # ✅ ИСПРАВЛЕНИЕ: Используем тот же offer_id для кнопок
            await bot.send_message(
                chat_id=int(other_id),
                text=f"🎮 {player_name} предложил новую ставку!\n\n{stake_text}\n\nВыберите действие:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="✅ Принять ставку", callback_data=f"rematch_accept:{offer_id}")],
                    [InlineKeyboardButton(text="💰 Изменить ставку", callback_data=f"rematch_change:{offer_id}")],
                    [InlineKeyboardButton(text="❌ Отклонить", callback_data=f"rematch_decline:{offer_id}")]
                ])
            )
            # ✅ ИСПРАВЛЕНИЕ: Обновляем сообщение с кнопками для отправителя тоже
            try:
                await message.edit_text(
                    f"✅ Контр-предложение отправлено!\n\n{stake_text}\n\nОжидайте ответа...",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text="❌ Отменить", callback_data=f"rematch_decline:{offer_id}")]
                    ])
                )
            except:
                await message.answer(f"✅ Контр-предложение отправлено!\n\n{stake_text}")

        except Exception as e:
            print(f"[Rematch] Ошибка отправки контр-предложения: {e}")
            await message.answer("⚠️ Не удалось отправить предложение сопернику.")

    except Exception as e:
        print(f"[Rematch] Ошибка process_rematch_counter: {e}")
        error_msg = str(e).replace("<", "&lt;").replace(">", "&gt;")
        await message.answer(f"❌ Произошла ошибка: {error_msg}")
        await state.clear()

@router.callback_query(F.data.startswith("rematch_decline:"))
async def handle_rematch_decline(callback: types.CallbackQuery):
    """✅ ОБНОВЛЕНО: Обработчик кнопки 'Отклонить реванш' с новой Redis структурой"""
    await callback.answer()

    offer_id = callback.data.split(":", 1)[1]
    user_id_str = str(callback.from_user.id)

    from app.core.game_store import get_rematch_offer, delete_rematch_offer

    try:
        offer = await get_rematch_offer(offer_id)
        if not offer:
            await callback.message.edit_text("⏰ Предложение реванша истекло или уже обработано.")
            return

        creator_id = offer["creator_id"]
        opponent_id = offer["opponent_id"]

        # Проверяем что пользователь участник предложения
        if user_id_str not in [creator_id, opponent_id]:
            await callback.message.edit_text("⚠️ Это предложение не для вас.")
            return

        other_id = creator_id if user_id_str == opponent_id else opponent_id

        # Уведомляем другого игрока
        try:
            conn = await db_connect()
            try:
                # ✅ ИСПРАВЛЕНИЕ: Запрос имени через 'name' вместо 'username'
                row = await conn.fetchrow("SELECT name FROM users WHERE tg_id=$1", user_id_str)
                player_name = row['name'] if row and row['name'] else f"Игрок {user_id_str[:4]}"
            finally:
                await db_release(conn)

            await bot.send_message(
                chat_id=int(other_id),
                text=f"❌ {player_name} отклонил предложение реванша."
            )
        except Exception as e:
            print(f"[Rematch] Ошибка отправки уведомления: {e}")

        # Обновляем сообщение
        await callback.message.edit_text("❌ Вы отклонили реванш.")

        # Удаляем предложение
        await delete_rematch_offer(offer_id, creator_id, opponent_id)

        print(f"[Rematch] Предложение отклонено: {offer_id}")

    except Exception as e:
        print(f"[Rematch Decline] Ошибка: {e}")
        await callback.message.edit_text(f"❌ Ошибка: {e}")

# --- Match Confirmation Handlers ---

@router.callback_query(F.data.startswith("match_confirm_"))
async def handle_match_confirm(callback: types.CallbackQuery):
    """Обработчик подтверждения участия в матче"""
    await callback.answer()

    match_id = callback.data.split("match_confirm_")[1]
    user_id = str(callback.from_user.id)

    from app.instances import redis as redis_client
    match_confirm_key = f"match_confirm:{match_id}"

    # Получаем данные подтверждения
    confirm_data_str = await redis_client.get(match_confirm_key)
    if not confirm_data_str:
        await callback.message.edit_text("⏰ Время на подтверждение истекло. Матч отменен.")
        return

    confirm_data = json.loads(confirm_data_str)
    white_id = confirm_data["white_id"]
    black_id = confirm_data["black_id"]

    # Определяем цвет игрока
    if user_id == white_id:
        confirm_data["white_confirmed"] = True
        color_text = "Белые"
    elif user_id == black_id:
        confirm_data["black_confirmed"] = True
        color_text = "Чёрные"
    else:
        await callback.message.edit_text("❌ Это не ваш матч")
        return

    # Сохраняем обновленные данные
    await redis_client.setex(match_confirm_key, 300, json.dumps(confirm_data))

    # Обновляем сообщение игрока
    await callback.message.edit_text(
        f"✅ Вы подтвердили участие ({color_text})\n\n"
        f"⏳ Ожидаем подтверждения соперника...",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="❌ Отменить", callback_data=f"match_decline_{match_id}")
        ]])
    )

    # Проверяем, подтвердили ли оба игрока
    if confirm_data["white_confirmed"] and confirm_data["black_confirmed"]:
        # ✅ ОБА ПОДТВЕРДИЛИ - НАЧИНАЕМ ИГРУ
        white_token = confirm_data["white_token"]
        black_token = confirm_data["black_token"]

        white_link = game_link(match_id, white_token)
        black_link = game_link(match_id, black_token)

        # Отправляем ссылки на игру
        kb_white = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="♟ Играть Белыми", url=white_link)
        ]])
        kb_black = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="♟ Играть Чёрными", url=black_link)
        ]])

        try:
            await bot.send_message(
                int(white_id),
                f"✅ <b>Оба игрока подтвердили участие!</b>\n\n"
                f"🎮 Игра началась. Удачи!",
                reply_markup=kb_white
            )
        except Exception as e:
            print(f"[Match Confirm] Ошибка отправки белым: {e}")

        try:
            await bot.send_message(
                int(black_id),
                f"✅ <b>Оба игрока подтвердили участие!</b>\n\n"
                f"🎮 Игра началась. Удачи!",
                reply_markup=kb_black
            )
        except Exception as e:
            print(f"[Match Confirm] Ошибка отправки черным: {e}")

        # Удаляем данные подтверждения
        await redis_client.delete(match_confirm_key)

        print(f"[Match Confirm] Матч {match_id} подтвержден обоими игроками")

@router.callback_query(F.data.startswith("match_decline_"))
async def handle_match_decline(callback: types.CallbackQuery):
    """Обработчик отклонения матча"""
    await callback.answer()

    match_id = callback.data.split("match_decline_")[1]
    user_id = str(callback.from_user.id)

    from app.instances import redis as redis_client
    match_confirm_key = f"match_confirm:{match_id}"

    # Получаем данные подтверждения
    confirm_data_str = await redis_client.get(match_confirm_key)
    if not confirm_data_str:
        await callback.message.edit_text("⏰ Матч уже отменен или завершен.")
        return

    confirm_data = json.loads(confirm_data_str)
    white_id = confirm_data["white_id"]
    black_id = confirm_data["black_id"]
    stake_cents = confirm_data["stake_cents"]

    # Определяем, кто отклонил
    if user_id == white_id:
        decliner_name = callback.from_user.full_name
        opponent_id = black_id
    elif user_id == black_id:
        decliner_name = callback.from_user.full_name
        opponent_id = white_id
    else:
        await callback.message.edit_text("❌ Это не ваш матч")
        return

    # ✅ ОТМЕНЯЕМ МАТЧ
    # 1. Возвращаем деньги обоим игрокам
    if stake_cents > 0:
        from app.core.wallet import wallet_unlock
        try:
            # Разблокируем ставки (если они были заблокированы)
            conn = await db_connect()
            try:
                # Проверяем, были ли заблокированы ставки
                locks = await conn.fetch(
                    "SELECT tg_id FROM wallet_tx WHERE match_id=$1 AND kind='stake_lock' AND status='completed'",
                    match_id
                )
                for lock in locks:
                    await wallet_unlock(lock['tg_id'], stake_cents, match_id, "match_declined")
            finally:
                await db_release(conn)
        except Exception as e:
            print(f"[Match Decline] Ошибка возврата ставок: {e}")

    # 2. Удаляем игру из БД
    conn = await db_connect()
    try:
        await conn.execute("DELETE FROM games WHERE match_id=$1", match_id)
    finally:
        await db_release(conn)

    # 3. Удаляем из Redis
    await redis_client.delete(match_confirm_key)
    from app.core.game_store import delete_game_state
    await delete_game_state(match_id)

    # 4. Уведомляем игроков
    await callback.message.edit_text(
        f"❌ <b>Матч отменен</b>\n\n"
        f"Вы отклонили участие в игре."
    )

    try:
        await bot.send_message(
            int(opponent_id),
            f"❌ <b>Матч отменен</b>\n\n"
            f"{decliner_name} отклонил участие в игре.\n"
            f"Ставки возвращены."
        )
    except Exception as e:
        print(f"[Match Decline] Ошибка уведомления оппонента: {e}")

    print(f"[Match Decline] Матч {match_id} отменен игроком {user_id}")

# --- Rematch Handlers ---

@router.callback_query(F.data.startswith("rematch_accept:"))
async def handle_rematch_accept_deprecated(callback: types.CallbackQuery, state: FSMContext):
    """УСТАРЕЛО: Реванш теперь только в игре"""
    await callback.answer("Используйте кнопку реванша в игре", show_alert=True)
    return

@router.callback_query(F.data.startswith("rematch_accept_old:"))
async def handle_rematch_accept(callback: types.CallbackQuery, state: FSMContext):
    """
    ✅ ОБНОВЛЕННЫЙ Обработчик кнопки 'Принять реванш'.
    Использует FSM-совместимую логику (get_rematch_offer)
    """
    await callback.answer()

    offer_id = callback.data.split(":", 1)[1]
    user_id_str = str(callback.from_user.id)

    from app.core.game_store import get_rematch_offer, delete_rematch_offer
    from app.handlers.web_handlers import ACTIVE_MATCHES_IN_MEMORY # Нам все еще нужен этот кэш
    from app.core.config import TIME_CONTROLS, DEFAULT_GAME_TIME_SECONDS, DEFAULT_INCREMENT_SECONDS

    try:
        # 1. Получаем предложение из Redis (правильным способом)
        offer = await get_rematch_offer(offer_id)
        if not offer:
            await callback.message.edit_text("⏰ Запрос на реванш истёк или уже обработан.")
            return

        creator_id = offer["creator_id"]
        opponent_id = offer["opponent_id"]
        old_match_id = offer["match_id"]
        stake_cents = int(offer["stake_cents"])

        # 2. Проверяем, что кнопку нажал оппонент
        if user_id_str != opponent_id:
            await callback.message.edit_text("⚠️ Этот запрос предназначен не вам.")
            return

        # 3. Проверяем баланс (если ставка > 0)
        if stake_cents > 0:
            bal_creator, _ = await get_balance(creator_id)
            bal_opponent, _ = await get_balance(opponent_id)

            if bal_creator < stake_cents:
                await callback.message.edit_text(f"❌ Не удалось начать: у создателя реванша недостаточно средств (${bal_creator/100:.2f}).")
                await bot.send_message(int(creator_id), f"❌ Реванш не начат: недостаточно средств (${bal_creator/100:.2f}) для ставки ${stake_cents/100:.2f}.")
                await delete_rematch_offer(offer_id, creator_id, opponent_id)
                return

            if bal_opponent < stake_cents:
                await callback.message.edit_text(f"❌ Не удалось начать: у вас недостаточно средств (${bal_opponent/100:.2f}) для ставки ${stake_cents/100:.2f}.")
                await delete_rematch_offer(offer_id, creator_id, opponent_id)
                return

        # 4. Получаем настройки старой игры (контроль времени)
        conn = await db_connect()
        try:
            old_game = await conn.fetchrow("SELECT base_sec, inc_sec FROM games WHERE match_id=$1", old_match_id)
            if not old_game:
                await callback.message.edit_text("❌ Не найдена информация о предыдущей игре.")
                return

            base_sec = int(old_game['base_sec'] or 300)
            inc_sec = int(old_game['inc_sec'] or 0)
        finally:
            await db_release(conn)

        # 5. Создаём новую игру
        new_match_id = uuid.uuid4().hex[:8]

        # Меняем цвета местами
        new_white_tg = opponent_id # Тот кто принял, играет белыми
        new_black_tg = creator_id # Тот кто предложил, играет черными
        new_white_tg_norm = normalize_tg_id(new_white_tg)
        new_black_tg_norm = normalize_tg_id(new_black_tg)

        white_token = uuid.uuid4().hex
        black_token = uuid.uuid4().hex

        # Сохраняем в БД
        conn = await db_connect()
        try:
            await conn.execute(
                """INSERT INTO games
                   (match_id, white_tg_id, black_tg_id, fen, base_sec, inc_sec,
                    stake_cents, ts_start, white_token, black_token)
                   VALUES ($1, $2, $3, $4, $5, $6, $7, NOW(), $8, $9)""",
                new_match_id, new_white_tg_norm, new_black_tg_norm,
                "startpos",
                base_sec, inc_sec, stake_cents,
                white_token, black_token
            )
        finally:
            await db_release(conn)

        # Создаём Match объект и добавляем в память
        new_match = Match(mid=new_match_id, base_sec=base_sec, inc_sec=inc_sec)
        new_match.white_tg = new_white_tg_norm
        new_match.black_tg = new_black_tg_norm
        ACTIVE_MATCHES_IN_MEMORY[new_match_id] = new_match

        # 6. Отправляем уведомления
        white_link = game_link(new_match_id, white_token)
        black_link = game_link(new_match_id, black_token)
        stake_text = f"💰 Ставка: ${stake_cents/100:.2f}" if stake_cents > 0 else "🆓 Бесплатная игра"

        try:
            # Сообщение тому, кто принял (белые)
            await bot.send_message(
                chat_id=int(new_white_tg),
                text=f"✅ Реванш принят! Вы играете БЕЛЫМИ.\n\n{stake_text}\n🔗 Ссылка на игру:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🎮 Играть", url=white_link)]
                ])
            )
        except Exception as e:
            print(f"[Rematch] Ошибка отправки сообщения белым: {e}")

        try:
            # Сообщение тому, кто предложил (черные)
            await bot.send_message(
                chat_id=int(new_black_tg),
                text=f"✅ Реванш принят! Вы играете ЧЁРНЫМИ.\n\n{stake_text}\n🔗 Ссылка на игру:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🎮 Играть", url=black_link)]
                ])
            )
        except Exception as e:
            print(f"[Rematch] Ошибка отправки сообщения чёрным: {e}")

        # Обновляем сообщение с кнопками
        await callback.message.edit_text("✅ Вы приняли реванш! Игра создана.")

        # 7. Удаляем предложение из Redis
        await delete_rematch_offer(offer_id, creator_id, opponent_id)

        print(f"[Rematch] Реванш (FSM) создан: {new_match_id} (W:{new_white_tg}, B:{new_black_tg}), Ставка: {stake_cents}")

    except Exception as e:
        print(f"[Rematch Accept] Ошибка: {e}")
        await callback.message.edit_text(f"❌ Ошибка при создании реванша: {e}")
        # На всякий случай чистим предложение, если оно еще существует
        await delete_rematch_offer(offer_id)



@router.callback_query(F.data == "cancel_rematch")
async def handle_cancel_rematch(callback: types.CallbackQuery, state: FSMContext):
    """Отмена создания реванша"""
    try:
        await callback.answer()
    except:
        pass  # Игнорируем ошибку таймаута callback
    await state.clear()
    try:
        await callback.message.edit_text("❌ Создание реванша отменено.")
    except:
        await callback.message.answer("❌ Создание реванша отменено.")

@router.callback_query(F.data.startswith("rematch_stake:"), FSMStates.rematch_offer_enter_stake)
async def handle_rematch_stake_button(callback: types.CallbackQuery, state: FSMContext):
    """Обработчик кнопок выбора ставки для реванша"""
    try:
        await callback.answer()
    except:
        pass  # Игнорируем ошибку таймаута callback

    stake_cents = int(callback.data.split(":")[1])
    await process_rematch_stake(callback.from_user.id, stake_cents, state, callback.message)

@router.message(FSMStates.rematch_offer_enter_stake)
async def handle_rematch_stake_text(message: types.Message, state: FSMContext):
    """Обработчик текстового ввода ставки для реванша"""
    if message.text and message.text.startswith("/cancel"):
        await state.clear()
        await message.answer("❌ Создание реванша отменено.")
        return

    try:
        stake_usd = float(message.text.replace("$", "").replace(",", "."))
        if stake_usd < 0:
            await message.answer("❌ Ставка не может быть отрицательной. Попробуйте снова:")
            return
        if stake_usd > 10000:
            await message.answer("❌ Максимальная ставка: $10,000. Попробуйте снова:")
            return

        stake_cents = int(stake_usd * 100)
        await process_rematch_stake(message.from_user.id, stake_cents, state, message)
    except ValueError:
        await message.answer("❌ Неверный формат. Введите число (например: 10 или 25.50):")

async def process_rematch_stake(user_id: int, stake_cents: int, state: FSMContext, message):
    """Обрабатывает выбранную ставку и создает предложение реванша"""
    try:
        user_id_str = str(user_id)
        data = await state.get_data()
        opponent_id = data.get("rematch_opponent_id")
        match_id = data.get("rematch_match_id")

        if not opponent_id or not match_id:
            await message.answer("❌ Ошибка: данные реванша не найдены.")
            await state.clear()
            return

        # Проверяем баланс игрока
        if stake_cents > 0:
            from app.core.wallet import get_balance
            balance, _ = await get_balance(user_id_str)
            if balance < stake_cents:
                await message.answer(
                    f"❌ Недостаточно средств.\n\n"
                    f"Ваш баланс: ${balance/100:.2f}\n"
                    f"Требуется: ${stake_cents/100:.2f}"
                )
                await state.clear()
                return

        # Создаем предложение реванша
        import uuid
        offer_id = uuid.uuid4().hex[:12]

        from app.core.game_store import create_rematch_offer
        success = await create_rematch_offer(
            offer_id=offer_id,
            match_id=match_id,
            creator_id=user_id_str,
            opponent_id=opponent_id,
            stake_cents=stake_cents
        )

        if not success:
            await message.answer("❌ Не удалось создать предложение реванша. Попробуйте позже.")
            await state.clear()
            return

        await state.clear()

        # Получаем имя игрока
        conn = await db_connect()
        try:
            # ✅ ИСПРАВЛЕНИЕ: Запрос имени через 'name' вместо 'username'
            row = await conn.fetchrow("SELECT name FROM users WHERE tg_id=$1", user_id_str)
            player_name = row['name'] if row and row['name'] else f"Игрок {user_id_str[:4]}"
        finally:
            await db_release(conn)

        # Отправляем предложение оппоненту
        stake_text = "🆓 Бесплатная игра" if stake_cents == 0 else f"💰 Ставка: ${stake_cents/100:.2f}"

        try:
            await bot.send_message(
                chat_id=int(opponent_id),
                text=f"🎮 {player_name} предлагает реванш!\n\n{stake_text}\n\nВыберите действие:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="✅ Принять ставку", callback_data=f"rematch_accept:{offer_id}")],
                    [InlineKeyboardButton(text="💰 Изменить ставку", callback_data=f"rematch_change:{offer_id}")],
                    [InlineKeyboardButton(text="❌ Отклонить", callback_data=f"rematch_decline:{offer_id}")]
                ])
            )
            await message.answer(f"✅ Предложение реванша отправлено!\n\n{stake_text}\n\nОжидайте ответа соперника...")
        except Exception as e:
            print(f"[Rematch] Ошибка отправки предложения: {e}")
            await message.answer("⚠️ Не удалось отправить предложение сопернику (возможно, он заблокировал бота).")
            from app.core.game_store import delete_rematch_offer
            await delete_rematch_offer(offer_id, user_id_str, opponent_id)

    except Exception as e:
        print(f"[Rematch] Ошибка process_rematch_stake: {e}")
        error_msg = str(e).replace("<", "&lt;").replace(">", "&gt;")
        await message.answer(f"❌ Произошла ошибка: {error_msg}")
        await state.clear()

@router.callback_query(F.data.startswith("rematch_change:"), FSMStates.rematch_counter_enter_stake)
async def handle_rematch_counter_button(callback: types.CallbackQuery, state: FSMContext):
    """Обработчик кнопок выбора контр-ставки"""
    try:
        await callback.answer()
    except:
        pass  # Игнорируем ошибку таймаута callback

    stake_cents = int(callback.data.split(":")[1])
    await process_rematch_counter(callback.from_user.id, stake_cents, state, callback.message)

@router.message(FSMStates.rematch_counter_enter_stake)
async def handle_rematch_counter_text(message: types.Message, state: FSMContext):
    """Обработчик текстового ввода контр-ставки"""
    if message.text and message.text.startswith("/cancel"):
        await state.clear()
        await message.answer("❌ Изменение ставки отменено.")
        return

    try:
        stake_usd = float(message.text.replace("$", "").replace(",", "."))
        if stake_usd < 0:
            await message.answer("❌ Ставка не может быть отрицательной. Попробуйте снова:")
            return
        if stake_usd > 10000:
            await message.answer("❌ Максимальная ставка: $10,000. Попробуйте снова:")
            return

        stake_cents = int(stake_usd * 100)
        await process_rematch_counter(message.from_user.id, stake_cents, state, message)
    except ValueError:
        await message.answer("❌ Неверный формат. Введите число (например: 10 или 25.50):")

async def process_rematch_counter(user_id: int, stake_cents: int, state: FSMContext, message):
    """Обрабатывает кон_counter(user_id_str, stake_cents, user_id_str, "match_declined")
            )
        except Exception as e:
            print(f"[Match Decline] Ошибка возврата ставок: {e}")

    # 2. Удаляем игру из БД
    conn = await db_connect()
    try:
        await conn.execute("DELETE FROM games WHERE match_id=$1", match_id)
    finally:
        await db_release(conn)

    # 3. Удаляем из Redis
    await redis_client.delete(match_confirm_key)
    from app.core.game_store import delete_game_state
    await delete_game_state(match_id)

    # 4. Уведомляем игроков
    await callback.message.edit_text(
        f"❌ <b>Матч отменен</b>\n\n"
        f"Вы отклонили участие в игре."
    )

    try:
        await bot.send_message(
            int(opponent_id),
            f"❌ <b>Матч отменен</b>\n\n"
            f"{decliner_name} отклонил участие в игре.\n"
            f"Ставки возвращены."
        )
    except Exception as e:
        print(f"[Match Decline] Ошибка уведомления оппонента: {e}")

    print(f"[Match Decline] Матч {match_id} отменен игроком {user_id}")

# --- Rematch Handlers ---

@router.callback_query(F.data.startswith("rematch_accept:"))
async def handle_rematch_accept_deprecated(callback: types.CallbackQuery, state: FSMContext):
    """УСТАРЕЛО: Реванш теперь только в игре"""
    await callback.answer("Используйте кнопку реванша в игре", show_alert=True)
    return

@router.callback_query(F.data.startswith("rematch_accept_old:"))
async def handle_rematch_accept(callback: types.CallbackQuery, state: FSMContext):
    """
    ✅ ОБНОВЛЕННЫЙ Обработчик кнопки 'Принять реванш'.
    Использует FSM-совместимую логику (get_rematch_offer)
    """
    await callback.answer()

    offer_id = callback.data.split(":", 1)[1]
    user_id_str = str(callback.from_user.id)

    from app.core.game_store import get_rematch_offer, delete_rematch_offer
    from app.handlers.web_handlers import ACTIVE_MATCHES_IN_MEMORY # Нам все еще нужен этот кэш
    from app.core.config import TIME_CONTROLS, DEFAULT_GAME_TIME_SECONDS, DEFAULT_INCREMENT_SECONDS

    try:
        # 1. Получаем предложение из Redis (правильным способом)
        offer = await get_rematch_offer(offer_id)
        if not offer:
            await callback.message.edit_text("⏰ Запрос на реванш истёк или уже обработан.")
            return

        creator_id = offer["creator_id"]
        opponent_id = offer["opponent_id"]
        old_match_id = offer["match_id"]
        stake_cents = int(offer["stake_cents"])

        # 2. Проверяем, что кнопку нажал оппонент
        if user_id_str != opponent_id:
            await callback.message.edit_text("⚠️ Этот запрос предназначен не вам.")
            return

        # 3. Проверяем баланс (если ставка > 0)
        if stake_cents > 0:
            bal_creator, _ = await get_balance(creator_id)
            bal_opponent, _ = await get_balance(opponent_id)

            if bal_creator < stake_cents:
                await callback.message.edit_text(f"❌ Не удалось начать: у создателя реванша недостаточно средств (${bal_creator/100:.2f}).")
                await bot.send_message(int(creator_id), f"❌ Реванш не начат: недостаточно средств (${bal_creator/100:.2f}) для ставки ${stake_cents/100:.2f}.")
                await delete_rematch_offer(offer_id, creator_id, opponent_id)
                return

            if bal_opponent < stake_cents:
                await callback.message.edit_text(f"❌ Не удалось начать: у вас недостаточно средств (${bal_opponent/100:.2f}) для ставки ${stake_cents/100:.2f}.")
                await delete_rematch_offer(offer_id, creator_id, opponent_id)
                return

        # 4. Получаем настройки старой игры (контроль времени)
        conn = await db_connect()
        try:
            old_game = await conn.fetchrow("SELECT base_sec, inc_sec FROM games WHERE match_id=$1", old_match_id)
            if not old_game:
                await callback.message.edit_text("❌ Не найдена информация о предыдущей игре.")
                return

            base_sec = int(old_game['base_sec'] or 300)
            inc_sec = int(old_game['inc_sec'] or 0)
        finally:
            await db_release(conn)

        # 5. Создаём новую игру
        new_match_id = uuid.uuid4().hex[:8]

        # Меняем цвета местами
        new_white_tg = opponent_id # Тот кто принял, играет белыми
        new_black_tg = creator_id # Тот кто предложил, играет черными
        new_white_tg_norm = normalize_tg_id(new_white_tg)
        new_black_tg_norm = normalize_tg_id(new_black_tg)

        white_token = uuid.uuid4().hex
        black_token = uuid.uuid4().hex

        # Сохраняем в БД
        conn = await db_connect()
        try:
            await conn.execute(
                """INSERT INTO games
                   (match_id, white_tg_id, black_tg_id, fen, base_sec, inc_sec,
                    stake_cents, ts_start, white_token, black_token)
                   VALUES ($1, $2, $3, $4, $5, $6, $7, NOW(), $8, $9)""",
                new_match_id, new_white_tg_norm, new_black_tg_norm,
                "startpos",
                base_sec, inc_sec, stake_cents,
                white_token, black_token
            )
        finally:
            await db_release(conn)

        # Создаём Match объект и добавляем в память
        new_match = Match(mid=new_match_id, base_sec=base_sec, inc_sec=inc_sec)
        new_match.white_tg = new_white_tg_norm
        new_match.black_tg = new_black_tg_norm
        ACTIVE_MATCHES_IN_MEMORY[new_match_id] = new_match

        # 6. Отправляем уведомления
        white_link = game_link(new_match_id, white_token)
        black_link = game_link(new_match_id, black_token)
        stake_text = f"💰 Ставка: ${stake_cents/100:.2f}" if stake_cents > 0 else "🆓 Бесплатная игра"

        try:
            # Сообщение тому, кто принял (белые)
            await bot.send_message(
                chat_id=int(new_white_tg),
                text=f"✅ Реванш принят! Вы играете БЕЛЫМИ.\n\n{stake_text}\n🔗 Ссылка на игру:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🎮 Играть", url=white_link)]
                ])
            )
        except Exception as e:
            print(f"[Rematch] Ошибка отправки сообщения белым: {e}")

        try:
            # Сообщение тому, кто предложил (черные)
            await bot.send_message(
                chat_id=int(new_black_tg),
                text=f"✅ Реванш принят! Вы играете ЧЁРНЫМИ.\n\n{stake_text}\n🔗 Ссылка на игру:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🎮 Играть", url=black_link)]
                ])
            )
        except Exception as e:
            print(f"[Rematch] Ошибка отправки сообщения чёрным: {e}")

        # Обновляем сообщение с кнопками
        await callback.message.edit_text("✅ Вы приняли реванш! Игра создана.")

        # 7. Удаляем предложение из Redis
        await delete_rematch_offer(offer_id, creator_id, opponent_id)

        print(f"[Rematch] Реванш (FSM) создан: {new_match_id} (W:{new_white_tg}, B:{new_black_tg}), Ставка: {stake_cents}")

    except Exception as e:
        print(f"[Rematch Accept] Ошибка: {e}")
        await callback.message.edit_text(f"❌ Ошибка при создании реванша: {e}")
        # На всякий случай чистим предложение, если оно еще существует
        await delete_rematch_offer(offer_id)



@router.callback_query(F.data == "cancel_rematch")
async def handle_cancel_rematch(callback: types.CallbackQuery, state: FSMContext):
    """Отмена создания реванша"""
    try:
        await callback.answer()
    except:
        pass  # Игнорируем ошибку таймаута callback
    await state.clear()
    try:
        await callback.message.edit_text("❌ Создание реванша отменено.")
    except:
        await callback.message.answer("❌ Создание реванша отменено.")

@router.callback_query(F.data.startswith("rematch_stake:"), FSMStates.rematch_offer_enter_stake)
async def handle_rematch_stake_button(callback: types.CallbackQuery, state: FSMContext):
    """Обработчик кнопок выбора ставки для реванша"""
    try:
        await callback.answer()
    except:
        pass  # Игнорируем ошибку таймаута callback

    stake_cents = int(callback.data.split(":")[1])
    await process_rematch_stake(callback.from_user.id, stake_cents, state, callback.message)

@router.message(FSMStates.rematch_offer_enter_stake)
async def handle_rematch_stake_text(message: types.Message, state: FSMContext):
    """Обработчик текстового ввода ставки для реванша"""
    if message.text and message.text.startswith("/cancel"):
        await state.clear()
        await message.answer("❌ Создание реванша отменено.")
        return

    try:
        stake_usd = float(message.text.replace("$", "").replace(",", "."))
        if stake_usd < 0:
            await message.answer("❌ Ставка не может быть отрицательной. Попробуйте снова:")
            return
        if stake_usd > 10000:
            await message.answer("❌ Максимальная ставка: $10,000. Попробуйте снова:")
            return

        stake_cents = int(stake_usd * 100)
        await process_rematch_stake(message.from_user.id, stake_cents, state, message)
    except ValueError:
        await message.answer("❌ Неверный формат. Введите число (например: 10 или 25.50):")

async def process_rematch_stake(user_id: int, stake_cents: int, state: FSMContext, message):
    """Обрабатывает выбранную ставку и создает предложение реванша"""
    try:
        user_id_str = str(user_id)
        data = await state.get_data()
        opponent_id = data.get("rematch_opponent_id")
        match_id = data.get("rematch_match_id")

        if not opponent_id or not match_id:
            await message.answer("❌ Ошибка: данные реванша не найдены.")
            await state.clear()
            return

        # Проверяем баланс игрока
        if stake_cents > 0:
            from app.core.wallet import get_balance
            balance, _ = await get_balance(user_id_str)
            if balance < stake_cents:
                await message.answer(
                    f"❌ Недостаточно средств.\n\n"
                    f"Ваш баланс: ${balance/100:.2f}\n"
                    f"Требуется: ${stake_cents/100:.2f}"
                )
                await state.clear()
                return

        # Создаем предложение реванша
        import uuid
        offer_id = uuid.uuid4().hex[:12]

        from app.core.game_store import create_rematch_offer
        success = await create_rematch_offer(
            offer_id=offer_id,
            match_id=match_id,
            creator_id=user_id_str,
            opponent_id=opponent_id,
            stake_cents=stake_cents
        )

        if not success:
            await message.answer("❌ Не удалось создать предложение реванша. Попробуйте позже.")
            await state.clear()
            return

        await state.clear()

        # Получаем имя игрока
        conn = await db_connect()
        try:
            # ✅ ИСПРАВЛЕНИЕ: Запрос имени через 'name' вместо 'username'
            row = await conn.fetchrow("SELECT name FROM users WHERE tg_id=$1", user_id_str)
            player_name = row['name'] if row and row['name'] else f"Игрок {user_id_str[:4]}"
        finally:
            await db_release(conn)

        # Отправляем предложение оппоненту
        stake_text = "🆓 Бесплатная игра" if stake_cents == 0 else f"💰 Ставка: ${stake_cents/100:.2f}"

        try:
            await bot.send_message(
                chat_id=int(opponent_id),
                text=f"🎮 {player_name} предлагает реванш!\n\n{stake_text}\n\nВыберите действие:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="✅ Принять ставку", callback_data=f"rematch_accept:{offer_id}")],
                    [InlineKeyboardButton(text="💰 Изменить ставку", callback_data=f"rematch_change:{offer_id}")],
                    [InlineKeyboardButton(text="❌ Отклонить", callback_data=f"rematch_decline:{offer_id}")]
                ])
            )
            await message.answer(f"✅ Предложение реванша отправлено!\n\n{stake_text}\n\nОжидайте ответа соперника...")
        except Exception as e:
            print(f"[Rematch] Ошибка отправки предложения: {e}")
            await message.answer("⚠️ Не удалось отправить предложение сопернику (возможно, он заблокировал бота).")
            from app.core.game_store import delete_rematch_offer
            await delete_rematch_offer(offer_id, user_id_str, opponent_id)

    except Exception as e:
        print(f"[Rematch] Ошибка process_rematch_stake: {e}")
        error_msg = str(e).replace("<", "&lt;").replace(">", "&gt;")
        await message.answer(f"❌ Произошла ошибка: {error_msg}")
        await state.clear()

@router.callback_query(F.data.startswith("rematch_change:"), FSMStates.rematch_counter_enter_stake)
async def handle_rematch_counter_button(callback: types.CallbackQuery, state: FSMContext):
    """Обработчик кнопок выбора контр-ставки"""
    try:
        await callback.answer()
    except:
        pass  # Игнорируем ошибку таймаута callback

    stake_cents = int(callback.data.split(":")[1])
    await process_rematch_counter(callback.from_user.id, stake_cents, state, callback.message)

@router.message(FSMStates.rematch_counter_enter_stake)
async def handle_rematch_counter_text(message: types.Message, state: FSMContext):
    """Обработчик текстового ввода контр-ставки"""
    if message.text and message.text.startswith("/cancel"):
        await state.clear()
        await message.answer("❌ Изменение ставки отменено.")
        return

    try:
        stake_usd = float(message.text.replace("$", "").replace(",", "."))
        if stake_usd < 0:
            await message.answer("❌ Ставка не может быть отрицательной. Попробуйте снова:")
            return
        if stake_usd > 10000:
            await message.answer("❌ Максимальная ставка: $10,000. Попробуйте снова:")
            return

        stake_cents = int(stake_usd * 100)
        await process_rematch_counter(message.from_user.id, stake_cents, state, message)
    except ValueError:
        await message.answer("❌ Неверный формат. Введите число (например: 10 или 25.50):")

async def process_rematch_counter(user_id: int, stake_cents: int, state: FSMContext, message):
    """Обрабатывает контр-предложение ставки"""
    try:
        user_id_str = str(user_id)
        data = await state.get_data()
        offer_id = data.get("rematch_offer_id")

        from app.core.game_store import get_rematch_offer, update_rematch_offer
        offer = await get_rematch_offer(offer_id)

        if not offer:
            await message.answer("⏰ Предложение реванша истекло.")
            await state.clear()
            return

        # Проверяем баланс
        if stake_cents > 0:
            from app.core.wallet import get_balance
            balance, _ = await get_balance(user_id_str)
            if balance < stake_cents:
                await message.answer(
                    f"❌ Недостаточно средств.\n\n"
                    f"Ваш баланс: ${balance/100:.2f}\n"
                    f"Требуется: ${stake_cents/100:.2f}"
                )
                await state.clear()
                return

        # Обновляем предложение
        success = await update_rematch_offer(offer_id, stake_cents, user_id_str)
        if not success:
            await message.answer("❌ Не удалось обновить предложение.")
            await state.clear()
            return

        await state.clear()

        # Определяем кто создатель, кто оппонент
        creator_id = offer["creator_id"]
        opponent_id = offer["opponent_id"]
        other_id = creator_id if user_id_str == opponent_id else opponent_id

        # Получаем имя игрока
        conn = await db_connect()
        try:
            # ✅ ИСПРАВЛЕНИЕ: Запрос имени через 'name' вместо 'username'
            row = await conn.fetchrow("SELECT name FROM users WHERE tg_id=$1", user_id_str)
            player_name = row['name'] if row and row['name'] else f"Игрок {user_id_str[:4]}"
        finally:
            await db_release(conn)

        stake_text = "🆓 Бесплатная игра" if stake_cents == 0 else f"💰 Ставка: ${stake_cents/100:.2f}"

        try:
            # ✅ ИСПРАВЛЕНИЕ: Используем тот же offer_id для кнопок
            await bot.send_message(
                chat_id=int(other_id),
                text=f"🎮 {player_name} предложил новую ставку!\n\n{stake_text}\n\nВыберите действие:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="✅ Принять ставку", callback_data=f"rematch_accept:{offer_id}")],
                    [InlineKeyboardButton(text="💰 Изменить ставку", callback_data=f"rematch_change:{offer_id}")],
                    [InlineKeyboardButton(text="❌ Отклонить", callback_data=f"rematch_decline:{offer_id}")]
                ])
            )
            # ✅ ИСПРАВЛЕНИЕ: Обновляем сообщение с кнопками для отправителя тоже
            try:
                await message.edit_text(
                    f"✅ Контр-предложение отправлено!\n\n{stake_text}\n\nОжидайте ответа...",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text="❌ Отменить", callback_data=f"rematch_decline:{offer_id}")]
                    ])
                )
            except:
                await message.answer(f"✅ Контр-предложение отправлено!\n\n{stake_text}")

        except Exception as e:
            print(f"[Rematch] Ошибка отправки контр-предложения: {e}")
            await message.answer("⚠️ Не удалось отправить предложение сопернику.")

    except Exception as e:
        print(f"[Rematch] Ошибка process_rematch_counter: {e}")
        error_msg = str(e).replace("<", "&lt;").replace(">", "&gt;")
        await message.answer(f"❌ Произошла ошибка: {error_msg}")
        await state.clear()

@router.callback_query(F.data.startswith("rematch_decline:"))
async def handle_rematch_decline(callback: types.CallbackQuery):
    """✅ ОБНОВЛЕНО: Обработчик кнопки 'Отклонить реванш' с новой Redis структурой"""
    await callback.answer()

    offer_id = callback.data.split(":", 1)[1]
    user_id_str = str(callback.from_user.id)

    from app.core.game_store import get_rematch_offer, delete_rematch_offer

    try:
        offer = await get_rematch_offer(offer_id)
        if not offer:
            await callback.message.edit_text("⏰ Предложение реванша истекло или уже обработано.")
            return

        creator_id = offer["creator_id"]
        opponent_id = offer["opponent_id"]

        # Проверяем что пользователь участник предложения
        if user_id_str not in [creator_id, opponent_id]:
            await callback.message.edit_text("⚠️ Это предложение не для вас.")
            return

        other_id = creator_id if user_id_str == opponent_id else opponent_id

        # Уведомляем другого игрока
        try:
            conn = await db_connect()
            try:
                # ✅ ИСПРАВЛЕНИЕ: Запрос имени через 'name' вместо 'username'
                row = await conn.fetchrow("SELECT name FROM users WHERE tg_id=$1", user_id_str)
                player_name = row['name'] if row and row['name'] else f"Игрок {user_id_str[:4]}"
            finally:
                await db_release(conn)

            await bot.send_message(
                chat_id=int(other_id),
                text=f"❌ {player_name} отклонил предложение реванша."
            )
        except Exception as e:
            print(f"[Rematch] Ошибка отправки уведомления: {e}")

        # Обновляем сообщение
        await callback.message.edit_text("❌ Вы отклонили реванш.")

        # Удаляем предложение
        await delete_rematch_offer(offer_id, creator_id, opponent_id)

        print(f"[Rematch] Предложение отклонено: {offer_id}")

    except Exception as e:
        print(f"[Rematch Decline] Ошибка: {e}")
        await callback.message.edit_text(f"❌ Ошибка: {e}")

# --- Match Confirmation Handlers ---

@router.callback_query(F.data.startswith("match_confirm_"))
async def handle_match_confirm(callback: types.CallbackQuery):
    """Обработчик подтверждения участия в матче"""
    await callback.answer()

    match_id = callback.data.split("match_confirm_")[1]
    user_id = str(callback.from_user.id)

    from app.instances import redis as redis_client
    match_confirm_key = f"match_confirm:{match_id}"

    # Получаем данные подтверждения
    confirm_data_str = await redis_client.get(match_confirm_key)
    if not confirm_data_str:
        await callback.message.edit_text("⏰ Время на подтверждение истекло. Матч отменен.")
        return

    confirm_data = json.loads(confirm_data_str)
    white_id = confirm_data["white_id"]
    black_id = confirm_data["black_id"]

    # Определяем цвет игрока
    if user_id == white_id:
        confirm_data["white_confirmed"] = True
        color_text = "Белые"
    elif user_id == black_id:
        confirm_data["black_confirmed"] = True
        color_text = "Чёрные"
    else:
        await callback.message.edit_text("❌ Это не ваш матч")
        return

    # Сохраняем обновленные данные
    await redis_client.setex(match_confirm_key, 300, json.dumps(confirm_data))

    # Обновляем сообщение игрока
    await callback.message.edit_text(
        f"✅ Вы подтвердили участие ({color_text})\n\n"
        f"⏳ Ожидаем подтверждения соперника...",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="❌ Отменить", callback_data=f"match_decline_{match_id}")
        ]])
    )

    # Проверяем, подтвердили ли оба игрока
    if confirm_data["white_confirmed"] and confirm_data["black_confirmed"]:
        # ✅ ОБА ПОДТВЕРДИЛИ - НАЧИНАЕМ ИГРУ
        white_token = confirm_data["white_token"]
        black_token = confirm_data["black_token"]

        white_link = game_link(match_id, white_token)
        black_link = game_link(match_id, black_token)

        # Отправляем ссылки на игру
        kb_white = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="♟ Играть Белыми", url=white_link)
        ]])
        kb_black = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="♟ Играть Чёрными", url=black_link)
        ]])

        try:
            await bot.send_message(
                int(white_id),
                f"✅ <b>Оба игрока подтвердили участие!</b>\n\n"
                f"🎮 Игра началась. Удачи!",
                reply_markup=kb_white
            )
        except Exception as e:
            print(f"[Match Confirm] Ошибка отправки белым: {e}")

        try:
            await bot.send_message(
                int(black_id),
                f"✅ <b>Оба игрока подтвердили участие!</b>\n\n"
                f"🎮 Игра началась. Удачи!",
                reply_markup=kb_black
            )
        except Exception as e:
            print(f"[Match Confirm] Ошибка отправки черным: {e}")

        # Удаляем данные подтверждения
        await redis_client.delete(match_confirm_key)

        print(f"[Match Confirm] Матч {match_id} подтвержден обоими игроками")

@router.callback_query(F.data.startswith("match_decline_"))
async def handle_match_decline(callback: types.CallbackQuery):
    """Обработчик отклонения матча"""
    await callback.answer()

    match_id = callback.data.split("match_decline_")[1]
    user_id = str(callback.from_user.id)

    from app.instances import redis as redis_client
    match_confirm_key = f"match_confirm:{match_id}"

    # Получаем данные подтверждения
    confirm_data_str = await redis_client.get(match_confirm_key)
    if not confirm_data_str:
        await callback.message.edit_text("⏰ Матч уже отменен или завершен.")
        return

    confirm_data = json.loads(confirm_data_str)
    white_id = confirm_data["white_id"]
    black_id = confirm_data["black_id"]
    stake_cents = confirm_data["stake_cents"]

    # Определяем, кто отклонил
    if user_id == white_id:
        decliner_name = callback.from_user.full_name
        opponent_id = black_id
    elif user_id == black_id:
        decliner_name = callback.from_user.full_name
        opponent_id = white_id
    else:
        await callback.message.edit_text("❌ Это не ваш матч")
        return

    # ✅ ОТМЕНЯЕМ МАТЧ
    # 1. Возвращаем деньги обоим игрокам
    if stake_cents > 0:
        from app.core.wallet import wallet_unlock
        try:
            # Разблокируем ставки (если они были заблокированы)
            conn = await db_connect()
            try:
                # Проверяем, были ли заблокированы ставки
                locks = await conn.fetch(
                    "SELECT tg_id FROM wallet_tx WHERE match_id=$1 AND kind='stake_lock' AND status='completed'",
                    match_id
                )
                for lock in locks:
                    await wallet_unlock(lock['tg_id'], stake_cents, match_id, "match_declined")
            finally:
                await db_release(conn)
        except Exception as e:
            print(f"[Match Decline] Ошибка возврата ставок: {e}")

    # 2. Удаляем игру из БД
    conn = await db_connect()
    try:
        await conn.execute("DELETE FROM games WHERE match_id=$1", match_id)
    finally:
        await db_release(conn)

    # 3. Удаляем из Redis
    await redis_client.delete(match_confirm_key)
    from app.core.game_store import delete_game_state
    await delete_game_state(match_id)

    # 4. Уведомляем игроков
    await callback.message.edit_text(
        f"❌ <b>Матч отменен</b>\n\n"
        f"Вы отклонили участие в игре."
    )

    try:
        await bot.send_message(
            int(opponent_id),
            f"❌ <b>Матч отменен</b>\n\n"
            f"{decliner_name} отклонил участие в игре.\n"
            f"Ставки возвращены."
        )
    except Exception as e:
        print(f"[Match Decline] Ошибка уведомления оппонента: {e}")

    print(f"[Match Decline] Матч {match_id} отменен игроком {user_id}")