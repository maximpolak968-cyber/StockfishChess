import json
import uuid
import hashlib
import chess
import time
import asyncio
import datetime
from typing import Optional, Dict
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request, Query
from fastapi.responses import JSONResponse, FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from aiogram.types import Update, InlineKeyboardMarkup, InlineKeyboardButton

# Импорт из app.instances
from app.instances import app, bot, dp, redis as redis_client 

# Импорты из других частей приложения
from app.core.config import WEBHOOK_SECRET, ADMIN_API_TOKEN, RECONNECT_GRACE_PERIOD_SEC, PUBLIC_BASE
from app.core.database import db_connect, db_release, get_rating
from app.core.wallet import wallet_lock
# ❗️ ИЗМЕНЕНИЕ: Функции Redis теперь async
from app.core.game_store import load_game_state, save_game_state, delete_game_state
from app.game.state import Match 
from app.game.logic import (
# ❗️ ИЗМЕНЕНИЕ: Импортируем 'load_match_from_db' отсюда
load_match_from_db, game_loop, _disconnect_countdown, 
_finalize_game, _check_for_stalling, _apply_stalling_penalty, broadcast
)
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
app.mount("/static", StaticFiles(directory="static"), name="static")
app.mount("/web/static", StaticFiles(directory="app/web/static"), name="web_static")

# --- Статические и Health-Check роуты ---


@app.get("/api/match_info/{mid}")
async def get_match_info(mid: str):
    """Возвращает информацию о матче (нужно для frontend перед WebSocket подключением)"""
    try:
        from app.core.config import TURNSTILE_SITE_KEY
        
        # Загружаем матч из БД
        game_row = await load_match_from_db(mid)
        
        if not game_row:
            print(f"[API] match_info: Match {mid} not found")
            return JSONResponse({"error": "Match not found"}, status_code=404)
        
        is_bot_game = game_row.get('is_bot_game', False)
        black_tg_id = game_row.get('black_tg_id')
        
        print(f"[API] match_info {mid}: is_bot_game={is_bot_game}, black_tg_id={black_tg_id}")
        
        return JSONResponse({
            "success": True,
            "is_bot_game": is_bot_game,
            "sitekey": TURNSTILE_SITE_KEY
        })
    except Exception as e:
        print(f"[API] match_info error: {e}")
        return JSONResponse({"error": str(e)}, status_code=500)

@app.post("/api/verify_turnstile")
async def verify_turnstile(request: Request):
    """Проверяет Cloudflare Turnstile токен и сохраняет результат в Redis"""
    try:
        from app.core.config import TURNSTILE_SECRET_KEY
        import aiohttp

        data = await request.json()
        turnstile_token = data.get("token")
        match_id = data.get("mid")
        auth_token = data.get("authToken")

        if not turnstile_token or not match_id or not auth_token:
            return JSONResponse({"success": False, "error": "Missing parameters"}, status_code=400)

        # Проверяем токен через Cloudflare API
        async with aiohttp.ClientSession() as session:
            verify_url = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
            payload = {
                "secret": TURNSTILE_SECRET_KEY,
                "response": turnstile_token,
                "remoteip": request.client.host if request.client else None
            }

            async with session.post(verify_url, json=payload) as resp:
                result = await resp.json()

                if result.get("success"):
                    # Сохраняем метку что капча пройдена (на 5 минут)
                    captcha_key = f"captcha_passed:{match_id}:{auth_token}"
                    await redis_client.setex(captcha_key, 300, "1")
                    return JSONResponse({"success": True})
                else:
                    error_codes = result.get("error-codes", [])
                    print(f"[Turnstile] Verification failed: {error_codes}")
                    return JSONResponse({"success": False, "error": "Verification failed", "error-codes": error_codes}, status_code=400)

    except Exception as e:
        print(f"[Turnstile] Error: {e}")
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)

@app.get("/")
async def root(): 
    return {"ok": True, "msg": "Chess bot is up"}

@app.get("/health")
async def health(): 
    return {"ok": True}

