import datetime
import uuid
import random
import math
import json
import asyncio
import time  # Добавлен импорт time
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
from app.core import admin_ops
from app.game.logic import load_match_from_db

# --- FSM States (УДАЛЕНО - теперь в app.instances) ---

# --- Утилиты Бота ---

def game_link(mid: str, token: Optional[str] = None) -> str:
    """Генерирует веб-ссылку на игру."""
    base = f"{PUBLIC_BASE}/web/index.html?mid={mid}"
    if token: base += f"&token={token}"
    return base

# ❗️ ИЗМЕНЕНИЕ: Функция теперь принимает 'conn' (Connection) вместо 'cur' (Cursor)
# Исправлено: Принимает normalized tg_id (str или None)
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

BOT_DESCRIPTION = (
    "♟ Шахматы прямо в Telegram — без скачиваний и регистрации.\n\n"
    "⚔️ Рейтинговые партии: соперник вашего уровня за секунды\n"
    "🏆 Турниры с призовым фондом\n"
    "💰 Партии на ставки от $0.50 — выигрыш сразу на баланс\n"
    "🤖 Тренировка со Stockfish\n"
    "🤝 Вызов другу одной ссылкой\n\n"
    "🛡 Честная игра: каждую партию проверяет шахматный движок.\n\n"
    "Нажмите «Старт» — и через минуту вы за доской."
)
BOT_SHORT_DESCRIPTION = "Шахматы в Telegram: рейтинг ELO, турниры с призами, партии на ставки и тренировка со Stockfish."


async def welcome_text(user) -> str:
    """Приветствие после «Старт»: новичку — что умеет игра, вернувшемуся — его рейтинг и место."""
    from html import escape
    uid = str(user.id)
    name = escape(user.first_name or "друг")
    stats = None
    conn = await db_connect()
    try:
        stats = await conn.fetchrow(
            """SELECT u.elo,
                      (SELECT COUNT(*) FROM games g WHERE (g.white_tg_id = u.tg_id OR g.black_tg_id = u.tg_id)
                          AND g.result IN ('white','black','draw') AND COALESCE(g.is_bot_game, FALSE) = FALSE) AS games,
                      (SELECT COUNT(*) + 1 FROM users x WHERE x.elo > u.elo) AS place,
                      (SELECT COUNT(*) FROM tournaments t WHERE t.status = 'registration') AS open_tours
               FROM users u WHERE u.tg_id = $1""", uid)
    except Exception as e:
        print(f"[Start] Не удалось получить статистику {uid}: {e}")
    finally:
        await db_release(conn)
    tours = int(stats["open_tours"] or 0) if stats else 0
    tour_line = f"\n\n🏆 Открыта запись в турнир{'ы' if tours > 1 else ''}: {tours} — загляните в «Турниры»." if tours else ""
    if stats and int(stats["games"] or 0) > 0:
        text = (f"♟ <b>С возвращением, {name}!</b>\n\n"
                f"Ваш рейтинг <b>{stats['elo']}</b> · {stats['place']}-е место · партий: {stats['games']}.\n"
                f"Готовы к новой партии? Жмите «Играть».{tour_line}")
    else:
        text = (f"♟ <b>{name}, добро пожаловать в шахматный клуб!</b>\n\n"
                "Всё — прямо в Telegram, без скачиваний:\n\n"
                "⚔️ <b>Рейтинговые партии</b> — соперник вашего уровня за секунды, ELO растёт с каждой победой\n"
                "🏆 <b>Турниры</b> — олимпийская сетка и призовой фонд\n"
                "💰 <b>Игра на ставки</b> — от $0.50, выигрыш сразу на баланс\n"
                "🤖 <b>Тренировка со Stockfish</b> — без ставок и рейтинга\n"
                "🤝 <b>Вызов другу</b> — одна ссылка, и партия началась\n\n"
                "🛡 Здесь играют честно: каждую партию проверяет движок, нарушителей мы баним."
                f"{tour_line}\n\n"
                "Начинайте с кнопки «Играть» 👇")
    if _is_admin(user.id):
        text += "\n\n👑 Админ-раздел — в меню приложения."
    return text


@router.message(F.contact)
async def on_contact(m: types.Message):
    """Подтверждение номера: Mini App вызывает requestContact, Telegram присылает контакт боту."""
    from app.core import trust
    from app.core.keyboard_policy import play_keyboard
    c = m.contact
    if not c or c.user_id != m.from_user.id:
        await m.answer("Нужен ваш собственный номер — подтвердите его кнопкой в приложении: Профиль → Верификация.")
        return
    res = await trust.verify_phone(str(m.from_user.id), c.phone_number)
    if not res["ok"]:
        await m.answer("⚠️ Этот номер уже привязан к другому аккаунту. Один номер — один аккаунт: так мы защищаем ставки от мультиаккаунтов.")
        return
    st = res["status"]
    left = [x["text"] + (f" ({x['progress']})" if x.get("progress") else "") for x in st["checklist"] if not x["done"]]
    text = ("✅ <b>Номер подтверждён.</b>\n\n" + ("✔ Синяя галочка уже ваша — лимиты повышены!" if st["badge"] else
            "До синей галочки ✔ осталось:\n" + "\n".join("• " + t for t in left)))
    await m.answer(text, reply_markup=play_keyboard("♟ Открыть профиль", "profile"))


class _NotEnough(Exception):
    """Не хватает денег на ставку при входе по приглашению."""


class _LinkBlock(Exception):
    """Вызов на деньги нельзя принять: второй аккаунт на том же телефоне или связь с заблокированным."""


class _NeedAck(Exception):
    """Игрок ещё не принял правила честной игры — а вызов на деньги."""


@router.callback_query(F.data == "fp_ack")
@router.callback_query(F.data.startswith("fp_ack_j_"))
async def cb_fairplay_ack(c: types.CallbackQuery):
    """Игрок принял правила честной игры в чате бота."""
    from app.core import fairplay
    await fairplay.ack(str(c.from_user.id))
    await c.answer("Спасибо! Правила приняты")
    kb = None
    if c.data.startswith("fp_ack_j_"):   # пришёл по ссылке-вызову — даём открыть её снова
        token = c.data[len("fp_ack_j_"):]
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="♟ Принять вызов", url=f"https://t.me/{BOT_USERNAME}?start=join_{token}")]])
    try:
        await c.message.edit_text(
            c.message.html_text.split("\n\nПримите")[0] + "\n\n✅ <b>Правила приняты.</b> " +
            ("Нажмите «Принять вызов»." if kb else "Теперь выберите ставку ещё раз."),
            parse_mode="HTML", reply_markup=kb)
    except Exception:
        pass


def play_keyboard_for(screen: str):
    from app.core.keyboard_policy import play_keyboard
    return play_keyboard("💰 Открыть кошелёк", screen)


