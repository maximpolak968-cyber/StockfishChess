import json
import uuid
import hashlib
import chess
import time
import asyncio
import datetime
from typing import Optional, Dict
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request, Query, HTTPException
from fastapi.responses import JSONResponse, FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from aiogram.types import Update, InlineKeyboardMarkup, InlineKeyboardButton

# Импорт из app.instances
from app.instances import app, bot, dp, redis as redis_client

# Импорты из других частей приложения
from app.core.config import WEBHOOK_SECRET, ADMIN_API_TOKEN, RECONNECT_GRACE_PERIOD_SEC, PUBLIC_BASE, RECONNECT_SECRET
from app.core.database import db_connect, db_release, get_rating
from app.core.wallet import wallet_lock, wallet_unlock
# ❗️ ИЗМЕНЕНИЕ: Функции Redis теперь async
from app.core.game_store import load_game_state, save_game_state, delete_game_state
from app.game.state import Match
from app.game.logic import (
# ❗️ ИЗМЕНЕНИЕ: Импортируем 'load_match_from_db' отсюда
load_match_from_db, game_loop, _disconnect_countdown,
_finalize_game, _abort_match, _check_for_stalling, _apply_stalling_penalty, broadcast
)
import hmac


def make_reconnect_token(mid: str, uid: str) -> str:
    """Подпись сервера: подтверждает, что uid действительно вошёл в партию mid по токену."""
    return hmac.new(RECONNECT_SECRET.encode(), f"{mid}:{uid}".encode(), hashlib.sha256).hexdigest()


def check_reconnect_token(mid: str, uid: str, rt: Optional[str]) -> bool:
    if not rt or not uid:
        return False
    return hmac.compare_digest(make_reconnect_token(mid, uid), rt)
from app.game.bot import make_bot_move_for_match

# --- Локальный кэш активных игр (с LRU eviction) ---
from collections import OrderedDict

class LRUMatchCache:
    def __init__(self, max_size=100):
        self.cache = OrderedDict()
        self.max_size = max_size

    def get(self, key):
        if key in self.cache:
            # Move to end (most recently used)
            self.cache.move_to_end(key)
            return self.cache[key]
        return None

    def set(self, key, value):
        if key in self.cache:
            self.cache.move_to_end(key)
        self.cache[key] = value
        # Evict oldest if needed
        if len(self.cache) > self.max_size:
            oldest = next(iter(self.cache))
            del self.cache[oldest]
            print(f"[LRU] Evicted match {oldest} from cache")

    def delete(self, key):
        if key in self.cache:
            del self.cache[key]

    def __contains__(self, key):
        return key in self.cache

    def __getitem__(self, key):
        return self.get(key)

    def __setitem__(self, key, value):
        self.set(key, value)

    def __delitem__(self, key):
        self.delete(key)

    def items(self):
        return self.cache.items()

ACTIVE_MATCHES_IN_MEMORY = LRUMatchCache(max_size=100)

# --- Cleanup задача ---
async def cleanup_ended_matches():
    """Периодически очищает завершенные матчи из памяти."""
    while True:
        try:
            await asyncio.sleep(300)  # Каждые 5 минут
            ended_matches = [mid for mid, match in ACTIVE_MATCHES_IN_MEMORY.items() if match.ended]
            for mid in ended_matches:
                if mid in ACTIVE_MATCHES_IN_MEMORY:
                    del ACTIVE_MATCHES_IN_MEMORY[mid]
                    print(f"[Cleanup] Удален завершенный матч {mid} из памяти")
            if ended_matches:
                print(f"[Cleanup] Очищено {len(ended_matches)} завершенных матчей")
        except Exception as e:
            print(f"[Cleanup] Ошибка очистки: {e}")
            await asyncio.sleep(60)


def _fen4(s: str) -> str:
    """(Без изменений) Возвращает первые 4 поля FEN."""
    if not s:
        return ""
    if s == "startpos":
        base = chess.STARTING_FEN
    else:
        base = s
    parts = base.split()
    return " ".join(parts[:4]) if len(parts) >= 4 else base

# --- Монтирование статических директорий ---
# Статика теперь монтируется в main.py

# --- Статические и Health-Check роуты ---

@app.get("/")
async def root():
    return {"ok": True, "msg": "Chess bot is up"}

@app.get("/health")
async def health():
    """Health check для мониторинга."""
    from app.core.review import SPEED
    return {"status": "ok", "timestamp": datetime.datetime.now().isoformat(), "engine": SPEED}

@app.get("/api/match_info/{match_id}")
async def get_match_info(match_id: str):
    """API endpoint для получения информации о матче."""
    try:
        from app.core.database import db_connection

        async with db_connection() as conn:
            game = await conn.fetchrow(
                "SELECT white_tg_id, black_tg_id, result, fen, base_sec, inc_sec, is_bot_game FROM games WHERE match_id=$1",
                match_id
            )

            if not game:
                return {"success": False, "error": "Match not found"}

            # Открыто без входа: только то, что нужно для заголовка страницы (без Telegram-id игроков)
            return {
                "success": True,
                "match_id": match_id,
                "result": game['result'],
                "base_sec": game['base_sec'],
                "inc_sec": game['inc_sec'],
                "is_bot_game": game['is_bot_game']
            }
    except Exception as e:
        print(f"[API] Error in get_match_info: {e}")
        return {"success": False, "error": "internal"}

@app.get("/static/ping")
async def static_ping():
    return PlainTextResponse("static ok")

@app.get("/favicon.ico")
async def favicon():
    return FileResponse("app/web/static/favicon.ico")

@app.get("/web/index.html")
async def web_index():
    return FileResponse("app/web/index.html")

@app.get("/web/style.css")
async def web_style():
    return FileResponse("app/web/style.css")

@app.get("/web/app.js")
async def web_app_js():
    return FileResponse("app/web/app.js")

# --- Главный WebSocket-хэндлер Игры ---