@app.get("/static/ping")
async def static_ping(): 
    return PlainTextResponse("static ok")

@app.get("/favicon.ico")
async def favicon():
    return FileResponse("static/favicon.ico")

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
                stored_uid: Optional[str] = Query(None)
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
            await ws.send_text(json.dumps({"type": "error", "message": "match_not_found_in_db"}))
            await ws.close()
            return

        # 3. Загружаем "динамические" данные из Redis (FEN, PGN, время)
        # ❗️ ИЗМЕНЕНИЕ: Добавлен 'await' (для Redis)
        store_data = await load_game_state(mid) 

        # 4. Собираем объект Match
        match = Match.from_db_data(mid, game_row, store_data)

        if game_row['result']: # Проверяем 'result' из game_row
            match.ended = True # Помечаем как завершенную
            print(f"[WS] {mid} - это завершенная игра.")
        else:
            # 5. Добавляем в "горячий" кэш
            ACTIVE_MATCHES_IN_MEMORY[mid] = match
            print(f"[WS Load] Матч {mid} загружен и добавлен в 'горячий' кэш.")

    # --- АУТЕНТИФИКАЦИЯ ПО ТОКЕНУ ---
    uid = None
    my_color = None

    # ✅ КАПЧА: Проверяем что капча пройдена (для новых игроков)
    # ⚠️ ИСКЛЮЧЕНИЕ: Пропускаем капчу для BOT игр И для Replit dev-доменов (временно)
    is_replit_dev = "replit.dev" in (ws.url.hostname if hasattr(ws, 'url') else "")
    
    if token and not stored_uid and not match.is_bot_game and not is_replit_dev:  # Первый вход требует капчу
        captcha_key = f"captcha_passed:{mid}:{token}"
        captcha_passed = await redis_client.get(captcha_key)
        
        # Redis может вернуть bytes или str
        if isinstance(captcha_passed, bytes):
            captcha_passed = captcha_passed.decode()

        if not captcha_passed:
            print(f"[SECURITY] Captcha not passed for token {token[:8]}...")
            await ws.send_text(json.dumps({"type": "error", "message": "Please complete captcha first"}))
            await ws.close()
            return

        # Удаляем одноразовую метку капчи
        await redis_client.delete(captcha_key)
    
    # ✅ Логирование пропуска капчи
    if is_replit_dev:
        print(f"[SECURITY] Captcha skipped for Replit dev domain")
    
    # ✅ BOT GAMES: Логирование пропуска капчи
    if match.is_bot_game and token and not stored_uid:
        print(f"[SECURITY] Captcha skipped for bot game {mid}")

    # ✅ Проверяем лимит попыток подключения (пропускаем для bot игр)
    if (token or stored_uid) and not match.is_bot_game:
        connect_key = f"captcha_attempts:{mid}:{stored_uid or token}"
        attempts = await redis_client.incr(connect_key)
        if attempts == 1:
            await redis_client.expire(connect_key, 300)

        if attempts > 10:
            print(f"[SECURITY] Too many connection attempts from {stored_uid or token}")
            await ws.send_text(json.dumps({"type": "error", "message": "Too many attempts. Please try again later."}))
            await ws.close()
            return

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
    elif stored_uid: # ❗️❗️❗️ ИСПРАВЛЕНИЕ: Логика реконнекта имеет ПРИОРИТЕТ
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
                        await conn.execute("UPDATE games SET white_token = NULL WHERE match_id = $1", mid)
                    else:
                        uid = game_row_auth['black_tg_id']
                        my_color = 'b'
                        await conn.execute("UPDATE games SET black_token = NULL WHERE match_id = $1", mid)

                    print(f"[WS Auth] Игрок {uid} (цвет: {my_color}) успешно вошел по токену в матч {mid}.")
                else:
                    print(f"[WS Auth] Неверный или устаревший токен для матча {mid}.")
        except Exception as e:
            print(f"[WS Auth] Ошибка БД при проверке токена: {e}")
        finally:
            await db_release(conn)

    else:
        print(f"[WS Auth] Подключение без токена к {mid} (наблюдатель).")

    if not uid:
        uid = f"spectator_{uuid.uuid4().hex[:4]}"
        my_color = None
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
                    black_name, black_rating = "🤖 Stockfish Bot", 1500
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

        return ({"name": white_name, "rating": white_rating}, {"name": black_name, "rating": black_rating})

    white_player_snap, black_player_snap = await get_player_details(match) # ❗️ await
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
        "is_bot_game": getattr(match, 'is_bot_game', False) # Передаем флаг bot игры
    },
    "my_color": my_color, 
    "token": socket_secret_token,
    "uid_for_storage": uid, # ❗️❗️❗️ ИСПРАВЛЕНИЕ: Отправляем UID для реконнекта
    "white_player": white_player_snap,
    "black_player": black_player_snap
    }))

    async def _try_lock_stakes():
        """Асинхронная функция."""
        conn = await db_connect()
        try:
            # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1'
            row = await conn.fetchrow("SELECT stake_cents FROM games WHERE match_id=$1", match.id)
            if not row: return

            stake = int(row['stake_cents'] or 0)
            if stake <= 0: return
            if match.stake_locked_white and match.stake_locked_black: return
            if not (match.white_tg and match.black_tg): return

            # ✅ ИСПРАВЛЕНИЕ: Блокируем средства только один раз при подключении обоих игроков
            if not match.stake_locked_white:
                try:
                    await wallet_lock(match.white_tg, stake, match.id, "stake_lock") # ❗️ await
                    match.stake_locked_white = True
                except Exception as e:
                    print(f"[WALLET] Не удалось залочить ставку у белых: {e}")
                    await ws.send_text(json.dumps({"type":"error","message":"insufficient_funds_white"}))
                    return
            if not match.stake_locked_black:
                try:
                    await wallet_lock(match.black_tg, stake, match.id, "stake_lock") # ❗️ await
                    match.stake_locked_black = True
                except Exception as e:
                    print(f"[WALLET] Не удалось залочить ставку у черных: {e}")
                    await ws.send_text(json.dumps({"type":"error","message":"insufficient_funds_black"}))
                    return
            print(f"[WALLET] Ставки залочены для матча {match.id}: {stake}c x2")
        except Exception as e:
            print(f"[WALLET] Ошибка try_lock_stakes: {e}")
        finally:
            await conn.close()

    # ❗️❗️❗️ НАЧАЛО ИСПРАВЛЕНИЯ ❗️❗️❗️
    if match.white_connected and match.black_connected:
        await _try_lock_stakes() # ❗️ await

        if not match.is_running and not match.ended:
            match.is_running = True
            if not match.game_loop_task or match.game_loop_task.done():
                match.last_move_timestamp = time.time()
                match.game_loop_task = asyncio.create_task(game_loop(match, bot_instance=bot, matches_dict=ACTIVE_MATCHES_IN_MEMORY))
                print(f"[WS Start] Оба игрока на месте. (Пере)запускаем игровой таймер {match.id}")

        # ❗️ ИСПРАВЛЕНИЕ: Этот блок теперь ВНУТРИ 'if'
        white_player, black_player = await get_player_details(match) # ❗️ await
        payload_resume = json.dumps({
        "type": "game_resume",
        "white_player": white_player,
        "black_player": black_player,
        "white_time": match.white_time_left_ms,
        "black_time": match.black_time_left_ms,
        "fen": match.fen,
        "turn": match.turn
        }) 
        await broadcast(match, payload_resume)

    elif match.white_connected and not match.black_connected:
        if not match.black_disconnect_task or match.black_disconnect_task.done():
            print(f"[WS Wait] {match.id}: Белые ждут. Запускаю 60-сек таймер для Черных.")
            match.black_disconnect_task = asyncio.create_task(_disconnect_countdown(match, 'black', bot_instance=bot, matches_dict=ACTIVE_MATCHES_IN_MEMORY))
        await ws.send_text(json.dumps({"type": "opponent_disconnected", "timeout": RECONNECT_GRACE_PERIOD_SEC}))
    # ❗️❗️❗️ КОНЕЦ ИСПРАВЛЕНИЯ ❗️❗️❗️

    elif not match.white_connected and match.black_connected:
        if not match.white_disconnect_task or match.white_disconnect_task.done():
            print(f"[WS Wait] {match.id}: Черные ждут. Запускаю 60-сек таймер для Белых.")
            match.white_disconnect_task = asyncio.create_task(_disconnect_countdown(match, 'white', bot_instance=bot, matches_dict=ACTIVE_MATCHES_IN_MEMORY))
        await ws.send_text(json.dumps({"type": "opponent_disconnected", "timeout": RECONNECT_GRACE_PERIOD_SEC}))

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

            # ❗️ ИЗМЕНЕНИЕ: Добавлен расчет времени на сервере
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

                new_server_fen = ""
                new_server_turn = ""
                board_for_game_over_check = None
                try:
                    board = chess.Board()
                    if match.fen == "startpos": board.set_fen(chess.STARTING_FEN)
                    else: board.set_fen(match.fen)

                    move_uci = f"{move_from}{move_to}{data.get('promotion', '')}"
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
                    
                    # Сравниваем только первые 4 поля FEN (позиция, очередь, рокировка, взятие на проходе)
                    expected_fen_short = ' '.join(expected_fen.split()[:4])
                    client_fen_short = ' '.join(client_fen.split()[:4]) if client_fen else ''
                    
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
                        # ✅ ИСПОЛЬЗУЕМ ТОЛЬКО СЕРВЕРНОЕ ВРЕМЯ (игнорируем клиент)
                        match.move_times.append({
                        "match_id": match.id, "tg_id": match.sockets.get(ws),
                        "color": 'w' if is_white_move else 'b',
                        "move_number": move_number, "move_san": san_move,
                        "duration_ms": int(server_elapsed_since_last_move)
                        })
                    except Exception as e: 
                        print(f"[MoveTime] Ошибка: {e}")
                except Exception as e:
                    print(f"[Move PGN Build Error / Illegal?] {e}.")
                    await ws.close(code=1008, reason="Illegal or invalid move")
                    break

                match.fen = new_server_fen
                match.turn = new_server_turn

                # ❗️ ИЗМЕНЕНИЕ: Добавлен 'await' (для Redis)
                await save_game_state(match.id, match.to_dict())

                conn = await db_connect()
                try:
                    # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1, $2, $3'
                    await conn.execute("UPDATE games SET pgn=$1, fen=$2 WHERE match_id=$3", match.pgn, match.fen, match.id)
                except Exception as e:
                    print(f"[WS Move] Ошибка обновления PGN в БД: {e}")
                finally:
                    await conn.close()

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
                    "promotion": data.get('promotion', 'q'),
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
                                await conn.close()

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

                # Отправляем предложение ничьи только через WebSocket (показываем модальное окно в игре)
                payload = json.dumps({"type": "draw_offer"})
                await broadcast(match, payload, exclude=ws)

            elif mtype == "draw_accept":
                if not is_player: continue
                if match.ended:
                    await ws.send_text(json.dumps({"type": "ended", "reason": "already"}))
                    continue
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

                # Отправляем сопернику, что предложение ничьей отклонено
                payload = json.dumps({"type": "draw_declined"})
                await broadcast(match, payload, exclude=ws)

            elif mtype == "rematch_start_fsm": # ✅ ИЗМЕНЕНО (было rematch_request)
                if not is_player: continue
                if not match.ended:
                    await ws.send_text(json.dumps({"type": "error", "message": "Game not ended yet"}))
                    continue

                # ✅ НОВАЯ ЛОГИКА: Запускаем FSM-диалог в Telegram

                # 1. Определяем ID оппонента
                opponent_id = None
                if uid == match.white_tg:
                    opponent_id = match.black_tg
                elif uid == match.black_tg:
                    opponent_id = match.white_tg

                if not opponent_id or opponent_id == "BOT":
                    await ws.send_text(json.dumps({"type": "error", "message": "Cannot rematch this opponent"}))
                    continue

                # 2. Отправляем игроку (который нажал кнопку) сообщение
                #    с той же FSM-кнопкой, что и после игры
                try:
                    kb = InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(
                            text="♟️ Настроить реванш", 
                            callback_data=f"rematch_from_bot:{match.id}:{opponent_id}"
                        )
                    ]])
                    await bot.send_message(
                        int(uid), 
                        "Вы запросили реванш из игры. Пожалуйста, настройте ставку:",
                        reply_markup=kb
                    )

                    # 3. Уведомляем клиента, что FSM запущен
                    await ws.send_text(json.dumps({"type": "rematch_fsm_started"}))

                except Exception as e:
                    print(f"[Rematch FSM] Ошибка отправки сообщения в Telegram: {e}")
                    await ws.send_text(json.dumps({"type": "error", "message": "Failed to start rematch flow. Try from Telegram bot."}))

                continue # Заканчиваем обработку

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
                                await conn_mouse.close()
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
        if ws in match.sockets: del match.sockets[ws]
        if ws in match.socket_secrets: del match.socket_secrets[ws]

        disconnected_player_color = None
        if uid == match.white_tg:
            disconnected_player_color = 'white'
        elif uid == match.black_tg:
            disconnected_player_color = 'black'

        white_still_here = False; black_still_here = False
        for other_ws, other_uid in match.sockets.items():
            if other_uid == match.white_tg: white_still_here = True
            if other_uid == match.black_tg: black_still_here = True

        match.white_connected = white_still_here
        match.black_connected = black_still_here
        print(f"[WS] Player {uid} ({disconnected_player_color or 'spectator'}) disconnected. Remaining: W={white_still_here}, B={black_still_here}")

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
        if not match.white_connected and disconnected_player_color == 'white':
            disconnected_color_to_start_timer = 'white'
        elif not match.black_connected and disconnected_player_color == 'black':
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