def _is_admin(user_id) -> bool:
    """(Для админ-команд) Проверяет, является ли user_id админом."""
    from app.core.config import ADMIN_IDS
    return str(user_id).strip() in ADMIN_IDS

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

        # Обработка параметра "new" - запуск поиска игры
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
        low_balance = 0
        stake_cents = 0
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

                    stake_cents = int(game_row['stake_cents'] or 0)
                    if stake_cents > 0:
                        from app.core import fairplay
                        if not await fairplay.acked(normalize_tg_id(user_id_str), conn):
                            game_row = None
                            raise _NeedAck()
                        from app.core import links
                        creator = game_row['black_tg_id'] if game_row['white_token'] == token else game_row['white_tg_id']
                        if await links.money_block(normalize_tg_id(user_id_str), conn):
                            game_row = None
                            raise _LinkBlock("linked_banned")
                        if creator and await links.same_device(conn, creator, normalize_tg_id(user_id_str)):
                            game_row = None
                            raise _LinkBlock("same_device")
                        bal = await conn.fetchval("SELECT balance_cents FROM users WHERE tg_id = $1", normalize_tg_id(user_id_str))
                        if int(bal or 0) < stake_cents:
                            low_balance = int(bal or 0)
                            game_row = None
                            raise _NotEnough()

                    if is_white_token and game_row['white_tg_id']:
                        await m.answer("Ошибка. Этот слот (Белые) в игре уже занят.")
                        return # ❗️ Прерываем транзакцию
                    if not is_white_token and game_row['black_tg_id']:
                        await m.answer("Ошибка. Этот слот (Черные) в игре уже занят.")
                        return # ❗️ Прерываем транзакцию

                    opponent_color_text = ""

                    # Исправлено: Нормализуем tg_id для SQL
                    joiner_tg_id = normalize_tg_id(user_id_str)
                    stake_cents = int(game_row['stake_cents'] or 0)

                    # Ссылка-приглашение одноразовая: выдаём новый токен для входа в партию.
                    # Раньше токен просто стирали, а другу отправляли старый — сервер его не узнавал,
                    # и друг попадал в партию только наблюдателем.
                    play_token = uuid.uuid4().hex
                    if is_white_token:
                        my_color_text = "Белыми"
                        opponent_color_text = "Черными"
                        creator_id = game_row['black_tg_id']
                        await conn.execute("UPDATE games SET white_tg_id = $1, white_token = $3 WHERE match_id = $2", joiner_tg_id, mid, play_token)
                    else:
                        my_color_text = "Черными"
                        opponent_color_text = "Белыми"
                        creator_id = game_row['white_tg_id']
                        await conn.execute("UPDATE games SET black_tg_id = $1, black_token = $3 WHERE match_id = $2", joiner_tg_id, mid, play_token)
                    token = play_token

        except _LinkBlock as e:
            await m.answer(
                "⛔️ Этот телефон связан с аккаунтом, заблокированным за нечестную игру. Игра на деньги недоступна.\n"
                "Если это ошибка (телефон общий с другим человеком) — напишите в поддержку."
                if str(e) == "linked_banned" else
                "⛔️ Нельзя играть на деньги против аккаунта с того же телефона. Сыграйте без ставки.")
            return
        except _NeedAck:
            from app.core import fairplay
            await m.answer(fairplay.RULES_BOT + "\n\nПримите правила — и откройте ссылку-вызов ещё раз.",
                           parse_mode="HTML", reply_markup=fairplay.ack_keyboard(f"fp_ack_j_{token}"[:64]))
            return
        except _NotEnough:
            await m.answer(
                f"❌ Недостаточно средств для ставки {_to_usd(stake_cents)}. Ваш баланс: {_to_usd(low_balance)}.\n"
                "Пополните кошелёк в приложении и откройте ссылку ещё раз.",
                reply_markup=play_keyboard_for("wallet"))
            return
        except Exception as e:
            print(f"[TG] Ошибка /start join: {e}")
            await m.answer("Не удалось присоединиться к игре. Попробуйте открыть ссылку ещё раз.")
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

        # Баланс уже проверен до записи в партию (см. выше)
        if False:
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

        # ✅ КРИТИЧНО: Создаем Match объект если его нет в памяти
        from app.handlers.web_handlers import ACTIVE_MATCHES_IN_MEMORY
        from app.game.state import Match

        if mid not in ACTIVE_MATCHES_IN_MEMORY:
            # Загружаем игру из БД
            conn_match = await db_connect()
            try:
                game_row = await conn_match.fetchrow("SELECT * FROM games WHERE match_id=$1", mid)
                if game_row:
                    from app.core.game_store import load_game_state
                    store_data = await load_game_state(mid)
                    match_obj = Match.from_db_data(mid, game_row, store_data)
                    ACTIVE_MATCHES_IN_MEMORY[mid] = match_obj
                    print(f"[Invite] Match объект создан для {mid}")
            finally:
                await db_release(conn_match)

        # Обновляем tg_id второго игрока
        if mid in ACTIVE_MATCHES_IN_MEMORY:
            match_obj = ACTIVE_MATCHES_IN_MEMORY[mid]
            if is_white_token:
                match_obj.white_tg = joiner_tg_id
                print(f"[Invite] Обновлен white_tg в Match объекте для {mid}")
            else:
                match_obj.black_tg = joiner_tg_id
                print(f"[Invite] Обновлен black_tg в Match объекте для {mid}")

        try:
            creator_user_info = await bot.get_chat(int(creator_id))
            creator_name = f"@{creator_user_info.username}" if creator_user_info.username else creator_user_info.full_name
            joiner_name = f"@{user.username}" if user.username else user.full_name

            # ✅ ИСПРАВЛЕНИЕ: Используем правильные токены для ссылок
            kb_joiner = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=f"♟ Играть {my_color_text}", url=game_link(mid, token=token))]])
            stake_text = f"\n💰 Ставка: ${_to_usd(stake_cents)}" if stake_cents > 0 else ""
            await m.answer(f"✅ Вы приняли вызов {creator_name}!{stake_text}\nВы играете <b>{my_color_text.lower()}</b> — жмите, чтобы начать.", reply_markup=kb_joiner)
            from app.core import presence
            creator_match = ACTIVE_MATCHES_IN_MEMORY.get(mid)
            if not (await presence.in_app(creator_id) or (creator_match and presence.on_game_page(creator_match, creator_id))):
                c_conn = await db_connect()
                try:
                    c_token = await c_conn.fetchval(
                        "SELECT CASE WHEN white_tg_id = $2 THEN white_token ELSE black_token END FROM games WHERE match_id = $1", mid, str(creator_id))
                finally:
                    await db_release(c_conn)
                await bot.send_message(int(creator_id), f"✅ {joiner_name} принял ваш вызов и играет {opponent_color_text.lower()}.{stake_text}",
                                       reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="♟ К партии", url=game_link(mid, token=c_token))]]))
        except Exception as e:
            print(f"[TG Error] Не смог уведомить игроков о старте приватной игры {mid}: {e}")

    else:
        # --- Обычный /start: всё управление в Mini App, в чате одна кнопка ---
        print("[TG] /start (normal) from", m.from_user.id)
        from app.core.keyboard_policy import play_keyboard
        await m.answer(await welcome_text(m.from_user), reply_markup=play_keyboard("♟ Играть"))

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
    # Исправлено: Нормализуем tg_id для SQL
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


