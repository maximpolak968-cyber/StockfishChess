"""
Где сейчас игрок: в приложении или нет.

Каждый запрос Mini App отмечает игрока «в приложении» на ACTIVE_SEC секунд (во время поиска
приложение опрашивает сервер каждые 1–2 с, страница турнира — раз в 10 с). Пока отметка стоит,
бот не дублирует в чат то, что игрок и так видит на экране: очередь, «соперник найден», старт партии.
Если приложение свёрнуто, бот присылает одно короткое сообщение с кнопкой.
"""
ACTIVE_SEC = 25


async def mark(uid) -> None:
    from app.instances import redis
    try:
        await redis.setex(f"app_seen:{uid}", ACTIVE_SEC, "1")
    except Exception:
        pass


async def in_app(uid) -> bool:
    from app.instances import redis
    try:
        return bool(await redis.exists(f"app_seen:{uid}"))
    except Exception:
        return False


def on_game_page(match, uid) -> bool:
    """Игрок открыт на странице этой партии (есть живой сокет)."""
    return any(str(u) == str(uid) for u in getattr(match, "sockets", {}).values())
