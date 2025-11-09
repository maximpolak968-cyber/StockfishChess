
# ❌ ФАЙЛ УДАЛЕН - не используется (print() работает нормально)
# При масштабировании замените на structlog или loguru
import sys
from datetime import datetime

# Создаём логгер
logger = logging.getLogger("chess_bot")
logger.setLevel(logging.DEBUG)

# Форматтер
formatter = logging.Formatter(
    '[%(asctime)s] [%(levelname)s] [%(name)s] %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)

# Консольный хэндлер
console_handler = logging.StreamHandler(sys.stdout)
console_handler.setLevel(logging.INFO)
console_handler.setFormatter(formatter)

# Файловый хэндлер (опционально)
# file_handler = logging.FileHandler('chess_bot.log')
# file_handler.setLevel(logging.DEBUG)
# file_handler.setFormatter(formatter)

logger.addHandler(console_handler)
# logger.addHandler(file_handler)

def get_logger(name: str):
    """Получает логгер для модуля"""
    return logging.getLogger(f"chess_bot.{name}")