# --- Общие форматтеры админки (данные из app/core/admin_ops.py) ---
def _admin_players_text(title: str, items: list, empty: str) -> str:
    if not items:
        return empty
    lines = [f"<b>{title}</b>\n"]
    for i, p in enumerate(items, 1):
        lines.append(f"{i}. <code>{p['id']}</code> {p['name']} — ELO {p['elo']} — подозрение {p['suspicion']}")
    return "\n".join(lines)


def _admin_dossier_text(res: dict) -> str:
    p, st = res["player"], res["stats"]
    status = "🚫 забанен" if p["banned"] else ("⏳ временный бан" if p["temp_banned_until"] else "активен")
    lines = [
        f"🕵️ <b>Досье:</b> {p['name']} (<code>{p['id']}</code>)",
        f"• ELO: <b>{p['elo']}</b> · статус: {status}",
        f"• Подозрение: {p['suspicion']} · временных банов: {p['temp_bans']}",
        f"• Баланс: {_to_usd(p['balance_cents'])} · заморожено: {_to_usd(p['locked_cents'])}",
        f"• Партий: {st['games']} (П {st['wins']} / Н {st['draws']} / П {st['losses']})",
    ]
    if st["avg_cpl"] is not None:
        lines.append(f"• Средний CPL: <b>{st['avg_cpl']}</b> по {st['analyzed']} партиям")
    else:
        lines.append("• Нет проанализированных партий")
    return "\n".join(lines)


def _wallet_item_kb(tx: dict) -> InlineKeyboardMarkup:
    if tx["kind"] == "deposit":
        ok, no, ok_t = f"adm_dep_ok_{tx['id']}", f"adm_dep_no_{tx['id']}", "✅ Зачислить"
    else:
        ok, no, ok_t = f"adm_wd_ok_{tx['id']}", f"adm_wd_no_{tx['id']}", "✅ Выплачено"
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=ok_t, callback_data=ok),
        InlineKeyboardButton(text="❌ Отклонить", callback_data=no)]])


async def _send_pending(m: types.Message):
    res = await admin_ops.pending_wallet(limit=20)
    if not res["items"]:
        await m.answer("⏳ Нет ожидающих заявок.")
        return
    for tx in res["items"]:
        kind = "Пополнение" if tx["kind"] == "deposit" else "Вывод"
        await m.answer(
            f"<b>{kind}</b> {_to_usd(tx['amount_cents'])}\n"
            f"Игрок: {tx['name']} (<code>{tx['user_id']}</code>)\nID: <code>{tx['id']}</code>",
            reply_markup=_wallet_item_kb(tx))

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
    res = await admin_ops.banned_players()
    await c.message.answer(_admin_players_text("📜 Забаненные игроки:", res["items"], "📜 Список банов пуст."))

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
    res = await admin_ops.suspicious_players(limit=10)
    await c.message.answer(_admin_players_text("🏆 Топ-10 подозрительных (не забаненных):", res["items"],
                                               "🏆 Топ читеров пуст (нет подозрительных)."))

@router.callback_query(F.data == "admin_pending")
async def cb_admin_pending(c: types.CallbackQuery):
    await c.answer()
    if not _is_admin(c.from_user.id):
        await c.message.answer("❌ У вас нет доступа к этой функции")
        return
    await _send_pending(c.message)

@router.callback_query(F.data == "admin_credit")
async def cb_admin_credit(c: types.CallbackQuery):
    await c.answer()
    if not _is_admin(c.from_user.id):
        await c.message.answer("❌ У вас нет доступа к этой функции")
        return
    await c.message.answer("💳 Используйте команду:\n<code>/credit USER_ID СУММА_USD [комментарий]</code>\n"
                           "Например: /credit 123456 10.00\nОтрицательная сумма списывает: /credit 123456 -5")


@router.message(Command("credit"))
async def cmd_credit(m: types.Message, command: CommandObject):
    if not _is_admin(m.from_user.id):
        return
    parts = (command.args or "").split(maxsplit=2)
    if len(parts) < 2:
        await m.answer("Используйте: <code>/credit USER_ID СУММА_USD [комментарий]</code>")
        return
    try:
        cents = int(round(float(parts[1].replace(",", ".")) * 100))
    except ValueError:
        await m.answer("Сумма должна быть числом, например 10.00")
        return
    res = await admin_ops.adjust_balance(parts[0], cents, parts[2] if len(parts) > 2 else "", admin_id=str(m.from_user.id))
    if res["ok"]:
        verb = "Зачислено" if cents > 0 else "Списано"
        await m.answer(f"✅ {verb} {_to_usd(abs(cents))} игроку <code>{parts[0]}</code>.")
    else:
        await m.answer({"user_not_found": "Игрок не найден.", "insufficient_funds": "У игрока не хватает средств для списания.",
                        "bad_amount": "Неверная сумма.", "bad_id": "Неверный ID."}.get(res["error"], f"Ошибка: {res['error']}"))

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

async def create_deposit_request(user_id: str, cents: int) -> dict:
    """Ядро заявки на пополнение (бот и Mini App). С Crypto Pay — сразу счёт на оплату."""
    from app.core import cryptopay
    if cryptopay.enabled():
        return await cryptopay.create_deposit(user_id, cents)
    if cents < MIN_DEPOSIT_CENTS:
        return {"ok": False, "error": "min_deposit", "min_cents": MIN_DEPOSIT_CENTS}
    from app.core import trust
    bad = await trust.check_deposit(user_id, cents)
    if bad:
        return bad
    txid = await create_tx(user_id, "deposit", cents, status="pending", comment="payment_pending")
    if ADMIN_TG_ID:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ Зачислить", callback_data=f"adm_dep_ok_{txid}"),
            InlineKeyboardButton(text="❌ Отклонить", callback_data=f"adm_dep_no_{txid}")
        ]])
        try:
            await bot.send_message(
                int(ADMIN_TG_ID),
                f"💳 <b>Новая заявка на пополнение</b>\n"
                f"User: <code>{user_id}</code>\n"
                f"Сумма: {_to_usd(cents)}\n"
                f"ID: <code>{txid}</code>\n\n"
                f"👉 Отправьте игроку ссылку на оплату через платёжный сервис",
                reply_markup=kb
            )
        except Exception as e:
            print(f"[Wallet] Не удалось уведомить админа о пополнении {txid}: {e}")
    return {"ok": True, "txid": txid, "cents": cents}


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

    await state.clear()
    res = await create_deposit_request(str(m.from_user.id), cents)
    if not res.get("ok"):
        await m.answer("Не удалось создать счёт. Попробуйте в приложении: «Кошелёк» → «Пополнить».")
        return
    if res.get("pay_url"):
        await m.answer(f"💳 Счёт на {_to_usd(cents)} готов. Оплатите в @CryptoBot (USDT, TON или BTC) — баланс пополнится автоматически.",
                       reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="💳 Оплатить", url=res["pay_url"])]]))
        return
    await m.answer(
        f"✅ Заявка на пополнение создана.\n"
        f"ID: <code>{res['txid']}</code>\n"
        f"Сумма: <b>{_to_usd(cents)}</b>\n\n"
        f"🔗 Платёжная ссылка будет отправлена администратором.\n"
        f"После оплаты средства автоматически зачислятся на ваш баланс."
    )