@app.websocket("/ws/{mid}")
async def ws_game(ws: WebSocket, mid: str,
                token: Optional[str] = Query(None),
                stored_uid: Optional[str] = Query(None),
                rt: Optional[str] = Query(None)
                ):
    """
    Обрабатывает WebSocket подключения, аутентификацию по токену
    и логику игры в реальном времени.
    """
    await ws.accept()

    match: Optional[Match] = None

    # 1. Проверяем "горячий" кэш (активные подключения)
    if mid in ACTIVE_MATCHES_IN_MEMORY:
        match = ACTIVE_MATCHES_IN_MEMORY[mid]
        print(f"[WS Load] Матч {mid} найден в 'горячем' кэше (уже активен).")
    else:
        # 2. Игры нет в кэше. Загружаем "холодные" данные
        print(f"[WS Load] Матч {mid} не в кэше. Загрузка из БД...")
        game_row = await load_match_from_db(mid) # ❗️ 'await' (используем импорт из logic.py)

        if not game_row:
            print(f"[WS ERROR] Матч {mid} не найден в БД")
            await ws.send_text(json.dumps({"type": "error", "message": "match_not_found_in_db"}))
            await ws.close()
            return

        # 3. Загружаем "динамические" данные из Redis (FEN, PGN, время)
        # ❗️ ИЗМЕНЕНИЕ: Добавлен 'await' (для Redis)
        store_data = await load_game_state(mid)

        # 4. Собираем объект Match
        match = Match.from_db_data(mid, game_row, store_data)

        # ✅ ИСПРАВЛЕНИЕ: Проверяем завершенность из БД (game_row), а не из объекта match
        game_result = game_row.get('result')
        if game_result is not None and game_result != '':
            match.ended = True # Помечаем как завершенную
            print(f"[WS] {mid} - это завершенная игра (result={game_result}). Разрешаем переподключение для реванша.")
        else:
            # 5. Добавляем в "горячий" кэш
            ACTIVE_MATCHES_IN_MEMORY[mid] = match
            print(f"[WS Load] Матч {mid} загружен и добавлен в 'горячий' кэш.")

    # --- АУТЕНТИФИКАЦИЯ ПО ТОКЕНУ ---
    uid = None
    my_color = None

    # ✅ КАПЧА ОТКЛЮЧЕНА (для тестирования)
    print(f"[SECURITY] Captcha disabled - allowing connection")
    print(f"[WS Auth] Матч {mid} статус: ended={match.ended}, is_running={match.is_running}")

    if match.ended:
        await ws.send_text(json.dumps({
        "type": "snapshot", "match": {"id": match.id, "ended": True},
        "my_color": None, "token": None,
        "white_player": {"name": "Игра", "rating": 0},
        "black_player": {"name": "завершена", "rating": 0}
        }))
        await ws.close()
        return

    # ❗️ ПРИОРИТЕТ: Сначала проверяем stored_uid (переподключение), потом токен
    # Реконнект по uid разрешён только с подписью сервера (rt), выданной при входе по токену.
    # Раньше хватало одного Telegram ID — любой мог зайти в партию за другого игрока.
    elif stored_uid and check_reconnect_token(mid, stored_uid, rt):
        print(f"[WS Auth] Попытка реконнекта с uid={stored_uid}")

        # ✅ ЗАЩИТА: Проверяем частоту реконнектов (анти-спам)
        try:
            reconnect_key = f"reconnect_rate:{mid}:{stored_uid}"
            reconnect_count = await redis_client.incr(reconnect_key)
            if reconnect_count == 1:
                await redis_client.expire(reconnect_key, 60)  # 60 секунд окно

            if reconnect_count > 10:  # Максимум 10 реконнектов в минуту
                print(f"[SECURITY] Reconnect flood detected from {stored_uid} to {mid}")
                await ws.send_text(json.dumps({"type": "error", "message": "Too many reconnection attempts"}))
                await ws.close()
                return
        except Exception as e:
            print(f"[SECURITY] Redis error during reconnect check: {e}")

        if stored_uid == match.white_tg:
            uid = match.white_tg
            my_color = 'w'
            print(f"[WS Auth] Игрок {uid} (цвет: {my_color}) успешно ВЕРНУЛСЯ в матч {mid}.")
        elif stored_uid == match.black_tg:
            uid = match.black_tg
            my_color = 'b'
            print(f"[WS Auth] Игрок {uid} (цвет: {my_color}) успешно ВЕРНУЛСЯ в матч {mid}.")
        else:
            print(f"[WS Auth] stored_uid {stored_uid} не соответствует игрокам матча {mid}.")

    elif token: # ❗️ Если есть одноразовый токен (первый вход)
        # ✅ ЗАЩИТА: Привязываем токен к IP (защита от перехвата)
        client_ip = ws.client.host if ws.client else 'unknown'
        token_ip_key = f"token_ip:{mid}:{token}"
        stored_ip = await redis_client.get(token_ip_key)

        if stored_ip:
            # Redis может вернуть bytes или str в зависимости от конфигурации
            stored_ip_str = stored_ip.decode() if isinstance(stored_ip, bytes) else stored_ip
            if stored_ip_str != client_ip:
                print(f"[SECURITY] Token IP mismatch! Token was issued to {stored_ip_str}, but used from {client_ip}")
                await ws.send_text(json.dumps({"type": "error", "message": "Token security violation"}))
                await ws.close()
                return
        else:
            # Первое использование токена - запоминаем IP
            await redis_client.setex(token_ip_key, 3600, client_ip)

        conn = await db_connect()
        try:
            # ❗️ ИЗМЕНЕНИЕ: Оборачиваем в транзакцию
            async with conn.transaction():
                game_row_auth = await conn.fetchrow(
                    "SELECT white_tg_id, black_tg_id, white_token FROM games WHERE (white_token = $1 OR black_token = $2) AND match_id = $3",
                    token, token, mid
                )

                if game_row_auth:
                    is_white_token = (game_row_auth['white_token'] == token)
                    if is_white_token:
                        uid = game_row_auth['white_tg_id']
                        my_color = 'w'
                    else:
                        uid = game_row_auth['black_tg_id']
                        my_color = 'b'

                    print(f"[WS Auth] Игрок {uid} (цвет: {my_color}) успешно вошел по токену в матч {mid}.")
                else:
                    print(f"[WS Auth] Неверный или устаревший токен для матча {mid}.")
        except Exception as e:
            print(f"[WS Auth] Ошибка БД при проверке токена: {e}")
        finally:
            await db_release(conn) # ❗️ ИСПРАВЛЕНО: Использован правильный метод освобождения соединения

    else:
        if stored_uid:
            print(f"[SECURITY] Реконнект к {mid} с uid={stored_uid} без валидной подписи — подключаю как наблюдателя.")
        print(f"[WS Auth] Подключение без токена к {mid} (наблюдатель).")

    reconnect_token = None
    if not uid:
        uid = f"spectator_{uuid.uuid4().hex[:4]}"
        my_color = None
    else:
        reconnect_token = make_reconnect_token(mid, uid)
    # --- КОНЕЦ АУТЕНТИФИКАЦИИ ---

    socket_secret_token = uuid.uuid4().hex
    match.sockets[ws] = uid
    match.socket_secrets[ws] = socket_secret_token
    print(f"connection open for mid={mid}, uid={uid}. Total sockets: {len(match.sockets)}")

    opponent_color = None

    if my_color == "w":
        opponent_color = "b"
        match.white_connected = True
        if match.white_disconnect_task:
            match.white_disconnect_task.cancel()
            match.white_disconnect_task = None
        print(f"[WS Connect] {match.id}: Игрок (white) вернулся.")

    elif my_color == "b":
        opponent_color = "w"
        match.black_connected = True
        if match.black_disconnect_task:
            match.black_disconnect_task.cancel()
            match.black_disconnect_task = None
        print(f"[WS Connect] {match.id}: Игрок (black) вернулся.")

    print(f"[WS Connect] User {uid} connected to {mid} as color: {my_color}")
    # ✅ НОВОЕ: Для игр с ботом автоматически "подключаем" бота
    if hasattr(match, 'is_bot_game') and match.is_bot_game:
        match.black_connected = True
        print(f"[WS Connect Bot] Игра с ботом - черные (бот) автоматически подключены")

    print(f"[WS Connect] Match status: W_conn={match.white_connected}, B_conn={match.black_connected}")

    async def get_player_details(match_obj: Match) -> tuple[Dict, Dict]:
        """Асинхронная функция для получения имен и рейтингов."""
        white_name, white_rating = "Ожидание...", 1200
        black_name, black_rating = "Ожидание...", 1200

        try:
            if match_obj.white_tg:
                conn_w = await db_connect()
                try:
                    row_w = await conn_w.fetchrow("SELECT username, elo FROM users WHERE tg_id=$1", match_obj.white_tg)
                    if row_w:
                        white_name = row_w['username'] or f"Игрок {match_obj.white_tg[:4]}"
                        white_rating = row_w['elo']
                finally:
                    await db_release(conn_w)

            if match_obj.black_tg:
                # ✅ НОВОЕ: Особая логика для бота
                if match_obj.black_tg == "BOT":
                    from app.game.bot import level_info
                    lv = level_info(getattr(match_obj, "bot_level", 3))
                    black_name, black_rating = f"🤖 Stockfish · {lv['name']}", lv["elo"]
                else:
                    conn_b = await db_connect()
                    try:
                        row_b = await conn_b.fetchrow("SELECT username, elo FROM users WHERE tg_id=$1", match_obj.black_tg)
                        if row_b:
                            black_name = row_b['username'] or f"Игрок {match_obj.black_tg[:4]}"
                            black_rating = row_b['elo']
                    finally:
                        await db_release(conn_b)
        except Exception as e:
            print(f"[WS] Ошибка получения имен игроков: {e}")

        badge_w = badge_b = None
        try:
            from app.core import trust
            bb = await trust.badges([match_obj.white_tg, match_obj.black_tg])
            badge_w, badge_b = bb.get(match_obj.white_tg), bb.get(match_obj.black_tg)
        except Exception as e:
            print(f"[WS] Галочки: {e}")
        mk = {}
        try:
            from app.core import rating as rating_mod
            mk = await rating_mod.marks([match_obj.white_tg, match_obj.black_tg])
        except Exception:
            pass
        mw, mb = mk.get(match_obj.white_tg) or {}, mk.get(match_obj.black_tg) or {}
        return ({"name": white_name, "rating": white_rating, "badge": badge_w, "level": mw.get("level"), "cal": mw.get("cal")},
                {"name": black_name, "rating": black_rating, "badge": badge_b, "level": mb.get("level"), "cal": mb.get("cal")})

    white_player_snap, black_player_snap = await get_player_details(match) # ❗️ await

    # ✅ Получаем флаг is_bot_game из БД если он не установлен
    is_bot_game = getattr(match, 'is_bot_game', False)
    if not is_bot_game and not match.ended:
        conn_bot_check = await db_connect()
        try:
            bot_row = await conn_bot_check.fetchrow("SELECT is_bot_game FROM games WHERE match_id=$1", match.id)
            if bot_row:
                is_bot_game = bot_row['is_bot_game'] or False
                match.is_bot_game = is_bot_game
                print(f"[WS] is_bot_game для {match.id}: {is_bot_game}")
        finally:
            await db_release(conn_bot_check)

    await ws.send_text(json.dumps({
    "type": "snapshot",
    "match": {
        "id": match.id,
        "fen": match.fen,
        "turn": match.turn,
        "ended": match.ended,
        "white_time": match.white_time_left_ms,
        "black_time": match.black_time_left_ms,
        "base_sec": match.base_sec,
        "is_bot_game": is_bot_game # Передаем флаг bot игры
    },
    "my_color": my_color,
    "token": socket_secret_token,
    "uid_for_storage": uid if reconnect_token else None,
    "reconnect_token": reconnect_token,
    "white_player": white_player_snap,
    "black_player": black_player_snap
    }))

    async def _try_lock_stakes() -> bool:
        """
        Блокирует ставки обоих игроков. Возвращает True, только если обе ставки
        заблокированы (или ставки нет). При False партию начинать нельзя.
        """
        async with match.stake_mutex:  # два сокета не должны блокировать одновременно
            if match.stake_locked_white and match.stake_locked_black:
                return True
            try:
                conn = await db_connect()
                try:
                    row = await conn.fetchrow("SELECT stake_cents FROM games WHERE match_id=$1", match.id)
                    if not row:
                        return False
                    stake = int(row['stake_cents'] or 0)
                    if stake <= 0:
                        return True
                    if not (match.white_tg and match.black_tg):
                        return False
                    # Деньги — только между откалиброванными игроками близкой силы (касается и вызова другу)
                    from app.core.rating import stake_block
                    why = await stake_block(match.white_tg, match.black_tg)
                    if why:
                        match.stake_block_reason = why
                        return False

                    # Матч мог быть заново загружен из БД (рестарт, вытеснение из кэша):
                    # флаги в памяти сброшены, но блокировка в wallet_tx уже есть.
                    locked_rows = await conn.fetch(
                        "SELECT tg_id FROM wallet_tx WHERE match_id=$1 AND kind='stake_lock' AND status='completed'",
                        match.id
                    )
                    already_locked = {r['tg_id'] for r in locked_rows}
                finally:
                    await db_release(conn)

                if match.white_tg in already_locked:
                    match.stake_locked_white = True
                if match.black_tg in already_locked:
                    match.stake_locked_black = True

                for color in ('white', 'black'):
                    flag = f"stake_locked_{color}"
                    if getattr(match, flag):
                        continue
                    tg_id = match.white_tg if color == 'white' else match.black_tg
                    try:
                        await wallet_lock(tg_id, stake, match.id, "stake_lock")
                        setattr(match, flag, True)
                    except Exception as e:
                        if "stake_already_locked" in str(e):
                            setattr(match, flag, True)
                            continue
                        print(f"[WALLET] Не удалось заблокировать ставку ({color}) в матче {match.id}: {e}")
                        match.stake_lock_failed_color = color
                        return False

                print(f"[WALLET] Ставки заблокированы для матча {match.id}: {stake}c x2")
                return True
            except Exception as e:
                print(f"[WALLET] Ошибка try_lock_stakes: {e}")
                return False

    # ✅ ИСПРАВЛЕНО: Логика старта игры - проверяем что оба игрока назначены И подключены
    # Особая обработка для игр с ботом
    is_bot_game = getattr(match, 'is_bot_game', False)

    both_players_assigned = (match.white_tg is not None and match.black_tg is not None and
                            match.white_tg != '' and match.black_tg != '')

    # Для игр с ботом: черные (бот) всегда считаются подключенными
    if is_bot_game:
        both_players_connected = match.white_connected  # Только белые должны подключиться
    else:
        both_players_connected = (match.white_connected and match.black_connected)

    print(f"[WS Start Check] {match.id}: assigned={both_players_assigned} (W:{match.white_tg}, B:{match.black_tg}), connected={both_players_connected} (W:{match.white_connected}, B:{match.black_connected}), is_running={match.is_running}, is_bot={is_bot_game}")

    if both_players_assigned and both_players_connected and not match.ended:
        print(f"[WS Start] Оба игрока подключены к {match.id}")

        # Блокируем ставки. Без заблокированных ставок партию не начинаем:
        # иначе проигравший мог бы уйти в минус, а победитель получить деньги «из воздуха».
        stakes_ok = await _try_lock_stakes()
        if not stakes_ok and not match.ended:
            await _abort_match(match, reason=("stake_" + match.stake_block_reason) if getattr(match, "stake_block_reason", None)
                               else "insufficient_funds", bot_instance=bot, matches_dict=ACTIVE_MATCHES_IN_MEMORY)

        # ✅ КРИТИЧНО: Запускаем game_loop ТОЛЬКО ОДИН РАЗ
        should_start_game = False
        if stakes_ok and not match.ended and not match.is_running:
            if not match.game_loop_task or match.game_loop_task.done():
                should_start_game = True
                print(f"[WS Start] Условия для старта выполнены: is_running={match.is_running}, task_exists={match.game_loop_task is not None}, task_done={match.game_loop_task.done() if match.game_loop_task else 'N/A'}")

        if should_start_game:
            match.is_running = True
            match.last_move_timestamp = time.time()
            match.turn_started_at = match.last_move_timestamp
            match.game_loop_task = asyncio.create_task(game_loop(match, bot_instance=bot, matches_dict=ACTIVE_MATCHES_IN_MEMORY))
            print(f"[WS Start] ✅ game_loop запущен для {match.id} (task_id={id(match.game_loop_task)})")

            # ✅ ОТПРАВЛЯЕМ game_start ВСЕМ подключенным сокетам
            white_player, black_player = await get_player_details(match)
            payload_start = json.dumps({
                "type": "game_start",
                "white_player": white_player,
                "black_player": black_player,
                "white_time": match.white_time_left_ms,
                "black_time": match.black_time_left_ms,
                "fen": match.fen,
                "turn": match.turn
            })

            # Отправляем ВСЕМ сокетам (включая только что подключившегося)
            print(f"[WS Start] Отправка game_start {len(match.sockets)} игрокам")
            await broadcast(match, payload_start)
            print(f"[WS Start] ✅ game_start отправлен всем для {match.id}")
        else:
            print(f"[WS Start] game_loop уже работает для {match.id} (is_running={match.is_running}, task={match.game_loop_task})")

            # ✅ НОВОЕ: Если игра уже идет, отправляем game_start только что подключившемуся
            if match.is_running and ws in match.sockets:
                white_player, black_player = await get_player_details(match)
                payload_start = json.dumps({
                    "type": "game_start",
                    "white_player": white_player,
                    "black_player": black_player,
                    "white_time": match.white_time_left_ms,
                    "black_time": match.black_time_left_ms,
                    "fen": match.fen,
                    "turn": match.turn
                })
                await ws.send_text(payload_start)
                print(f"[WS Start] Отправил game_start переподключившемуся игроку")

    elif both_players_assigned and match.white_connected and not match.black_connected:
        if not match.black_disconnect_task or match.black_disconnect_task.done():
            print(f"[WS Wait] {match.id}: Белые ждут. Запускаю 60-сек таймер для Черных.")
            match.black_disconnect_task = asyncio.create_task(_disconnect_countdown(match, 'black', bot_instance=bot, matches_dict=ACTIVE_MATCHES_IN_MEMORY))
        await ws.send_text(json.dumps({"type": "opponent_disconnected", "timeout": RECONNECT_GRACE_PERIOD_SEC}))

    elif both_players_assigned and not match.white_connected and match.black_connected:
        if not match.white_disconnect_task or match.white_disconnect_task.done():
            print(f"[WS Wait] {match.id}: Черные ждут. Запускаю 60-сек таймер для Белых.")
            match.white_disconnect_task = asyncio.create_task(_disconnect_countdown(match, 'white', bot_instance=bot, matches_dict=ACTIVE_MATCHES_IN_MEMORY))
        await ws.send_text(json.dumps({"type": "opponent_disconnected", "timeout": RECONNECT_GRACE_PERIOD_SEC}))

    elif not both_players_assigned:
        # Игра создана через /invite, но второй игрок еще не присоединился
        print(f"[WS Wait] {match.id}: Ожидаем присоединения второго игрока (W:{match.white_tg}, B:{match.black_tg})")
        await ws.send_text(json.dumps({"type": "waiting_for_opponent"}))

    try:
        while True:
            # Проверяем состояние соединения перед получением данных
            if ws.client_state.name != 'CONNECTED':
                print(f"[WS] Connection closed for {uid}, breaking loop")
                break

            try:
                raw = await ws.receive_text()
            except Exception as e:
                # WebSocket закрыт или ошибка получения данных
                print(f"[WS] Receive error for {uid}: {e}")
                break

            try:
                data = json.loads(raw)
            except Exception as e:
                print("[WS] bad json:", raw, e)
                continue

            mtype = data.get("type")
            is_player = (my_color == 'w' or my_color == 'b')

            # ❗️ ИЗМЕНЕНИЕ: Добавлен 'await' (для Redis)
            if mtype == "move":
                if not is_player: continue

                # ✅ ЗАЩИТА: Rate limiting на ходы (макс 10 ходов за 5 секунд)
                move_rate_key = f"move_rate:{uid}:{match.id}"
                move_count = await redis_client.incr(move_rate_key)
                if move_count == 1:
                    await redis_client.expire(move_rate_key, 5)
                if move_count > 10:
                    print(f"[SECURITY] Move spam detected from {uid}")
                    await ws.close(code=1008, reason="Too many moves")
                    break

                move_from = data.get("from")
                move_to = data.get("to")
                client_fen = data.get("fen")
                client_proof = data.get("proof")

                # ✅ НОВОЕ: Валидация формата ходов (защита от инъекций)
                import re
                if not move_from or not move_to:
                    await ws.close(code=1008, reason="Invalid move format")
                    break
                if not re.match(r'^[a-h][1-8]$', move_from) or not re.match(r'^[a-h][1-8]$', move_to):
                    print(f"[SECURITY] Invalid move format from {uid}: {move_from}->{move_to}")
                    await ws.close(code=1008, reason="Invalid square notation")
                    break

                # Серверное измерение времени (НЕ доверяем клиенту!)
                server_move_start = time.time()
                server_elapsed_since_last_move = (server_move_start - match.last_move_timestamp) * 1000


                if not all([move_from, move_to, client_fen, client_proof]):
                    await ws.close(code=1008, reason="Invalid move data"); break
                server_secret = match.socket_secrets.get(ws)
                if not server_secret:
                    await ws.close(code=1008, reason="Auth error"); break
                payload = f"{move_from}:{move_to}:{client_fen}:{server_secret}"
                expected_proof = hashlib.sha256(payload.encode()).hexdigest()
                if client_proof != expected_proof:
                    await ws.close(code=1008, reason="Invalid signature"); break
                try:
                    board_turn_check = chess.Board()
                    if match.fen == "startpos": board_turn_check.set_fen(chess.STARTING_FEN)
                    else: board_turn_check.set_fen(match.fen)
                except Exception as e:
                    await ws.close(code=1008, reason="Server FEN error"); break
                expected_uid = match.white_tg if board_turn_check.turn == chess.WHITE else match.black_tg
                actor_uid = uid
                if actor_uid != expected_uid:
                    await ws.close(code=1008, reason="Not your turn"); break

                if match.ended:
                    await ws.send_text(json.dumps({"type": "ended", "reason": "already"}))
                    continue
                if not match.is_running:
                    print(f"[Move] {match.id}: Ход получен, но игра не запущена.")
                    continue

                # ✅ ЗАЩИТА: Используем ТОЛЬКО серверное время
                if match.turn == 'w':
                    match.white_time_left_ms = int(match.white_time_left_ms - server_elapsed_since_last_move + match.inc_ms)
                    if match.white_time_left_ms < 0:
                        match.white_time_left_ms = 0
                else:
                    match.black_time_left_ms = int(match.black_time_left_ms - server_elapsed_since_last_move + match.inc_ms)
                    if match.black_time_left_ms < 0:
                        match.black_time_left_ms = 0
                match.last_move_timestamp = server_move_start
                match.turn_started_at = server_move_start

                new_server_fen = ""
                new_server_turn = ""
                board_for_game_over_check = None
                try:
                    board = chess.Board()
                    if match.fen == "startpos": board.set_fen(chess.STARTING_FEN)
                    else: board.set_fen(match.fen)

                    promotion = (data.get('promotion') or '').lower()
                    if promotion not in ('', 'q', 'r', 'b', 'n'):
                        await ws.close(code=1008, reason="Invalid promotion")
                        break
                    move_uci = f"{move_from}{move_to}{promotion}"
                    move = chess.Move.from_uci(move_uci)

                    # ✅ ЗАЩИТА: Проверяем легальность хода
                    if move not in board.legal_moves:
                        print(f"[SECURITY] Illegal move attempt from {uid}: {move_uci} in position {match.fen}")
                        await ws.close(code=1008, reason="Illegal move")
                        break

                    # ✅ ДОПОЛНИТЕЛЬНАЯ ПРОВЕРКА: Сравниваем FEN результата с клиентом
                    board_copy = board.copy()
                    board_copy.push(move)
                    expected_fen = board_copy.fen()

                    # Сравниваем только первые 3 поля FEN (позиция, очередь, рокировка)
                    # Пропускаем поле en passant, так как разные движки могут его вычислять по-разному
                    expected_fen_short = ' '.join(expected_fen.split()[:3])
                    client_fen_short = ' '.join(client_fen.split()[:3]) if client_fen else ''

                    if client_fen_short and expected_fen_short != client_fen_short:
                        print(f"[SECURITY] FEN mismatch! Expected: {expected_fen_short}, got: {client_fen_short}")
                        await ws.close(code=1008, reason="FEN validation failed")
                        break

                    is_white_move = (board.turn == chess.WHITE)
                    move_number = board.fullmove_number
                    san_move = board.san(move)
                    board.push(move)
                    new_server_fen = board.fen()
                    new_server_turn = 'w' if board.turn == chess.WHITE else 'b'
                    board_for_game_over_check = board
                    if is_white_move: match.pgn += f"{move_number}. {san_move} "
                    else: match.pgn += f"{san_move} "
                    try:
                        # ✅ ИСПОЛЬЗУЕМ ТОЛЬКО СЕРВЕРНОЕ ВРЕМЯ
                        from app.core import fairplay_live
                        _c = 'w' if is_white_move else 'b'
                        away_ms, back_ms, switched = fairplay_live.on_move(match, _c, server_move_start)
                        match.move_times.append({
                        "match_id": match.id, "tg_id": match.sockets.get(ws),
                        "color": _c,
                        "move_number": move_number, "move_san": san_move,
                        "duration_ms": int(server_elapsed_since_last_move),
                        "away_ms": away_ms, "back_ms": back_ms
                        })
                        if switched:
                            asyncio.create_task(fairplay_live.on_switch(match, _c, match.sockets.get(ws), ws))
                    except Exception as e:
                        print(f"[MoveTime] Ошибка: {e}")
                except Exception as e:
                    print(f"[Move PGN Build Error / Illegal?] {e}.")
                    await ws.close(code=1008, reason="Illegal or invalid move")
                    break

                match.fen = new_server_fen
                match.turn = new_server_turn
                match.draw_offer_by = None  # ход отменяет предложение ничьей

                # ❗️ ИЗМЕНЕНИЕ: Добавлен 'await' (для Redis)
                await save_game_state(match.id, match.to_dict())

                conn = await db_connect()
                try:
                    # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1, $2, $3'
                    await conn.execute("UPDATE games SET pgn=$1, fen=$2 WHERE match_id=$3", match.pgn, match.fen, match.id)
                except Exception as e:
                    print(f"[WS Move] Ошибка обновления PGN в БД: {e}")
                finally:
                    await db_release(conn)

                # ✅ Формируем историю ходов для отправки клиенту
                import re
                history = []
                if match.pgn:
                    moves_only = re.sub(r'\d+\.', '', match.pgn).strip()
                    history = [m for m in moves_only.split() if m]

                payload_move = json.dumps({
                    "type": "move",
                    "from": move_from,
                    "to": move_to,
                    "promotion": promotion or "q",
                    "fen": match.fen,
                    "turn": match.turn,
                    "history": history
                })
                await broadcast(match, payload_move, exclude=ws)
                payload_time = json.dumps({"type": "time_update", "turn": match.turn, "white_time": match.white_time_left_ms, "black_time": match.black_time_left_ms})
                await broadcast(match, payload_time)

                try:
                    if board_for_game_over_check and board_for_game_over_check.is_game_over(claim_draw=True) and not match.ended:
                        board = board_for_game_over_check
                        result = ""; reason_suffix = ""
                        if board.is_checkmate():
                            result = "white" if board.turn == chess.BLACK else "black"
                            reason_suffix = " (мат)"
                        elif board.is_stalemate():
                            result = "draw"; reason_suffix = " (пат)"
                        elif board.is_insufficient_material():
                            result = "draw"; reason_suffix = " (недостаточно материала)"
                        elif board.can_claim_draw():
                            result = "draw"; reason_suffix = " (троекратное повторение / 50 ходов)"
                        if result:
                            await _finalize_game(match, result, reason_suffix=reason_suffix, bot_instance=bot, matches_dict=ACTIVE_MATCHES_IN_MEMORY)
                            payload_end = json.dumps({"type": "ended", "reason": "game_over"})
                            await broadcast(match, payload_end)
                except Exception as e:
                    print(f"[GameEnd] Ошибка проверки конца игры: {e}")

                # ✅ НОВОЕ: Автоматический ход бота
                if hasattr(match, 'is_bot_game') and match.is_bot_game and match.turn == 'b' and not match.ended:
                    print(f"[Bot] Генерирую ход бота для игры {match.id}")
                    await asyncio.sleep(0.5) # Небольшая задержка для естественности

                    bot_move_uci = await make_bot_move_for_match(match)

                    if bot_move_uci:
                        try:
                            # Обновляем время на сервере
                            server_move_start = time.time()
                            server_elapsed_since_last_move = (server_move_start - match.last_move_timestamp) * 1000

                            match.black_time_left_ms = int(match.black_time_left_ms - server_elapsed_since_last_move + match.inc_ms)
                            if match.black_time_left_ms < 0:
                                match.black_time_left_ms = 0
                            match.last_move_timestamp = server_move_start
                            match.turn_started_at = server_move_start

                            # Применяем ход бота
                            board = chess.Board()
                            if match.fen == "startpos": board.set_fen(chess.STARTING_FEN)
                            else: board.set_fen(match.fen)

                            move = chess.Move.from_uci(bot_move_uci)
                            is_white_move = (board.turn == chess.WHITE)
                            move_number = board.fullmove_number
                            san_move = board.san(move)
                            board.push(move)

                            match.fen = board.fen()
                            match.turn = 'w' if board.turn == chess.WHITE else 'b'

                            # Обновляем PGN
                            if is_white_move: match.pgn += f"{move_number}. {san_move} "
                            else: match.pgn += f"{san_move} "

                            # Сохраняем ход в историю
                            match.move_times.append({
                                "match_id": match.id, "tg_id": "BOT",
                                "color": 'b',
                                "move_number": move_number, "move_san": san_move,
                                "duration_ms": int(server_elapsed_since_last_move)
                            })

                            # Сохраняем состояние
                            await save_game_state(match.id, match.to_dict())
                            conn = await db_connect()
                            try:
                                await conn.execute("UPDATE games SET pgn=$1, fen=$2 WHERE match_id=$3", match.pgn, match.fen, match.id)
                            finally:
                                await db_release(conn)

                            # ✅ ИСПРАВЛЕНИЕ: Отправляем ХОД с from/to для правильного отображения
                            move_from = bot_move_uci[:2]
                            move_to = bot_move_uci[2:4]
                            promotion = bot_move_uci[4:] if len(bot_move_uci) > 4 else ""

                            # ✅ Формируем историю ходов из Chess.js движка
                            # PGN содержит ходы в формате "1. e4 e5 2. Nf3 Nc6"
                            # Нужно преобразовать в массив ["e4", "e5", "Nf3", "Nc6", ...]
                            history = []
                            if match.pgn:
                                # Убираем номера ходов и разбиваем на отдельные ходы
                                import re
                                moves_only = re.sub(r'\d+\.', '', match.pgn).strip()
                                history = [m for m in moves_only.split() if m]

                            payload_move = json.dumps({
                                "type": "move",
                                "from": move_from,
                                "to": move_to,
                                "promotion": promotion or "q",
                                "fen": match.fen,
                                "turn": match.turn,
                                "history": history
                            })
                            await broadcast(match, payload_move)
                            print(f"[Bot] Broadcasted move: {move_from}->{move_to} (promotion={promotion}) | history={len(history)} moves")
                            payload_time = json.dumps({"type": "time_update", "turn": match.turn, "white_time": match.white_time_left_ms, "black_time": match.black_time_left_ms})
                            await broadcast(match, payload_time)

                            # Проверяем конец игры после хода бота
                            if board.is_game_over(claim_draw=True) and not match.ended:
                                result = ""; reason_suffix = ""
                                if board.is_checkmate():
                                    result = "white" if board.turn == chess.BLACK else "black"
                                    reason_suffix = " (мат)"
                                elif board.is_stalemate():
                                    result = "draw"; reason_suffix = " (пат)"
                                elif board.is_insufficient_material():
                                    result = "draw"; reason_suffix = " (недостаточно материала)"
                                elif board.can_claim_draw():
                                    result = "draw"; reason_suffix = " (троекратное повторение / 50 ходов)"
                                if result:
                                    await _finalize_game(match, result, reason_suffix=reason_suffix, bot_instance=bot, matches_dict=ACTIVE_MATCHES_IN_MEMORY)
                                    payload_end = json.dumps({"type": "ended", "reason": "game_over"})
                                    await broadcast(match, payload_end)

                            print(f"[Bot] Ход {bot_move_uci} ({move_from}->{move_to}) успешно выполнен для игры {match.id}")
                        except Exception as e:
                            print(f"[Bot] Ошибка при выполнении хода бота: {e}")
                            import traceback
                            traceback.print_exc()
                    else:
                        print(f"[Bot] Не удалось получить ход от Stockfish для игры {match.id}")

            elif mtype == "resign":
                if not is_player: continue
                if match.ended:
                    await ws.send_text(json.dumps({"type": "ended", "reason": "already"}))
                    continue
                resigner_uid = uid
                try:
                    if not resigner_uid or not (match.white_tg and match.black_tg):
                        pass
                    else:
                        winner = "white" if resigner_uid == match.black_tg else "black"
                        await _finalize_game(match, winner, reason_suffix=" (сдался)", bot_instance=bot, matches_dict=ACTIVE_MATCHES_IN_MEMORY)
                except Exception as e:
                    print("[WS] resign finalize error:", e)
                payload = json.dumps({"type": "ended", "reason": "resign"})
                await broadcast(match, payload)

            elif mtype == "draw_offer":
                if not is_player: continue
                if match.ended: continue

                # Блокируем предложение ничьей для игр с ботом
                if is_bot_game:
                    await ws.send_text(json.dumps({"type": "error", "message": "Нельзя предложить ничью боту"}))
                    continue

                match.draw_offer_by = uid
                # Отправляем предложение ничьи только сопернику через WebSocket
                payload = json.dumps({"type": "draw_offer"})
                opponent_id = match.black_tg if uid == match.white_tg else match.white_tg

                # Отправляем только сопернику
                for other_ws, other_uid in list(match.sockets.items()):
                    if other_uid == opponent_id:
                        try:
                            await other_ws.send_text(payload)
                            print(f"[Draw Offer] Предложение ничьей от {uid} отправлено {opponent_id}")
                        except Exception as e:
                            print(f"[Draw Offer] Ошибка отправки: {e}")

                # Подтверждение отправителю
                await ws.send_text(json.dumps({"type": "draw_offer_sent"}))

            elif mtype == "draw_accept":
                if not is_player: continue
                if match.ended:
                    await ws.send_text(json.dumps({"type": "ended", "reason": "already"}))
                    continue
                # Принять можно только ничью, которую предложил соперник (раньше хватало одного сообщения)
                if not match.draw_offer_by or match.draw_offer_by == uid:
                    await ws.send_text(json.dumps({"type": "error", "message": "Ничью не предлагали"}))
                    continue
                match.draw_offer_by = None
                try:
                    if (match.white_tg and match.black_tg):
                        await _finalize_game(match, "draw", reason_suffix=" (по соглашению)", bot_instance=bot, matches_dict=ACTIVE_MATCHES_IN_MEMORY)
                except Exception as e:
                    print("[WS] draw_accept finalize error:", e)
                payload = json.dumps({"type": "ended", "reason": "draw"})
                await broadcast(match, payload)

            elif mtype == "draw_decline":
                if not is_player: continue
                if match.ended: continue
                if not match.draw_offer_by or match.draw_offer_by == uid: continue
                match.draw_offer_by = None

                # Отправляем сопернику, что предложение ничьи отклонено
                payload = json.dumps({"type": "draw_declined"})
                await broadcast(match, payload, exclude=ws)

            elif mtype == "rematch_request":
                if not is_player or not match.ended:
                    continue

                requester_id = uid
                opponent_id = match.black_tg if uid == match.white_tg else match.white_tg
                if not opponent_id:
                    await ws.send_text(json.dumps({"type": "error", "message": "opponent_not_found"}))
                    continue

                # Проверяем игру с ботом - создаем новую игру автоматически
                is_bot_game = getattr(match, "is_bot_game", False)
                if is_bot_game:
                    # Импортируем функцию создания игры с ботом
                    from app.handlers.bot_handlers import create_bot_game

                    try:
                        # Создаем новую игру с ботом
                        new_mid, new_white_token = await create_bot_game(uid, "Player", match.base_sec, match.inc_sec, getattr(match, "bot_level", 3))
                        new_game_link = f"{PUBLIC_BASE}/web/index.html?mid={new_mid}&token={new_white_token}"

                        # Отправляем ссылку на новую игру
                        await ws.send_text(json.dumps({
                            "type": "bot_rematch_created",
                            "game_link": new_game_link,
                            "match_id": new_mid
                        }))

                        print(f"[Bot Rematch] Создана новая игра {new_mid} для {uid}")
                    except Exception as e:
                        print(f"[Bot Rematch] Ошибка создания игры: {e}")
                        await ws.send_text(json.dumps({"type": "error", "message": "Ошибка создания игры"}))

                    continue


                # Получаем ставку из запроса: 0 или от $0.50 до $1000
                try:
                    stake_cents = int(data.get("stake_cents", 0))
                except (TypeError, ValueError):
                    stake_cents = -1
                if stake_cents < 0 or 0 < stake_cents < 50 or stake_cents > 100000:
                    await ws.send_text(json.dumps({"type": "error", "message": "Ставка реванша — от $0.50 до $1000 или без ставки"}))
                    continue
                if stake_cents > 0:
                    from app.core import trust
                    other = match.white_tg if uid == match.black_tg else match.black_tg
                    from app.core.rating import stake_block, STAKE_ELO_DIFF_WAIT
                    why = await stake_block(uid, other)
                    if why:
                        await ws.send_text(json.dumps({"type": "error", "message":
                            "На деньги нельзя: один из вас ещё на калибровке" if why == "calibration"
                            else f"На деньги нельзя: разница рейтинга больше {STAKE_ELO_DIFF_WAIT} ELO. Сыграйте без ставки"}))
                        continue
                    top = min(await trust.max_stake(uid), await trust.max_stake(other))
                    if stake_cents > top:
                        await ws.send_text(json.dumps({"type": "error", "message": f"Максимальная ставка для вас двоих — ${top / 100:.2f}"}))
                        continue

                # Получаем данные игры для реванша
                conn = await db_connect()
                try:
                    game_row = await conn.fetchrow(
                        "SELECT base_sec, inc_sec FROM games WHERE match_id=$1",
                        match.id
                    )
                    if not game_row:
                        continue

                    base_sec = int(game_row['base_sec'] or 300)
                    inc_sec = int(game_row['inc_sec'] or 0)
                finally:
                    await db_release(conn)

                # Определяем кто предложил реванш и кто оппонент
                requester_id = uid
                opponent_id = match.white_tg if uid == match.black_tg else match.black_tg

                # Проверяем балансы если есть ставка
                if stake_cents > 0:
                    from app.core.wallet import get_balance
                    bal_requester, _ = await get_balance(requester_id)
                    bal_opponent, _ = await get_balance(opponent_id)

                    if bal_requester < stake_cents:
                        await ws.send_text(json.dumps({
                            "type": "error",
                            "message": f"Недостаточно средств. Требуется: ${stake_cents/100:.2f}"
                        }))
                        continue
                    from app.core import fairplay
                    from app.core import links
                    _lc = await db_connect()
                    try:
                        _blocked = (await links.money_block(requester_id, _lc) or await links.money_block(opponent_id, _lc)
                                    or await links.same_device(_lc, requester_id, opponent_id))
                    finally:
                        await db_release(_lc)
                    if _blocked:
                        await ws.send_text(json.dumps({"type": "error", "code": "linked",
                            "message": "Реванш на деньги недоступен: аккаунты связаны (тот же телефон или блокировка). Сыграйте без ставки."}))
                        continue
                    if not await fairplay.acked(requester_id) or not await fairplay.acked(opponent_id):
                        await ws.send_text(json.dumps({
                            "type": "error", "code": fairplay.ACK_ERROR,
                            "message": "Реванш на деньги — после того, как оба игрока примут правила честной игры (лобби → ставка)"
                        }))
                        continue

                    if bal_opponent < stake_cents:
                        await ws.send_text(json.dumps({
                            "type": "error",
                            "message": "У соперника недостаточно средств для этой ставки"
                        }))
                        continue

                # Сохраняем предложение в Redis
                from app.core.game_store import create_rematch_offer, get_user_rematch_offer, update_rematch_offer

                # Проверяем, есть ли уже активное предложение
                existing_offer_id = await get_user_rematch_offer(requester_id)

                if existing_offer_id:
                    # Обновляем существующее предложение (контр-оффер)
                    success = await update_rematch_offer(existing_offer_id, stake_cents, requester_id)
                    offer_id = existing_offer_id
                    print(f"[Rematch] Контр-предложение {offer_id}: ${stake_cents/100:.2f}")
                else:
                    # Создаем новое предложение
                    offer_id = uuid.uuid4().hex[:12]
                    success = await create_rematch_offer(
                        offer_id=offer_id,
                        match_id=match.id,
                        creator_id=requester_id,
                        opponent_id=opponent_id,
                        stake_cents=stake_cents
                    )

                if not success:
                    await ws.send_text(json.dumps({
                        "type": "error",
                        "message": "Ошибка создания предложения реванша"
                    }))
                    continue

                # Отправляем предложение оппоненту
                offer_payload = json.dumps({
                    "type": "rematch_offer",
                    "offer_id": offer_id,
                    "stake_cents": stake_cents
                })

                for s, s_uid in list(match.sockets.items()):
                    if s_uid == opponent_id:
                        try:
                            await s.send_text(offer_payload)
                        except:
                            pass

                print(f"[Rematch] Предложение {offer_id} отправлено от {requester_id} к {opponent_id}: ${stake_cents/100:.2f}")

            elif mtype == "rematch_accept":
                if not is_player or not match.ended:
                    continue

                # Получаем offer_id из запроса
                offer_id = data.get("offer_id")
                if not offer_id:
                    continue

                # Получаем предложение из Redis
                from app.core.game_store import get_rematch_offer, delete_rematch_offer
                offer = await get_rematch_offer(offer_id)

                if not offer:
                    await ws.send_text(json.dumps({
                        "type": "error",
                        "message": "Предложение реванша истекло"
                    }))
                    continue

                stake_cents = int(offer["stake_cents"])
                creator_id = offer["creator_id"]
                opponent_id = offer["opponent_id"]

                # Проверяем, что принимающий - это оппонент
                if uid != opponent_id:
                    continue

                # Получаем данные игры
                conn = await db_connect()
                try:
                    game_row = await conn.fetchrow(
                        "SELECT base_sec, inc_sec FROM games WHERE match_id=$1",
                        match.id
                    )
                    if not game_row:
                        continue

                    base_sec = int(game_row['base_sec'] or 300)
                    inc_sec = int(game_row['inc_sec'] or 0)
                finally:
                    await db_release(conn)

                # Создаем новую игру (меняем цвета)
                new_match_id = uuid.uuid4().hex[:8]
                new_white_tg = opponent_id  # Принявший играет белыми
                new_black_tg = creator_id   # Предложивший играет черными
                white_token = uuid.uuid4().hex
                black_token = uuid.uuid4().hex

                conn = await db_connect()
                try:
                    await conn.execute(
                        """INSERT INTO games
                           (match_id, white_tg_id, black_tg_id, fen, base_sec, inc_sec,
                            stake_cents, ts_start, white_token, black_token, result, settled)
                           VALUES ($1, $2, $3, $4, $5, $6, $7, NOW(), $8, $9, NULL, 0)""",
                        new_match_id, new_white_tg, new_black_tg,
                        "startpos", base_sec, inc_sec, stake_cents,
                        white_token, black_token
                    )
                finally:
                    await db_release(conn)

                # ✅ КРИТИЧНО: Создаём Match объект и добавляем в память
                new_match = Match(mid=new_match_id, base_sec=base_sec, inc_sec=inc_sec)
                new_match.white_tg = new_white_tg
                new_match.black_tg = new_black_tg
                ACTIVE_MATCHES_IN_MEMORY[new_match_id] = new_match
                print(f"[Rematch] Матч {new_match_id} создан и добавлен в кэш")

                # Удаляем предложение из Redis
                await delete_rematch_offer(offer_id, creator_id, opponent_id)

                # Формируем ссылки
                white_link = f"{PUBLIC_BASE}/web/index.html?mid={new_match_id}&token={white_token}"
                black_link = f"{PUBLIC_BASE}/web/index.html?mid={new_match_id}&token={black_token}"

                # Отправляем уведомления обоим игрокам через WebSocket
                for s, s_uid in list(match.sockets.items()):
                    try:
                        game_link = white_link if s_uid == new_white_tg else black_link
                        await s.send_text(json.dumps({
                            "type": "rematch_accepted",
                            "game_link": game_link
                        }))
                    except:
                        pass

                print(f"[Rematch] Новая игра {new_match_id} создана (W:{new_white_tg}, B:{new_black_tg}), ставка: ${stake_cents/100:.2f}")

            elif mtype == "rematch_decline":
                if not is_player or not match.ended:
                    continue

                # Определяем оппонента
                opponent_id = match.white_tg if uid == match.black_tg else match.black_tg

                # Отправляем отказ оппоненту
                decline_payload = json.dumps({"type": "rematch_declined"})

                for s, s_uid in list(match.sockets.items()):
                    if s_uid == opponent_id:
                        try:
                            await s.send_text(decline_payload)
                        except:
                            pass

                print(f"[Rematch] Игрок {uid} отклонил реванш")

            elif mtype == "old_rematch_request_api":
                # Старый обработчик - удалить после полного перехода на WebSocket
                if not is_player or not match.ended:
                    continue

                opponent_id = match.black_tg if uid == match.white_tg else match.white_tg
                if not opponent_id:
                    await ws.send_text(json.dumps({"type": "error", "message": "opponent_not_found"}))
                    continue

                # Проверяем игру с ботом
                is_bot_game = getattr(match, "is_bot_game", False)
                if is_bot_game:
                    await ws.send_text(json.dumps({"type": "error", "message": "no_rematch_with_bot"}))
                    continue

                # Получаем настройки старой игры
                conn = await db_connect()
                try:
                    old_game = await conn.fetchrow("SELECT base_sec, inc_sec, stake_cents FROM games WHERE match_id=$1", match.id)
                    if not old_game:
                        await ws.send_text(json.dumps({"type": "error", "message": "game_data_not_found"}))
                        continue

                    base_sec = int(old_game['base_sec'] or 300)
                    inc_sec = int(old_game['inc_sec'] or 0)
                    stake_cents = int(old_game['stake_cents'] or 0)
                finally:
                    await db_release(conn)

                # Создаём новую игру (меняем цвета)
                new_match_id = uuid.uuid4().hex[:8]
                new_white_tg = match.black_tg  # Меняем местами
                new_black_tg = match.white_tg
                white_token = uuid.uuid4().hex
                black_token = uuid.uuid4().hex

                conn = await db_connect()
                try:
                    await conn.execute(
                        """INSERT INTO games
                           (match_id, white_tg_id, black_tg_id, fen, base_sec, inc_sec,
                            stake_cents, ts_start, white_token, black_token)
                           VALUES ($1, $2, $3, $4, $5, $6, $7, NOW(), $8, $9)""",
                        new_match_id, new_white_tg, new_black_tg,
                        "startpos",
                        base_sec, inc_sec, stake_cents,
                        white_token, black_token
                    )
                finally:
                    await db_release(conn)

                # Формируем ссылки
                white_link = f"{PUBLIC_BASE}/web/index.html?mid={new_match_id}&token={white_token}"
                black_link = f"{PUBLIC_BASE}/web/index.html?mid={new_match_id}&token={black_token}"

                # Отправляем уведомления обоим игрокам
                stake_text = f"💰 Ставка: ${stake_cents/100:.2f}" if stake_cents > 0 else "🆓 Бесплатная игра"

                # Получаем имя создателя реванша
                conn_name = await db_connect()
                try:
                    row_name = await conn_name.fetchrow("SELECT username FROM users WHERE tg_id=$1", uid)
                    creator_name = row_name['username'] if row_name and row_name['username'] else f"Игрок {uid[:4]}"
                finally:
                    await db_release(conn_name)

                # ✅ НОВОЕ: Отправляем предложение реванша через WebSocket оппоненту (если он в игре)
                opponent_link = white_link if opponent_id == new_white_tg else black_link
                payload_rematch_offer = json.dumps({
                    "type": "rematch_offer",
                    "creator_name": creator_name,
                    "stake_text": stake_text,
                    "new_match_url": opponent_link
                })

                # Проверяем, есть ли оппонент среди подключенных сокетов
                opponent_in_game = False
                for other_ws, other_uid in match.sockets.items():
                    if other_uid == opponent_id:
                        await other_ws.send_text(payload_rematch_offer)
                        opponent_in_game = True
                        print(f"[Rematch] Отправлено предложение реванша в игру для {opponent_id}")

                # Уведомление создателю (текущий пользователь)
                try:
                    my_color_text = "ЧЁРНЫМИ" if uid == new_white_tg else "БЕЛЫМИ" # Исправлена логика: если uid создателя = new_white_tg, то он теперь ЧЕРНЫЙ
                    my_link = white_link if uid == new_white_tg else black_link

                    await bot.send_message(
                        chat_id=int(uid),
                        text=f"✅ Реванш создан! Вы играете {my_color_text}.\n\n{stake_text}\n🔗 Ссылка на игру:",
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                            [InlineKeyboardButton(text="🎮 Играть", url=my_link)]
                        ])
                    )
                except Exception as e:
                    print(f"[Rematch] Ошибка отправки уведомления создателю: {e}")

                # Отправляем предложение оппоненту В БОТ (дублируем для надежности)
                try:
                    opponent_color_text = "БЕЛЫМИ" if opponent_id == new_white_tg else "ЧЁРНЫМИ" # Исправлена логика: если opponent_id = new_white_tg, то он играет БЕЛЫМИ
                    opponent_link_bot = white_link if opponent_id == new_white_tg else black_link

                    await bot.send_message(
                        chat_id=int(opponent_id),
                        text=f"🎮 {creator_name} предлагает реванш! Вы играете {opponent_color_text}.\n\n{stake_text}\n🔗 Нажмите чтобы играть:",
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                            [InlineKeyboardButton(text="✅ Играть", url=opponent_link_bot)]
                        ])
                    )
                except Exception as e:
                    print(f"[Rematch] Ошибка отправки предложения оппоненту: {e}")

                # Отправляем подтверждение через WebSocket создателю
                await ws.send_text(json.dumps({
                    "type": "rematch_pending",
                    "message": "Предложение реванша отправлено сопернику"
                }))

                print(f"[Rematch] Новая игра создана: {new_match_id} (W:{new_white_tg}, B:{new_black_tg}), Ставка: {stake_cents}, Оппонент в игре: {opponent_in_game}")
                continue

            elif mtype == "telemetry":
                # ❗️❗️❗️ ИСПРАВЛЕНИЕ: Реализована логика подсчета "blur" времени
                event = data.get("event")
                player_color_char = 'w' if uid == match.white_tg else ('b' if uid == match.black_tg else None)

                if not player_color_char:
                    continue # Это телеметрия от наблюдателя, игнорируем

                current_time = time.time()

                # ✅ НОВОЕ: Обработка статистики движения мыши
                if event == "mouse_stats":
                    mouse_data = data.get("data", {})
                    if mouse_data:
                        conn_mouse = None
                        try:
                            conn_mouse = await db_connect()
                            await conn_mouse.execute("""
                                INSERT INTO mouse_stats (
                                    match_id, tg_id, total_movements, avg_speed,
                                    linearity_score, teleport_count, micro_jitter_score, avg_pause_duration
                                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                            """,
                                match.id, uid,
                                mouse_data.get('total_movements', 0),
                                mouse_data.get('avg_speed', 0.0),
                                mouse_data.get('linearity_score', 0.0),
                                mouse_data.get('teleport_count', 0),
                                mouse_data.get('micro_jitter_score', 0.0),
                                mouse_data.get('avg_pause_duration', 0.0)
                            )
                            print(f"[Mouse Telemetry] Saved for {uid}: {mouse_data.get('total_movements', 0)} movements, linearity={mouse_data.get('linearity_score', 0):.3f}")
                        except Exception as e:
                            print(f"[Mouse Telemetry] Error saving stats: {e}")
                        finally:
                            if conn_mouse:
                                await db_release(conn_mouse)
                    continue

                if event == "blur":
                    print(f"👁 [Telemetry] Игрок {uid} ({player_color_char}) покинул вкладку (blur).")
                    # Записываем, КОГДА он ушел
                    if player_color_char == 'w':
                        match.white_blur_timestamp = current_time
                    else:
                        match.black_blur_timestamp = current_time

                elif event == "focus":
                    print(f"👁 [Telemetry] Игрок {uid} ({player_color_char}) вернулся (focus).")
                    timestamp_to_check = 0.0

                    if player_color_char == 'w':
                        timestamp_to_check = match.white_blur_timestamp
                    else:
                        timestamp_to_check = match.black_blur_timestamp

                    # Проверка во время партии: сколько своего хода он провёл вне игры
                    from app.core import fairplay_live
                    fairplay_live.on_focus(match, player_color_char, timestamp_to_check, current_time)

                    # Если есть метка времени "ухода"
                    if timestamp_to_check > 0.0:
                        duration = current_time - timestamp_to_check
                        if duration < 0: duration = 0 # На всякий случай

                        # Добавляем длительность к общему счетчику
                        match.total_blur_duration[player_color_char] += duration

                        # Сбрасываем метку времени
                        if player_color_char == 'w':
                            match.white_blur_timestamp = 0.0
                        else:
                            match.black_blur_timestamp = 0.0

                        print(f"👁 [Telemetry] {uid} отсутствовал {duration:.2f} сек. Общее blur-время: {match.total_blur_duration[player_color_char]:.2f} сек.")

                continue # ❗️ Важно, чтобы обработка телеметрии не шла дальше

            else:
                print("[WS] unknown type:", mtype)

    except WebSocketDisconnect:
        print(f"connection closed for {uid}")
    finally:
        # --- ❗️ ВАЖНО: Проверка на отключение игрока ---
        if ws in match.sockets:
            del match.sockets[ws]

        # ✅ ИСПРАВЛЕНИЕ: НЕ запускать таймер если игра уже завершена
        if uid == match.white_tg:
            match.white_connected = False
            if not match.ended and match.is_running:
                if match.white_disconnect_task:
                    match.white_disconnect_task.cancel()
                match.white_disconnect_task = asyncio.create_task(_disconnect_countdown(match, 'white', bot_instance=bot, matches_dict=ACTIVE_MATCHES_IN_MEMORY))
                payload = json.dumps({"type": "opponent_disconnected", "timeout": RECONNECT_GRACE_PERIOD_SEC})
                await broadcast(match, payload, exclude=ws)
        elif uid == match.black_tg:
            match.black_connected = False
            if not match.ended and match.is_running:
                if match.black_disconnect_task:
                    match.black_disconnect_task.cancel()
                match.black_disconnect_task = asyncio.create_task(_disconnect_countdown(match, 'black', bot_instance=bot, matches_dict=ACTIVE_MATCHES_IN_MEMORY))
                payload = json.dumps({"type": "opponent_disconnected", "timeout": RECONNECT_GRACE_PERIOD_SEC})
                await broadcast(match, payload, exclude=ws)


        white_still_here = False; black_still_here = False
        for other_ws, other_uid in match.sockets.items():
            if other_uid == match.white_tg: white_still_here = True
            if other_uid == match.black_tg: black_still_here = True

        match.white_connected = white_still_here
        match.black_connected = black_still_here
        print(f"[WS] Player {uid} ({'white' if uid == match.white_tg else 'black' if uid == match.black_tg else 'spectator'}) disconnected. Remaining: W={white_still_here}, B={black_still_here}")

        # ❗️ НОВОЕ: Если все ушли, выгружаем из памяти
        if not match.sockets and not match.ended:
            # ❗️❗️❗️ ИСПРАВЛЕНИЕ: Перед выгрузкой из кэша, если игрок был в "blur",
            # нужно засчитать время его отсутствия, иначе оно потеряется.
            current_time = time.time()
            if match.white_blur_timestamp > 0.0:
                duration = current_time - match.white_blur_timestamp
                if duration < 0: duration = 0
                match.total_blur_duration['w'] += duration
                match.white_blur_timestamp = 0.0
                print(f"[WS Disconnect] Засчитано {duration:.2f}с blur-времени для White (ушел и не вернулся).")
            if match.black_blur_timestamp > 0.0:
                duration = current_time - match.black_blur_timestamp
                if duration < 0: duration = 0
                match.total_blur_duration['b'] += duration
                match.black_blur_timestamp = 0.0
                print(f"[WS Disconnect] Засчитано {duration:.2f}с blur-времени для Black (ушел и не вернулся).")

            # ❗️ ИЗМЕНЕНИЕ: Добавлен 'await' (для Redis)
            await save_game_state(match.id, match.to_dict())

            if match.id in ACTIVE_MATCHES_IN_MEMORY:
                del ACTIVE_MATCHES_IN_MEMORY[match.id]
            print(f"[WS] Все ушли. Матч {match.id} выгружен из 'горячего' кэша.")

        if match.is_running and not match.ended:
            print(f"[WS] A player disconnected from {match.id}. Pausing main game timer.")
            match.is_running = False
            if match.game_loop_task:
                match.game_loop_task.cancel()
                match.game_loop_task = None

        disconnected_color_to_start_timer = None
        if not match.white_connected and uid == match.white_tg:
            disconnected_color_to_start_timer = 'white'
        elif not match.black_connected and uid == match.black_tg:
            disconnected_color_to_start_timer = 'black'

        if disconnected_color_to_start_timer:
            print(f"[Disconnect] {match.id}: Запускаю {RECONNECT_GRACE_PERIOD_SEC}-сек. таймер для {disconnected_color_to_start_timer}...")
            task = asyncio.create_task(_disconnect_countdown(match, disconnected_color_to_start_timer, bot_instance=bot, matches_dict=ACTIVE_MATCHES_IN_MEMORY))
            if disconnected_color_to_start_timer == 'white':
                match.white_disconnect_task = task
            else:
                match.black_disconnect_task = task
            payload_disconnect = json.dumps({"type": "opponent_disconnected", "timeout": RECONNECT_GRACE_PERIOD_SEC})
            await broadcast(match, payload_disconnect, exclude=ws)

