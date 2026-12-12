import json
import asyncio
import time
from typing import Optional, Dict, Any

# Время запуска процесса: всё, что случилось до него, — простой сервера, его не списываем с часов игроков
SERVER_STARTED_AT = time.time()
# ❗️ НОВОЕ: Импортируем наш redis клиент
from app.instances import redis

# --- Ключи для базы данных Replit ---
# Мы используем префиксы, чтобы не путать данные
KEY_MATCH_PREFIX = "match:" 
KEY_RATING_PREFIX = "rating:" 
KEY_WAITING_POOL = "waiting_pool"

# ❗️ ИЗМЕНЕНИЕ: Весь файл теперь АСИНХРОННЫЙ (async)

# --- Утилиты ---

async def clear_all_game_data():
    """
    ❗️ ИЗМЕНЕНИЕ: ОЧИЩАЕТ КРИТИЧНЫЕ ДАННЫЕ (БЕЗ 'KEYS *').
    Мы не используем 'KEYS *', так как Upstash (и другие) это блокируют.
    Мы просто чистим пул ожидания.
    """
    print("[GameStore/Redis] Очистка старых данных из Redis...")
    try:
        # Очистка очереди (САМОЕ ВАЖНОЕ)
        await redis.delete(KEY_WAITING_POOL)
        print("[GameStore/Redis] ...Очередь поиска (waiting_pool) очищена.")

        # Мы НЕ будем использовать 'KEYS *'
        print("[GameStore/Redis] Очистка 'match:*' и 'rating:*' пропущена (для совместимости с Upstash).")

        print("[GameStore/Redis] Очистка завершена.")

    except Exception as e:
        print(f"!!! [GameStore/Redis] Ошибка при очистке Redis: {e}")
        print("[GameStore/Redis] Приложение продолжит работу без очистки старых данных.")


# --- Управление Игрой (Замена 'matches = {}') ---

async def save_game_state(mid: str, match_data: Dict[str, Any]):
    """Сохраняет текущее состояние игры (FEN, PGN, время) в Redis."""
    max_retries = 3
    for attempt in range(max_retries):
        try:
            key = f"{KEY_MATCH_PREFIX}{mid}"
            # Используем pipeline для батчинга
            pipe = redis.pipeline()
            pipe.set(key, json.dumps(match_data), ex=3600)
            await pipe.execute()
            break
        except Exception as e:
            if attempt < max_retries - 1:
                print(f"❗️ Redis retry {attempt + 1}/{max_retries}: {e}")
                await asyncio.sleep(0.1 * (attempt + 1))
            else:
                print(f"❗️ Ошибка сохранения в Redis после {max_retries} попыток: {e}")
    # Копия в Postgres: Redis может потерять данные (перезапуск, бесплатный тариф), партия не должна начинаться заново
    try:
        from app.core.database import db_connect, db_release
        conn = await db_connect()
        try:
            await conn.execute("UPDATE games SET live_state = $1, fen = $2 WHERE match_id = $3 AND result IS NULL",
                               json.dumps(match_data), match_data.get("fen") or "startpos", mid)
        finally:
            await db_release(conn)
    except Exception as e:
        print(f"❗️ Ошибка сохранения копии партии {mid} в БД: {e}")

async def load_game_state(mid: str) -> Optional[Dict[str, Any]]:
    """Загружает состояние игры из Redis."""
    try:
        key = f"{KEY_MATCH_PREFIX}{mid}"
        json_data = await redis.get(key)
        if json_data:
            return json.loads(json_data)
    except Exception as e:
        print(f"❗️ Ошибка чтения из Redis (load_game_state): {e}")
    # В Redis нет — берём копию из Postgres
    try:
        from app.core.database import db_connect, db_release
        conn = await db_connect()
        try:
            raw = await conn.fetchval("SELECT live_state FROM games WHERE match_id = $1 AND result IS NULL", mid)
        finally:
            await db_release(conn)
        if raw:
            print(f"[GameStore] Партия {mid} восстановлена из копии в БД")
            return json.loads(raw) if isinstance(raw, str) else dict(raw)
    except Exception as e:
        print(f"❗️ Ошибка чтения копии партии {mid} из БД: {e}")
    return None

async def delete_game_state(mid: str):
    """Удаляет игру из Redis (когда она завершена)."""
    try:
        key = f"{KEY_MATCH_PREFIX}{mid}"
        await redis.delete(key)
    except Exception as e:
        print(f"❗️ Ошибка удаления из Redis (delete_game_state): {e}")

# --- Управление Очередью (Замена 'waiting_pools = {}') ---

async def save_waiting_pool(pool_data: Dict[str, Any]):
    """Сохраняет ВЕСЬ словарь waiting_pools в Redis."""
    try:
        await redis.set(KEY_WAITING_POOL, json.dumps(pool_data))
    except Exception as e:
        print(f"❗️ Ошибка сохранения в Redis (save_waiting_pool): {e}")

async def load_waiting_pool() -> Dict[str, Any]:
    """Загружает ВЕСЬ словарь waiting_pools из Redis."""
    try:
        json_data = await redis.get(KEY_WAITING_POOL)
        if json_data:
            return json.loads(json_data)
        return {} # Возвращаем пустой словарь, если ничего нет
    except Exception as e:
        print(f"❗️ Ошибка чтения из Redis (load_waiting_pool): {e}")
        return {}

# --- Кэширование Рейтингов ---