@router.message(Command("withdraw"))
async def cb_wallet_start_withdraw(m: types.Message, state: FSMContext):
    bal, locked = await get_balance(str(m.from_user.id)) # ❗️ await (OK)
    await m.answer(f"➖ Введите сумму вывода в долларах (минимум {_to_usd(MIN_WITHDRAW_CENTS)}). Доступно: {_to_usd(bal)}")
    await state.set_state(FSMStates.waiting_for_withdraw_amount)

async def create_withdraw_request(user_id: str, cents: int) -> dict:
    """Ядро заявки на вывод (бот и Mini App): замораживает сумму и уведомляет админа.
    С Crypto Pay — автоматический перевод в @CryptoBot в пределах лимитов."""
    from app.core import cryptopay
    if cryptopay.enabled():
        return await cryptopay.request_withdraw(user_id, cents)
    if cents < MIN_WITHDRAW_CENTS:
        return {"ok": False, "error": "min_withdraw", "min_cents": MIN_WITHDRAW_CENTS}
    bal, _ = await get_balance(user_id)
    if bal < cents:
        return {"ok": False, "error": "insufficient_funds", "balance_cents": bal}
    from app.core import trust
    bad = await trust.check_withdraw(user_id, cents)
    if bad:
        return bad
    try:
        await wallet_lock(user_id, cents, match_id=None, comment="withdraw_lock")
    except Exception as e:
        return {"ok": False, "error": "lock_failed", "detail": str(e)}
    txid = await create_tx(user_id, "withdraw", cents, status="pending", comment="payout_pending")
    if ADMIN_TG_ID:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ Выплачено", callback_data=f"adm_wd_ok_{txid}"),
            InlineKeyboardButton(text="❌ Отклонить", callback_data=f"adm_wd_no_{txid}")
        ]])
        try:
            await bot.send_message(
                int(ADMIN_TG_ID),
                f"🏧 <b>Заявка на вывод</b>\n"
                f"User: <code>{user_id}</code>\n"
                f"Сумма: {_to_usd(cents)}\n"
                f"ID: <code>{txid}</code>\n\n"
                f"👉 Свяжитесь с игроком для уточнения платёжных данных и выполните вывод через платёжный сервис",
                reply_markup=kb
            )
        except Exception as e:
            print(f"[Wallet] Не удалось уведомить админа о выводе {txid}: {e}")
    return {"ok": True, "txid": txid, "cents": cents}


