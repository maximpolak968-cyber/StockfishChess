from fastapi import Request
from fastapi.responses import JSONResponse
from app.core.rate_limiter import RateLimiter

# На Render все запросы приходят через прокси: request.client.host — адрес прокси, общий для всех.
# Настоящий адрес дописывает в конец X-Forwarded-For сам прокси; начало заголовка клиент может
# подставить любое (и так обходить лимит), поэтому берём последний адрес.
global_limiter = RateLimiter(max_requests=300, window_seconds=60)
move_limiter = RateLimiter(max_requests=30, window_seconds=10)

_EXEMPT = ("/webhook/", "/web/", "/health", "/favicon.ico", "/api/cryptopay/")


def client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        return fwd.split(",")[-1].strip()
    return request.client.host if request.client else "unknown"


async def rate_limit_middleware(request: Request, call_next):
    """Глобальный лимит запросов на один адрес. Исключение внутри middleware превращалось в 500,
    поэтому отвечаем 429 сами."""
    if not request.url.path.startswith(_EXEMPT) and not global_limiter.is_allowed(client_ip(request)):
        return JSONResponse({"ok": False, "error": "rate_limited"}, status_code=429)
    return await call_next(request)
