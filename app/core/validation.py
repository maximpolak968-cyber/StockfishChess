
"""
Модуль валидации входных данных
"""

def validate_tg_id(tg_id: str) -> int:
    """
    Валидирует и конвертирует Telegram ID в целое число.
    
    Raises:
        ValueError: если tg_id невалидный
    """
    try:
        tg_id_int = int(tg_id)
        if tg_id_int <= 0:
            raise ValueError(f"Invalid tg_id: {tg_id} (must be positive)")
        return tg_id_int
    except (ValueError, TypeError) as e:
        raise ValueError(f"Invalid tg_id format: {tg_id}") from e

def validate_match_id(match_id: str) -> str:
    """
    Валидирует ID матча.
    
    Raises:
        ValueError: если match_id невалидный
    """
    if not match_id or len(match_id) > 255:
        raise ValueError(f"Invalid match_id: {match_id}")
    return match_id.strip()

def validate_stake(stake_cents: int) -> int:
    """
    Валидирует ставку.
    
    Raises:
        ValueError: если ставка невалидная
    """
    if stake_cents < 0:
        raise ValueError(f"Stake cannot be negative: {stake_cents}")
    if stake_cents > 1000000:  # Максимум $10,000
        raise ValueError(f"Stake too high: {stake_cents}")
    return stake_cents

def validate_rating(rating: int) -> int:
    """Валидирует рейтинг ELO"""
    if rating < 0 or rating > 4000:
        raise ValueError(f"Invalid rating: {rating}")
    return rating

def validate_move_uci(move_uci: str) -> str:
    """Валидирует UCI строку хода"""
    if not move_uci or len(move_uci) < 4 or len(move_uci) > 5:
        raise ValueError(f"Invalid UCI move: {move_uci}")
    return move_uci.strip()

def validate_fen(fen: str) -> str:
    """Валидирует FEN строку"""
    if fen == "startpos":
        return fen
    parts = fen.split()
    if len(parts) < 4:
        raise ValueError(f"Invalid FEN: {fen}")
    return fen.strip()