@router.message(FSMStates.waiting_for_withdraw_amount)
async def on_withdraw_amount(m: types.Message, state: FSMContext):
    user_id = str(m.from_user.id)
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

    res = await create_withdraw_request(user_id, cents)
    if not res["ok"]:
        if res["error"] == "insufficient_funds":
            await m.answer("Недостаточно средств на балансе.")
        else:
            await state.clear()
            await m.answer(f"Ошибка: {res.get('detail', res['error'])}")
        return
    await state.clear()
    await m.answer(
        f"✅ Заявка на вывод создана.\n"
        f"ID: <code>{res['txid']}</code>\n"
        f"Сумма: <b>{_to_usd(cents)}</b>\n\n"
        f"💰 Средства заморожены на вашем балансе.\n"
        f"Администратор свяжется с вами для уточнения платёжных данных и выполнит вывод."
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
    await _send_pending(m)

async def _resolve_wallet_cb(c: types.CallbackQuery, prefix: str, approve: bool):
    if not _is_admin(c.from_user.id):
        await c.answer("Только для админа", show_alert=True); return
    txid = c.data[len(prefix):]
    res = await admin_ops.resolve_wallet_tx(txid, approve)
    if not res["ok"]:
        msg = {"not_found": "Заявка не найдена", "not_pending": f"Заявка уже обработана ({res.get('current')})",
               "user_not_found": "Игрок не найден", "already_paid": "Перевод уже прошёл — заявка отмечена выплаченной",
               "in_progress": "Перевод по этой заявке прямо сейчас уходит — подождите пару минут",
               "cannot_verify": "Crypto Pay не ответил: нельзя проверить, ушёл ли перевод. Повторите позже"}.get(res["error"], res["error"])
        await c.answer(msg, show_alert=True); return
    mark = {("deposit", True): "✅ Одобрено и зачислено", ("deposit", False): "❌ Отклонено",
            ("withdraw", True): "✅ Выплачено", ("withdraw", False): "❌ Отклонено, сумма возвращена"}[(res["kind"], approve)]
    try:
        await c.message.edit_text(c.message.html_text + f"\n\n{mark}")
    except Exception:
        pass
    await c.answer("Готово")


@router.callback_query(F.data.startswith("adm_dep_ok_"))
async def cb_adm_dep_ok(c: types.CallbackQuery):
    await _resolve_wallet_cb(c, "adm_dep_ok_", True)


@router.callback_query(F.data.startswith("adm_dep_no_"))
async def cb_adm_dep_no(c: types.CallbackQuery):
    await _resolve_wallet_cb(c, "adm_dep_no_", False)


@router.callback_query(F.data.startswith("adm_wd_ok_"))
async def cb_adm_wd_ok(c: types.CallbackQuery):
    await _resolve_wallet_cb(c, "adm_wd_ok_", True)


@router.callback_query(F.data.startswith("adm_wd_no_"))
async def cb_adm_wd_no(c: types.CallbackQuery):
    await _resolve_wallet_cb(c, "adm_wd_no_", False)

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

@router.callback_query(F.data.startswith("copy_invite_link_"))
async def cb_copy_invite_link(c: types.CallbackQuery):
    """Обработчик копирования ссылки приглашения"""
    await c.answer()

    user_id = str(c.from_user.id)

    # Получаем ссылку из Redis
    from app.instances import redis
    invite_link = await redis.get(f"invite_link:{user_id}")

    if not invite_link:
        await c.answer("❌ Ссылка устарела", show_alert=True)
        return

    # Декодируем если это bytes
    if isinstance(invite_link, bytes):
        invite_link = invite_link.decode()

    # Отправляем ссылку в отдельном сообщении для удобного копирования
    await c.message.answer(
        f"📋 <b>Ссылка для друга:</b>\n\n"
        f"<code>{invite_link}</code>\n\n"
        f"Нажмите на ссылку чтобы скопировать"
    )

    await c.answer("✅ Ссылка отправлена!", show_alert=False)

INVITE_TIME_DATA = {
    "bullet_1_0": (180, 0, "Блиц (3+0)"),
    "blitz_3_0": (180, 0, "Блиц (3+0)"),
    "blitz_5_0": (300, 0, "Блиц (5+0)"),
    "rapid_10_0": (600, 0, "Рапид (10+0)"),
    "rapid_15_10": (900, 10, "Рапид (15+10)"),
    "classical_30_0": (1800, 0, "Классика (30+0)")
}


async def create_invite(user_id: str, time_code: str, stake_cents: int) -> dict:
    """Ядро создания вызова другу (бот и Mini App). Создатель играет чёрными."""
    if time_code not in INVITE_TIME_DATA:
        return {"ok": False, "error": "bad_time"}
    if stake_cents < 0 or (0 < stake_cents < 50):
        return {"ok": False, "error": "bad_stake"}
    base_sec, inc_sec, time_name = INVITE_TIME_DATA[time_code]

    if stake_cents > 0:
        from app.core import fairplay
        if not await fairplay.acked(user_id):
            return {"ok": False, "error": fairplay.ACK_ERROR}
        from app.core import links
        if await links.money_block(user_id):
            return {"ok": False, "error": "linked_banned"}
        balance, _ = await get_balance(user_id)
        if balance < stake_cents:
            return {"ok": False, "error": "insufficient_funds", "balance_cents": balance}

    conn = await db_connect()
    try:
        existing = await conn.fetchrow(
            "SELECT match_id FROM games WHERE black_tg_id = $1 AND result IS NULL AND white_tg_id IS NULL",
            user_id
        )
    finally:
        await db_release(conn)
    if existing:
        return {"ok": False, "error": "invite_exists", "match_id": existing["match_id"]}

    match_id = uuid.uuid4().hex[:8]
    white_token = uuid.uuid4().hex
    black_token = uuid.uuid4().hex
    conn = await db_connect()
    try:
        await conn.execute(
            """INSERT INTO games
               (match_id, white_tg_id, black_tg_id, base_sec, inc_sec, stake_cents, white_token, black_token, ts_start)
               VALUES ($1, NULL, $2, $3, $4, $5, $6, $7, NOW())""",
            match_id, user_id, base_sec, inc_sec, stake_cents, white_token, black_token
        )
    finally:
        await db_release(conn)

    invite_data = {
        "match_id": match_id, "creator_id": user_id, "creator_color": "black",
        "time_control": time_code, "stake_cents": stake_cents,
        "base_sec": base_sec, "inc_sec": inc_sec,
        "white_token": white_token, "black_token": black_token
    }
    from app.instances import redis
    await redis.setex(f"invite:{white_token}", 3600, json.dumps(invite_data))
    invite_link = f"https://t.me/{BOT_USERNAME}?start=join_{white_token}"
    await redis.setex(f"invite_link:{user_id}", 600, invite_link)
    print(f"[Invite] Игрок {user_id} создал игру {match_id} (играет Черными, время {time_name}, ставка ${stake_cents/100:.2f})")
    return {"ok": True, "match_id": match_id, "link": invite_link, "time_name": time_name,
            "stake_cents": stake_cents, "black_token": black_token,
            "creator_link": game_link(match_id, token=black_token)}


@router.callback_query(F.data.startswith("invite_stake_"))
async def cb_invite_stake(c: types.CallbackQuery):
    """Обработчик выбора ставки для приглашения"""
    await c.answer()
    parts = c.data.replace("invite_stake_", "").split("_")
    time_code = "_".join(parts[:-1])
    stake_cents = int(parts[-1])
    user_id = str(c.from_user.id)

    try:
        res = await create_invite(user_id, time_code, stake_cents)
    except Exception as e:
        print(f"[TG] Ошибка /invite create: {e}")
        await c.message.edit_text(f"❌ Ошибка создания игры: {e}")
        return

    if not res["ok"]:
        err = res["error"]
        if err == "fairplay_ack_required":
            from app.core import fairplay
            await c.message.edit_text(fairplay.RULES_BOT, parse_mode="HTML", reply_markup=fairplay.ack_keyboard())
        elif err == "bad_time":
            await c.message.edit_text("❌ Неверный выбор времени. Попробуйте /invite снова.")
        elif err == "insufficient_funds":
            await c.message.edit_text(
                f"❌ Недостаточно средств для ставки ${stake_cents/100:.2f}\n"
                f"Ваш баланс: ${res['balance_cents']/100:.2f}\n\n"
                "Пополните кошелек командой /wallet",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="💰 Кошелек", callback_data="cmd_wallet"),
                     InlineKeyboardButton(text="🔙 Назад", callback_data="cmd_invite")]
                ])
            )
        elif err == "invite_exists":
            await c.message.edit_text(
                f"⚠️ У вас уже есть активное приглашение (игра {res['match_id']}).\n"
                "Дождитесь, пока соперник присоединится, или отмените его командой /cancel.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🔙 Назад", callback_data="cmd_invite")]
                ])
            )
        else:
            await c.message.edit_text("❌ Неверная ставка. Попробуйте /invite снова.")
        return

    stake_text = f"💰 Ставка: ${stake_cents/100:.2f}" if stake_cents > 0 else "🆓 Бесплатная игра"
    await c.message.edit_text(
        f"✅ Игра создана!\n\n"
        f"🎯 Время: {res['time_name']}\n"
        f"{stake_text}\n"
        f"🎨 Вы играете: ЧЁРНЫМИ\n\n"
        f"📤 Отправьте эту ссылку другу:\n"
        f"<code>{res['link']}</code>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📋 Скопировать ссылку", callback_data=f"copy_invite_link_{res['match_id']}")],
            [InlineKeyboardButton(text="↩️ Назад", callback_data="cmd_invite")]
        ])
    )
    kb_creator_play = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="♟ Играть Чёрными (когда друг примет)", url=res["creator_link"])]
    ])
    await c.message.answer("Это ваша кнопка для входа в игру:", reply_markup=kb_creator_play)


@router.message(Command("new"))
async def cmd_new(m: types.Message, state: FSMContext):
    # --- ❗️ НОВОЕ: ЗАПРОС ВРЕМЕНИ ПЕРЕД СТАВКОЙ ❗️ ---
    user = m.from_user
    if not user:
        await m.answer("Не удалось получить информацию о вас.")
        return

    user_id_str = str(user.id)
    await ensure_user(user_id_str, user.full_name)

    # Исправлено: Нормализуем tg_id для SQL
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

# ---------------------------------------------------------------- подбор соперника (как на FACEIT)
# У каждого ищущего своя запись в очереди. Соперник — с тем же контролем времени, ставкой и статусом галочки
# и с самым близким ELO. Диапазон уровней растёт, пока игрок ждёт: ±1 → ±2 → ±3 → любой.
SEARCH_STEPS = [(15, 1), (30, 2), (60, 3)]   # (ждёт меньше, секунд) → допустимая разница уровней
_MM_LOCK = asyncio.Lock()


def search_range(wait_sec: float) -> int:
    for limit, rng in SEARCH_STEPS:
        if wait_sec < limit:
            return rng
    return 9


def _entry_level(e: dict) -> int:
    from app.core.rating import level_of
    return level_of(int(e.get("elo") or 1000))


def _can_pair(a: dict, b: dict, now: float) -> bool:
    if int(a.get("stake_cents") or 0) > 0:   # на деньги — только близкая сила, диапазон не расширяется до «любого»
        from app.core.rating import stake_elo_limit
        wait = max(now - float(a.get("joined_at") or now), now - float(b.get("joined_at") or now))
        return abs(int(a.get("elo") or 1000) - int(b.get("elo") or 1000)) <= stake_elo_limit(wait)
    rng = max(search_range(now - float(a.get("joined_at") or now)), search_range(now - float(b.get("joined_at") or now)))
    return abs(_entry_level(a) - _entry_level(b)) <= rng


