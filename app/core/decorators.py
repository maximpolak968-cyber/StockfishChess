
from functools import wraps
from app.core.config import ADMIN_TG_ID

def admin_only(func):
    @wraps(func)
    async def wrapper(message_or_query, *args, **kwargs):
        user_id = message_or_query.from_user.id
        if str(user_id) != ADMIN_TG_ID:
            if hasattr(message_or_query, 'message'):
                await message_or_query.message.answer("❌ У вас нет доступа к этой функции")
            else:
                await message_or_query.answer("❌ У вас нет доступа к этой функции")
            return
        return await func(message_or_query, *args, **kwargs)
    return wrapper
