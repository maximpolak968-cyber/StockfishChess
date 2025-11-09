
from fastapi import Request, HTTPException
from app.core.rate_limiter import RateLimiter
import time

# Глобальные лимиты
global_limiter = RateLimiter(max_requests=100, window_seconds=60)
move_limiter = RateLimiter(max_requests=30, window_seconds=10)

async def rate_limit_middleware(request: Request, call_next):
    """Middleware для глобального rate limiting"""
    client_ip = request.client.host if request.client else "unknown"
    
    # Проверяем глобальный лимит
    if not global_limiter.is_allowed(client_ip):
        raise HTTPException(status_code=429, detail="Too many requests. Please slow down.")
    
    response = await call_next(request)
    return response
