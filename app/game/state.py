# app/game/state.py
import asyncio
import time # ❗️ НОВОЕ: Нужно для time.time()
from typing import Dict, Set, Optional
from fastapi import WebSocket

class Match:
    """
    Класс, хранящий в памяти состояние ОДНОГО матча.
    """
    def __init__(self, mid: str, base_sec: int = 600, inc_sec: int = 0):
        self.id = mid
        self.fen = "startpos"
        self.turn = "w"
        self.sockets: Dict[WebSocket, str] = {}
        self.socket_secrets: Dict[WebSocket, str] = {}
        self.ended = False
        self.white_tg: Optional[str] = None
        self.black_tg: Optional[str] = None
        self.pgn: str = ""
        self.base_sec = base_sec
        self.inc_sec = inc_sec
        self.base_ms = base_sec * 1000
        self.inc_ms = inc_sec * 1000
        self.white_time_left_ms = self.base_ms
        self.black_time_left_ms = self.base_ms
        self.last_move_timestamp: float = 0.0
        self.turn_started_at: float = 0.0  # начало текущего хода (для проверки затягивания)
        self.draw_offer_by: Optional[str] = None  # кто предложил ничью (сбрасывается ходом)
        self.bot_level: int = 3  # уровень бота 1–8 (игры с ботом)
        self.is_running = False
        self.game_loop_task: Optional[asyncio.Task] = None
        self.white_connected = False
        self.black_connected = False
        self.white_disconnect_task: Optional[asyncio.Task] = None
        self.black_disconnect_task: Optional[asyncio.Task] = None
        self.move_times = []
        self.stake_locked_white = False
        self.stake_locked_black = False
        self.stake_mutex = asyncio.Lock()  # защищает блокировку ставок от гонки двух сокетов
        self.stake_lock_failed_color: Optional[str] = None
        self.is_bot_game = False  # ✅ НОВОЕ: Флаг игры с ботом

        # --- ❗️ НОВОЕ: Улучшение Анти-Чита (Blur) ---
        # Временная метка, когда игрок ушел. 0.0 = не ушел
        self.white_blur_timestamp: float = 0.0 
        self.black_blur_timestamp: float = 0.0
        # Общий счетчик времени, проведенного вне вкладки (в секундах)
        self.total_blur_duration: Dict[str, float] = {'w': 0.0, 'b': 0.0}
        # --- ❗️ КОНЕЦ ИЗМЕНЕНИЯ ---

    def to_dict(self) -> Dict:
        """Конвертирует важное состояние игры в словарь для сохранения в Replit DB."""
        return {
            "fen": self.fen,
            "turn": self.turn,
            "pgn": self.pgn,
            "white_time": self.white_time_left_ms,
            "black_time": self.black_time_left_ms,
            "last_move_ts": self.last_move_timestamp,
            "turn_started_ts": self.turn_started_at,
            "is_bot_game": self.is_bot_game,  # ✅ НОВОЕ: Сохраняем флаг игры с ботом
            # ❗️ НОВОЕ: Сохраняем общее время "blur"
            "total_blur_w": self.total_blur_duration.get('w', 0.0),
            "total_blur_b": self.total_blur_duration.get('b', 0.0)
        }

    @classmethod
    def from_db_data(cls, mid: str, game_row, store_data: Optional[Dict]):
        """
        Создает объект Match, комбинируя данные из SQLite (game_row)
        и Replit DB (store_data - FEN, время и т.д.)
        """
        match = cls(mid, game_row['base_sec'], game_row['inc_sec'])
        match.white_tg = game_row['white_tg_id']
        match.black_tg = game_row['black_tg_id']
        match.is_bot_game = bool(game_row.get('is_bot_game', False))  # ✅ НОВОЕ: Загружаем флаг игры с ботом
        match.bot_level = int(game_row.get('bot_level') or 3)

        if store_data:
            # Восстанавливаем из Replit DB (игра уже шла)
            match.fen = store_data.get('fen', 'startpos')
            match.turn = store_data.get('turn', 'w')
            match.pgn = store_data.get('pgn', '')
            match.white_time_left_ms = int(store_data.get('white_time', match.base_ms))
            match.black_time_left_ms = int(store_data.get('black_time', match.base_ms))
            match.last_move_timestamp = float(store_data.get('last_move_ts', time.time()))
            match.turn_started_at = float(store_data.get('turn_started_ts') or match.last_move_timestamp)

            # ❗️ НОВОЕ: Загружаем общее время "blur"
            match.total_blur_duration['w'] = float(store_data.get('total_blur_w', 0.0))
            match.total_blur_duration['b'] = float(store_data.get('total_blur_b', 0.0))

            # Сервер перезапускался во время партии: время простоя не списываем с часов игрока, который ходит
            from app.core.game_store import SERVER_STARTED_AT
            if match.last_move_timestamp and match.last_move_timestamp < SERVER_STARTED_AT:
                shift = time.time() - match.last_move_timestamp
                match.last_move_timestamp += shift
                match.turn_started_at = (match.turn_started_at or 0) + shift
        else:
            # Новая игра, FEN и время по умолчанию
            match.last_move_timestamp = time.time()

        return match

# --- ГЛОБАЛЬНЫЕ ПЕРЕМЕННЫЕ УДАЛЕНЫ ---

def get_rating_pool(rating: int) -> str:
    """Определяет "пул" (лигу) игрока по его ELO."""
    if rating < 1400: return "novice"
    elif rating < 1800: return "amateur"
    else: return "advanced"