def _bucket_of(key: str, e: dict) -> str:
    if e.get("bucket"):
        return e["bucket"]
    return key.split(":", 1)[0].split("_", 1)[-1]   # запись старого формата «лига_время_ставка»


TIME_NAMES = {"bullet_1_0": "🔫 Пуля (1+0)", "blitz_5_0": "⚡️ Блиц (5+0)", "rapid_10_0": "⏱ Рапид (10+0)",
              "classical_30_0": "🧐 Классика (30+0)"}


async def start_matchmaking_with_stake(message: types.Message, user: types.User, user_id_str: str, stake_cents: int, time_control_key: str,
                                       verified_only: bool = False):
    """Ставит игрока в очередь и сразу ищет ему соперника близкого уровня (см. SEARCH_STEPS)."""
    from app.core import trust
    from app.core.rating import level_of
    user_rating = await get_rating(user_id_str)
    has_badge = (await trust.badges([user_id_str])).get(str(user_id_str)) is not None
    bucket = f"{time_control_key}_{stake_cents}" + ("_v" if has_badge else "")
    stake_info = "🆓 Бесплатная игра" if stake_cents == 0 else f"💰 Ставка: ${stake_cents / 100:.2f}"
    lvl = level_of(user_rating)
    if stake_cents > 0:
        from app.core.rating import calibration_left
        if await calibration_left(user_id_str):
            await message.answer("💵 Игры на деньги открываются после 10 калибровочных партий без ставки.")
            return
        from app.core import fairplay
        if not await fairplay.acked(user_id_str):
            await message.answer(fairplay.RULES_BOT, parse_mode="HTML", reply_markup=fairplay.ack_keyboard())
            return
        from app.core import links
        if await links.money_block(user_id_str):
            await message.answer("⛔️ Этот телефон связан с аккаунтом, заблокированным за нечестную игру. Игра на деньги недоступна.")
            return

    async with _MM_LOCK:
        waiting_pools = await load_waiting_pool()
        now = time.time()
        me = {"user_id": user.id, "user_fullname": user.full_name, "user_username": user.username,
              "elo": user_rating, "joined_at": now, "bucket": bucket,
              "stake_cents": stake_cents, "time_control_key": time_control_key}
        best_key, best = None, None
        for key, e in waiting_pools.items():
            if not e or str(e.get("user_id")) == user_id_str or _bucket_of(key, e) != bucket:
                continue
            if not _can_pair(me, e, now):
                continue
            if best is None or (abs(int(e.get("elo") or 1000) - user_rating), float(e.get("joined_at") or 0)) < \
                    (abs(int(best.get("elo") or 1000) - user_rating), float(best.get("joined_at") or 0)):
                best_key, best = key, e
        if best is None:
            queue_message = await message.answer(
                f"🔍 <b>Поиск соперника...</b>\n\n"
                f"⭐️ Ваш рейтинг: <code>{user_rating}</code> · {lvl} уровень\n"
                f"🕒 {TIME_NAMES.get(time_control_key, time_control_key)}\n"
                f"💵 {stake_info}\n\n"
                f"Сначала ищу соперника вашего уровня ±1, со временем диапазон расширяется.\n\n"
                f"💡 Нажмите /cancel для отмены")
            me["chat_id"], me["message_id"] = queue_message.chat.id, queue_message.message_id
            waiting_pools[f"{bucket}:{user_id_str}"] = me
            await save_waiting_pool(waiting_pools)
            print(f"[Matchmaking] {user.id} (ELO {user_rating}, ур. {lvl}) в очереди {bucket}")
            return
        waiting_pools[best_key] = None
        await save_waiting_pool(waiting_pools)
    me["chat_id"], me["message_id"] = int(user_id_str), None
    print(f"[Matchmaking] {user.id} (ELO {user_rating}) ↔ {best.get('user_id')} (ELO {best.get('elo')}) в {bucket}")
    await create_matched_game(me, best, stake_cents, time_control_key)


async def matchmaking_loop():
    """Сводит тех, кто уже ждёт: с течением времени их диапазон уровней растёт."""
    while True:
        await asyncio.sleep(2)
        try:
            pairs = []
            async with _MM_LOCK:
                pools = await load_waiting_pool()
                now = time.time()
                items = sorted(((k, e) for k, e in pools.items() if e), key=lambda kv: float(kv[1].get("joined_at") or now))
                used = set()
                for i, (ka, a) in enumerate(items):
                    if ka in used:
                        continue
                    cand = [(abs(int(b.get("elo") or 1000) - int(a.get("elo") or 1000)), kb, b) for kb, b in items[i + 1:]
                            if kb not in used and str(b.get("user_id")) != str(a.get("user_id"))
                            and _bucket_of(kb, b) == _bucket_of(ka, a) and _can_pair(a, b, now)]
                    if cand:
                        _, kb, b = min(cand, key=lambda c: c[0])
                        used.update((ka, kb)); pairs.append((a, b))
                if pairs:
                    for k in used:
                        pools[k] = None
                    await save_waiting_pool(pools)
            for a, b in pairs:
                print(f"[Matchmaking] Подбор из очереди: {a.get('user_id')} (ELO {a.get('elo')}) ↔ {b.get('user_id')} (ELO {b.get('elo')})")
                try:
                    await create_matched_game(a, b, int(a.get("stake_cents") or 0), a.get("time_control_key") or "blitz_5_0")
                except Exception as e:
                    print(f"[Matchmaking] Ошибка создания партии: {e}")
        except Exception as e:
            print(f"[Matchmaking] Ошибка цикла подбора: {e}")