def _is_http_admin(request: Request) -> bool:
    """(Без изменений) Проверяет X-Admin-Token для debug-роутов."""
    if not ADMIN_API_TOKEN:
        return False
    token = request.headers.get("X-Admin-Token", "")
    return bool(token) and token == ADMIN_API_TOKEN

@app.get("/debug/webhook/info")
async def debug_webhook_info(request: Request):
    if not _is_http_admin(request):
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
    info = await bot.get_webhook_info() # ❗️ await
    return JSONResponse(info.model_dump())

@app.get("/debug/webhook/reset")
async def debug_webhook_reset(request: Request):
    if not _is_http_admin(request):
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
    try:
        await bot.delete_webhook(drop_pending_updates=False) # ❗️ await
        await bot.set_webhook(f"{PUBLIC_BASE}/webhook/{WEBHOOK_SECRET}") # ❗️ await
        info = await bot.get_webhook_info() # ❗️ await
        return JSONResponse({"ok": True, "reset": True, "info": info.model_dump()})
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)})

# ✅ ИСПРАВЛЕНО: Cleanup каждые 5 минут + лимит размера кэша
async def cleanup_ended_matches():
    MAX_CACHE_SIZE = 100  # Максимум 100 игр в памяти
    while True:
        await asyncio.sleep(300)  # 5 минут (было 30)
        try:
            to_remove = []
            
            # 1. Удаляем завершенные игры без подключений
            for mid, match in ACTIVE_MATCHES_IN_MEMORY.items():
                if match.ended and not match.sockets:
                    to_remove.append(mid)
            
            # 2. Если кэш слишком большой, удаляем старые игры
            if len(ACTIVE_MATCHES_IN_MEMORY) > MAX_CACHE_SIZE:
                sorted_matches = sorted(
                    ACTIVE_MATCHES_IN_MEMORY.items(),
                    key=lambda x: x[1].last_move_timestamp
                )
                # Удаляем 20% самых старых
                to_remove.extend([mid for mid, _ in sorted_matches[:MAX_CACHE_SIZE // 5]])
            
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