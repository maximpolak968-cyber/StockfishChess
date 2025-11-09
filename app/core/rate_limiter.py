
from time import time
from typing import Dict

class RateLimiter:
    def __init__(self, max_requests: int, window_seconds: int):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.requests: Dict[str, list] = {}

    def is_allowed(self, key: str) -> bool:
        now = time()
        if key not in self.requests:
            self.requests[key] = [now]
            return True

        # Очищаем старые запросы
        self.requests[key] = [t for t in self.requests[key] if now - t < self.window_seconds]

        if len(self.requests[key]) < self.max_requests:
            self.requests[key].append(now)
            return True
        return False

# Глобальные лимиты
move_limiter = RateLimiter(max_requests=30, window_seconds=10)  # 30 ходов за 10 сек