async def create_matched_game(p1: dict, p2: dict, stake_cents: int, time_control_key: str):
    """Создаёт партию двух подобранных игроков и просит обоих подтвердить её."""
    user_id_str = str(p1["user_id"])
    opponent_user_id = p2["user_id"]
    opponent_fullname = p2.get("user_fullname") or "Игрок"
    opponent_chat_id = p2.get("chat_id") or opponent_user_id
    opponent_message_id = p2.get("message_id")
    opponent_time_control_key = time_control_key
    me_chat_id, me_message_id = p1.get("chat_id") or p1["user_id"], p1.get("message_id")

    import types as _t
    user = _t.SimpleNamespace(full_name=p1.get("user_fullname") or "Игрок")
    temp_message_p2 = None

    # ... (Код назначения цветов - без изменений) ...
    if random.choice([True, False]):
        white_user_id = user_id_str
        black_user_id = str(opponent_user_id)
        white_user_name = user.full_name
        black_user_name = opponent_fullname
        white_token = uuid.uuid4().hex
        black_token = uuid.uuid4().hex
        white_msg_to_edit = None
        white_chat_id, white_message_id = me_chat_id, me_message_id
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
        black_msg_to_edit = None
        black_chat_id, black_message_id = me_chat_id, me_message_id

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

    # ✅ Красивое оформление с кнопками подтверждения
    kb_confirm = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Согласен", callback_data=f"match_confirm_{mid}")],
        [InlineKeyboardButton(text="❌ Отклонить", callback_data=f"match_decline_{mid}")]
    ])

    from app.core import presence
    from app.core.keyboard_policy import play_keyboard
    for pid, msg_to_edit, chat_id, old_mid, opp_name, color in (
            (white_user_id, white_msg_to_edit, white_chat_id, white_message_id, black_user_name, "белыми"),
            (black_user_id, black_msg_to_edit, black_chat_id, black_message_id, white_user_name, "чёрными")):
        if await presence.in_app(pid):
            continue  # игрок видит «соперник найден» в приложении
        text = (f"⚔️ <b>Соперник найден:</b> {opp_name}\nВы играете {color}. {stake_info}\n\n"
                f"Подтвердите партию в приложении — у вас 5 минут.")
        try:
            if msg_to_edit is not None and getattr(msg_to_edit, "message_id", None):
                await bot.edit_message_text(text, chat_id=msg_to_edit.chat.id, message_id=msg_to_edit.message_id,
                                            reply_markup=play_keyboard("⚔️ Открыть партию"))
            else:
                await bot.send_message(chat_id or pid, text, reply_markup=play_keyboard("⚔️ Открыть партию"))
                if old_mid:
                    try:
                        await bot.delete_message(chat_id=chat_id, message_id=old_mid)
                    except Exception:
                        pass
        except Exception as e:
            print(f"[Match Confirm] Не удалось уведомить {pid}: {e}")
    # --- (Конец) Код, если соперник найден ---


async def create_bot_game(user_id_str: str, user_name: str, base_sec: int = DEFAULT_GAME_TIME_SECONDS, inc_sec: int = DEFAULT_INCREMENT_SECONDS,
                          level: int = 3) -> tuple[str, str]:
    """Вспомогательная функция для создания игры с ботом"""
    # Создаем игру с ботом
    mid = uuid.uuid4().hex[:8]
    white_token = uuid.uuid4().hex
    black_token = uuid.uuid4().hex

    # Игрок всегда играет белыми, бот - черными
    white_user_id = user_id_str
    black_user_id = "BOT"

    # Нормализуем tg_id для SQL
    white_tg_id = normalize_tg_id(white_user_id)
    black_tg_id = "BOT"

    conn = await db_connect()
    try:
        await conn.execute(
            """
            INSERT INTO games(match_id, white_tg_id, black_tg_id, base_sec, inc_sec, fen, stake_cents, white_token, black_token, is_bot_game, bot_level)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
            ON CONFLICT (match_id) DO NOTHING
            """,
            mid, white_tg_id, black_tg_id, base_sec, inc_sec, 'startpos', 0, white_token, black_token, True, int(level)
        )
        print(f"[Bot Game] Игра {mid} создана: {white_user_id} (Игрок) vs BOT")
    except Exception as e:
        print(f"[TG] Ошибка создания игры с ботом: {e}")
        raise
    finally:
        await db_release(conn)

    return mid, white_token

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

    try:
        mid, white_token = await create_bot_game(user_id_str, user.full_name)
    except Exception as e:
        await m.answer(f"⚠️ Ошибка создания игры с ботом: {e}")
        return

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
async def _send_dossier(m: types.Message, target_id: str):
    res = await admin_ops.player_dossier(target_id)
    if not res["ok"]:
        await m.answer(f"Игрок <code>{target_id}</code> не найден." if res["error"] == "not_found" else "Неверный ID.")
        return
    await m.answer(_admin_dossier_text(res))


@router.message(Command("check_player"))
async def cmd_check_player(m: types.Message, state: FSMContext, command: CommandObject):
    """(Админ) Досье игрока: рейтинг, баланс, баны, CPL."""
    if not _is_admin(m.from_user.id):
        return
    if not command.args:
        await m.answer("Используйте: /check_player TG_ID")
        return
    await _send_dossier(m, command.args.strip())


@router.message(FSMStates.waiting_for_check_player_id)
async def cmd_check_player_receive_id(m: types.Message, state: FSMContext):
    await state.clear()
    if not _is_admin(m.from_user.id):
        return
    await _send_dossier(m, (m.text or "").strip())

@router.message(Command("ban"))
async def cmd_ban_start(m: types.Message, state: FSMContext):
    if not _is_admin(m.from_user.id): return
    await m.answer("🚫 Введите TG ID игрока для **перманентного** бана:")
    await state.set_state(FSMStates.waiting_for_ban_id)

@router.message(FSMStates.waiting_for_ban_id)
async def cmd_ban_receive_id(m: types.Message, state: FSMContext):
    await state.clear()
    target_id = m.text.strip()

    # Исправлено: Нормализуем tg_id для SQL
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

    # Исправлено: Нормализуем tg_id для SQL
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
    query = (m.text or "").strip()
    res = await admin_ops.banned_players(query)
    await m.answer(_admin_players_text(f"🔍 Забаненные по запросу «{query}»:", res["items"], "🔍 Ничего не найдено."))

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
        # Исправлено: Нормализуем tg_id для SQL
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
        f"💬 <b>Новый запрос в поддержку!</b>\n\n"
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

# Реванш полностью удален из бота - игроки используют /new для новой игры

# --- Match Confirmation Handlers ---

async def confirm_match(match_id: str, user_id: str) -> dict:
    """Ядро согласия на найденный матч (бот и Mini App).
    status: expired | not_yours | waiting | started"""
    from app.instances import redis as redis_client
    match_confirm_key = f"match_confirm:{match_id}"
    confirm_data_str = await redis_client.get(match_confirm_key)
    if not confirm_data_str:
        return {"status": "expired"}
    confirm_data = json.loads(confirm_data_str)
    white_id = confirm_data["white_id"]
    black_id = confirm_data["black_id"]
    if user_id == white_id:
        confirm_data["white_confirmed"] = True
        color = "white"
    elif user_id == black_id:
        confirm_data["black_confirmed"] = True
        color = "black"
    else:
        return {"status": "not_yours"}

    await redis_client.setex(match_confirm_key, 300, json.dumps(confirm_data))
    if not (confirm_data["white_confirmed"] and confirm_data["black_confirmed"]):
        return {"status": "waiting", "color": color}

    # Оба согласны — поднимаем Match и раздаём ссылки
    white_token = confirm_data["white_token"]
    black_token = confirm_data["black_token"]
    stake_cents = confirm_data["stake_cents"]
    white_link = game_link(match_id, white_token)
    black_link = game_link(match_id, black_token)
    stake_text = f"💰 Ставка: ${stake_cents/100:.2f}" if stake_cents > 0 else "🆓 Бесплатная игра"

    from app.handlers.web_handlers import ACTIVE_MATCHES_IN_MEMORY
    from app.game.logic import load_match_from_db
    from app.core.game_store import load_game_state
    game_row = await load_match_from_db(match_id)
    if game_row:
        store_data = await load_game_state(match_id)
        match = Match.from_db_data(match_id, game_row, store_data)
        ACTIVE_MATCHES_IN_MEMORY[match_id] = match
        print(f"[Match Confirm] Match объект создан для {match_id}")

    from app.core import presence
    for pid, link, label in ((white_id, white_link, "Белыми ⚪️"), (black_id, black_link, "Чёрными ⚫️")):
        if await presence.in_app(pid):
            continue  # приложение само откроет партию
        try:
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=f"♟️ Играть {label.split()[0]}", url=link)]
            ])
            await bot.send_message(int(pid), f"✅ <b>Партия началась!</b> Вы играете {label.split()[0].lower()}. {stake_text}", reply_markup=kb)
        except Exception as e:
            print(f"[Match Confirm] Ошибка отправки {pid}: {e}")

    await redis_client.delete(match_confirm_key)
    # Отметка «оба согласны»: по ней Mini App отличает начатую партию от просроченного подтверждения
    await redis_client.setex(f"match_ready:{match_id}", 1800, "1")
    print(f"[Match Confirm] Матч {match_id} подтвержден обоими игроками")
    return {"status": "started", "color": color,
            "link": white_link if color == "white" else black_link}