async def get_cached_rating(tg_id: str) -> Optional[int]:
    """Пытается получить рейтинг из кэша Redis."""
    try:
        key = f"{KEY_RATING_PREFIX}{tg_id}"
        rating = await redis.get(key)
        if rating is not None:
            return int(rating)
        return None
    except Exception as e:
        print(f"❗️ Ошибка кэша Redis (get_cached_rating): {e}")
        return None

async def set_cached_rating(tg_id: str, rating: int):
    """Сохраняет рейтинг в кэш Redis."""
    try:
        key = f"{KEY_RATING_PREFIX}{tg_id}"
        # ❗️ ИЗМЕНЕНИЕ: Кэш рейтинга на 10 минут
        await redis.set(key, rating, ex=600)
    except Exception as e:
        print(f"❗️ Ошибка кэша Redis (set_cached_rating): {e}")

async def delete_cached_rating(tg_id: str):
    """Удаляет рейтинг из кэша (когда он обновляется)."""
    try:
        key = f"{KEY_RATING_PREFIX}{tg_id}"
        await redis.delete(key)
    except Exception as e:
        print(f"❗️ Ошибка кэша Redis (delete_cached_rating): {e}")

# --- Управление предложениями реванша ---

KEY_REMATCH_OFFER_PREFIX = "rematch:offer:"
KEY_REMATCH_BY_USER_PREFIX = "rematch:by_user:"
REMATCH_OFFER_TTL = 300  # 5 минут

async def create_rematch_offer(offer_id: str, match_id: str, creator_id: str, opponent_id: str, stake_cents: int) -> bool:
    """Создает предложение реванша в Redis с TTL 5 минут."""
    try:
        import time
        offer_data = {
            "offer_id": offer_id,
            "match_id": match_id,
            "creator_id": creator_id,
            "opponent_id": opponent_id,
            "stake_cents": stake_cents,
            "status": "pending",
            "created_at": int(time.time()),
            "expires_at": int(time.time()) + REMATCH_OFFER_TTL
        }

        key = f"{KEY_REMATCH_OFFER_PREFIX}{offer_id}"
        creator_key = f"{KEY_REMATCH_BY_USER_PREFIX}{creator_id}"
        opponent_key = f"{KEY_REMATCH_BY_USER_PREFIX}{opponent_id}"

        await redis.set(key, json.dumps(offer_data), ex=REMATCH_OFFER_TTL)
        await redis.set(creator_key, offer_id, ex=REMATCH_OFFER_TTL)
        await redis.set(opponent_key, offer_id, ex=REMATCH_OFFER_TTL)

        print(f"[Rematch] Создано предложение {offer_id}: {creator_id} -> {opponent_id}, ставка ${stake_cents/100:.2f}")
        return True
    except Exception as e:
        print(f"❗️ Ошибка создания rematch offer: {e}")
        return False

async def get_rematch_offer(offer_id: str) -> Optional[Dict[str, Any]]:
    """Получает предложение реванша по ID."""
    try:
        key = f"{KEY_REMATCH_OFFER_PREFIX}{offer_id}"
        json_data = await redis.get(key)
        if json_data:
            offer = json.loads(json_data)
            import time
            if offer.get("expires_at", 0) < int(time.time()):
                await delete_rematch_offer(offer_id, offer.get("creator_id"), offer.get("opponent_id"))
                return None
            return offer
        return None
    except Exception as e:
        print(f"❗️ Ошибка получения rematch offer: {e}")
        return None

async def update_rematch_offer(offer_id: str, stake_cents: int, new_creator_id: str) -> bool:
    """Обновляет предложение реванша (для counter-offer)."""
    try:
        offer = await get_rematch_offer(offer_id)
        if not offer:
            return False

        import time
        offer["stake_cents"] = stake_cents
        offer["last_actor"] = new_creator_id
        offer["created_at"] = int(time.time())
        offer["expires_at"] = int(time.time()) + REMATCH_OFFER_TTL

        key = f"{KEY_REMATCH_OFFER_PREFIX}{offer_id}"
        await redis.set(key, json.dumps(offer), ex=REMATCH_OFFER_TTL)

        print(f"[Rematch] Обновлено предложение {offer_id}: новая ставка ${stake_cents/100:.2f}")
        return True
    except Exception as e:
        print(f"❗️ Ошибка обновления rematch offer: {e}")
        return False

async def delete_rematch_offer(offer_id: str, creator_id: str = None, opponent_id: str = None):
    """Удаляет предложение реванша и связанные индексы."""
    try:
        key = f"{KEY_REMATCH_OFFER_PREFIX}{offer_id}"

        if not creator_id or not opponent_id:
            offer = await get_rematch_offer(offer_id)
            if offer:
                creator_id = offer.get("creator_id")
                opponent_id = offer.get("opponent_id")

        await redis.delete(key)
        if creator_id:
            await redis.delete(f"{KEY_REMATCH_BY_USER_PREFIX}{creator_id}")
        if opponent_id:
            await redis.delete(f"{KEY_REMATCH_BY_USER_PREFIX}{opponent_id}")

        print(f"[Rematch] Удалено предложение {offer_id}")
    except Exception as e:
        print(f"❗️ Ошибка удаления rematch offer: {e}")

async def get_user_rematch_offer(tg_id: str) -> Optional[str]:
    """Получает ID активного предложения реванша для пользователя."""
    try:
        key = f"{KEY_REMATCH_BY_USER_PREFIX}{tg_id}"
        offer_id = await redis.get(key)
        if offer_id:
            offer = await get_rematch_offer(offer_id)
            if offer:
                return offer_id
        return None
    except Exception as e:
        print(f"❗️ Ошибка получения user rematch offer: {e}")
        return None