
import json
from typing import Optional
from app.core.database import db_connect, db_release

async def log_security_event(
    event_type: str,
    tg_id: Optional[str] = None,
    match_id: Optional[str] = None,
    ip_address: Optional[str] = None,
    user_agent: Optional[str] = None,
    fingerprint: Optional[str] = None,
    details: Optional[dict] = None
):
    """Логирует события безопасности в базу данных."""
    conn = await db_connect()
    try:
        details_json = json.dumps(details) if details else None
        await conn.execute(
            """INSERT INTO security_log 
               (tg_id, match_id, event_type, ip_address, user_agent, fingerprint, details)
               VALUES ($1, $2, $3, $4, $5, $6, $7)""",
            tg_id, match_id, event_type, ip_address, user_agent, fingerprint, details_json
        )
        print(f"[SecurityLog] {event_type}: tg={tg_id}, ip={ip_address}, match={match_id}")
    except Exception as e:
        print(f"[SecurityLog] Ошибка записи лога: {e}")
    finally:
        await db_release(conn)

async def check_suspicious_activity(tg_id: str, event_type: str, time_window_minutes: int = 5) -> int:
    """Проверяет количество событий определенного типа за последние N минут."""
    conn = await db_connect()
    try:
        count = await conn.fetchval(
            """SELECT COUNT(*) FROM security_log 
               WHERE tg_id = $1 AND event_type = $2 
               AND created_at > NOW() - INTERVAL '1 minute' * $3""",
            tg_id, event_type, time_window_minutes
        )
        return count or 0
    except Exception as e:
        print(f"[SecurityLog] Ошибка проверки активности: {e}")
        return 0
    finally:
        await db_release(conn)