async def decline_match(match_id: str, user_id: str, decliner_name: str) -> dict:
    """Ядро отказа от найденного матча (бот и Mini App).
    status: expired | not_yours | declined"""
    from app.instances import redis as redis_client
    match_confirm_key = f"match_confirm:{match_id}"
    confirm_data_str = await redis_client.get(match_confirm_key)
    if not confirm_data_str:
        return {"status": "expired"}
    confirm_data = json.loads(confirm_data_str)
    white_id = confirm_data["white_id"]
    black_id = confirm_data["black_id"]
    stake_cents = confirm_data["stake_cents"]
    if user_id == white_id:
        opponent_id = black_id
    elif user_id == black_id:
        opponent_id = white_id
    else:
        return {"status": "not_yours"}

    if stake_cents > 0:
        from app.core.wallet import wallet_unlock
        try:
            conn = await db_connect()
            try:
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

    conn = await db_connect()
    try:
        await conn.execute("DELETE FROM games WHERE match_id=$1", match_id)
    finally:
        await db_release(conn)
    await redis_client.delete(match_confirm_key)
    from app.core.game_store import delete_game_state
    await delete_game_state(match_id)

    try:
        from app.core import presence
        if not await presence.in_app(opponent_id):
            await bot.send_message(int(opponent_id), f"❌ {decliner_name} отказался от партии. Ставки возвращены — можно искать снова.")
    except Exception as e:
        print(f"[Match Decline] Ошибка уведомления оппонента: {e}")
    print(f"[Match Decline] Матч {match_id} отменен игроком {user_id}")
    return {"status": "declined"}


@router.callback_query(F.data.startswith("match_confirm_"))
async def handle_match_confirm(callback: types.CallbackQuery):
    """Обработчик подтверждения участия в матче"""
    await callback.answer()
    match_id = callback.data.split("match_confirm_")[1]
    res = await confirm_match(match_id, str(callback.from_user.id))
    if res["status"] == "expired":
        await callback.message.edit_text("⏰ Время на подтверждение истекло. Матч отменен.")
        return
    if res["status"] == "not_yours":
        await callback.message.edit_text("❌ Это не ваш матч")
        return
    color_text = "Белые" if res["color"] == "white" else "Чёрные"
    await callback.message.edit_text(
        f"✅ <b>Вы согласились!</b>\n\n"
        f"🎨 Ваш цвет: {color_text}\n"
        + ("⏳ Ожидаем согласия соперника..." if res["status"] == "waiting" else "🎮 Игра началась — ссылка ниже."),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="❌ Отменить", callback_data=f"match_decline_{match_id}")
        ]]) if res["status"] == "waiting" else None
    )


@router.callback_query(F.data.startswith("match_decline_"))
async def handle_match_decline(callback: types.CallbackQuery):
    """Обработчик отклонения матча"""
    await callback.answer()
    match_id = callback.data.split("match_decline_")[1]
    res = await decline_match(match_id, str(callback.from_user.id), callback.from_user.full_name)
    if res["status"] == "expired":
        await callback.message.edit_text("⏰ Матч уже отменен или завершен.")
    elif res["status"] == "not_yours":
        await callback.message.edit_text("❌ Это не ваш матч")
    else:
        await callback.message.edit_text("❌ <b>Матч отменен</b>\n\nВы отклонили участие в игре.")

# --- Команда /top ---
@router.message(Command("top"))
async def cmd_top(m: types.Message):
    """Топ 100 игроков по рейтингу"""
    conn = await db_connect()
    try:
        # Получаем топ-100 игроков
        rows = await conn.fetch("SELECT username, elo FROM users WHERE is_banned = 0 ORDER BY elo DESC LIMIT 100")
        if not rows:
            await m.answer("Пока нет игроков в базе")
            return

        lines = ["🏆 <b>Топ-100 игроков</b>\n"]
        for i, r in enumerate(rows, start=1):
            name = r['username'] or "???"
            rating = r['elo']

            # Добавляем медали для топ-3
            if i == 1:
                medal = "🥇"
            elif i == 2:
                medal = "🥈"
            elif i == 3:
                medal = "🥉"
            else:
                medal = f"{i}."

            lines.append(f"{medal} {name} — {rating}")

        await m.answer("\n".join(lines))
    except Exception as e:
        print(f"[TG] Ошибка /top: {e}")
        await m.answer(f"Ошибка при получении топа: {e}")
    finally:
        await db_release(conn)

# --- Команда /rating ---
@router.message(Command("rating"))
async def cmd_rating(m: types.Message):
    """Показать свой рейтинг и позицию в топе"""
    user_id_str = str(m.from_user.id)

    try:
        # Получаем рейтинг игрока
        rating = await get_rating(user_id_str)

        # Получаем позицию в топе и общее количество игроков
        conn = await db_connect()
        try:
            # Получаем позицию
            row_pos = await conn.fetchrow(
                "SELECT COUNT(*) as pos FROM users WHERE elo > $1 AND is_banned = 0",
                rating
            )
            position = int(row_pos['pos']) + 1 if row_pos else 1

            # Получаем общее количество игроков
            row_total = await conn.fetchrow(
                "SELECT COUNT(*) as total FROM users WHERE is_banned = 0"
            )
            total_players = int(row_total['total']) if row_total else 0

            # Получаем имя пользователя
            row_user = await conn.fetchrow(
                "SELECT username FROM users WHERE tg_id = $1",
                user_id_str
            )
            username = row_user['username'] if row_user and row_user['username'] else "Игрок"
        finally:
            await db_release(conn)

        await m.answer(
            f"📊 <b>Статистика игрока</b>\n\n"
            f"👤 Имя: <b>{username}</b>\n"
            f"🎯 Рейтинг: <b>{rating}</b>\n"
            f"📍 Позиция в топе: <b>#{position}</b> из {total_players}"
        )
    except Exception as e:
        print(f"[TG] Ошибка /rating: {e}")
        await m.answer(f"Ошибка получения рейтинга: {e}")