# --- Хэндлеры Вебхука и Админки (теперь ASYNC) ---

@app.post(f"/webhook/{WEBHOOK_SECRET}")
async def tg_webhook(request: Request):
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"ok": True})
    try:
        if "message" in data:
            msg = data["message"]; chat = msg.get("chat", {}).get("id"); text = msg.get("text", "")
            if text and not text.startswith("/"):
                print(f"[WEBHOOK] message chat={chat} text=~'{text}' (Кнопка)")
            else:
                print(f"[WEBHOOK] message chat={chat} text={repr(text)}")
    except Exception:
        pass
    try:
        update = Update.model_validate(data)
        await dp.feed_update(bot, update) # ❗️ await
    except Exception as e:
        print(f"[WEBHOOK] feed_update error:", e)
    return JSONResponse({"ok": True})


# ✅ ИСПРАВЛЕНО: Cleanup каждые 5 минут + лимит размера кэша
async def cleanup_ended_matches():
    MAX_CACHE_SIZE = 100  # Максимум 100 игр в памяти
    while True:
        await asyncio.sleep(300)  # 5 минут
        try:
            to_remove = []

            # 1. Удаляем завершенные игры без подключений
            items_list = list(ACTIVE_MATCHES_IN_MEMORY.items())
            for mid, match in items_list:
                if match.ended and not match.sockets:
                    to_remove.append(mid)

            # 2. Если кэш слишком большой, удаляем старые игры
            cache_size = len(items_list)
            if cache_size > MAX_CACHE_SIZE:
                sorted_matches = sorted(
                    items_list,
                    key=lambda x: x[1].last_move_timestamp
                )
                # Удаляем 20% самых старых
                to_remove.extend([mid for mid, _ in sorted_matches[:cache_size // 5]])

            for mid in to_remove:
                if mid in ACTIVE_MATCHES_IN_MEMORY:
                    await save_game_state(mid, ACTIVE_MATCHES_IN_MEMORY[mid].to_dict())
                    del ACTIVE_MATCHES_IN_MEMORY[mid]

            if to_remove:
                print(f"[Cleanup] Удалено {len(to_remove)} игр из памяти (всего: {len(ACTIVE_MATCHES_IN_MEMORY)})")
        except Exception as e:
            print(f"[Cleanup] Ошибка: {e}")

# Запуск задачи очистки при старте приложения
async def start_background_tasks():
    asyncio.create_task(cleanup_ended_matches())

# Добавление обработчика запуска задач при старте FastAPI
app.add_event_handler("startup", start_background_tasks)