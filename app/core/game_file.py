"""
Партия файлом PGN: открывается в любой шахматной программе (Lichess, ChessBase, SCID).

Внутри Telegram скачать файл со страницы нельзя, поэтому бот присылает его в чат.
Игрок получает ходы и время. Админ — ещё и данные проверки: сколько игрок был вне партии, какой по счёту ход движка,
сколько потеряно. Эти данные игроку не показываются.
"""
import io
import time
from typing import Dict, List, Optional

import chess
import chess.pgn

from app.core.database import db_connect, db_release

PER_HOUR = 20
_sent: Dict[str, List[float]] = {}
ENDS = {"checkmate": "мат", "stalemate": "пат", "resign": "сдача", "draw": "ничья по соглашению", "timeout": "время вышло", "left": "игрок ушёл",
        "noshow": "игрок не подключился"}


def _comment(node, text: str) -> None:
    """python-chess до 2.0 хранит комментарий строкой, с 2.0 — списком."""
    if hasattr(node, "comments"):
        node.comments = [text] if text else []
    else:
        node.comment = text


def _clock(sec: float) -> str:
    s = max(0, int(sec))
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}"


def build(g, moves, names: Dict[str, str], admin: bool) -> Optional[str]:
    game = chess.pgn.read_game(io.StringIO(g["pgn"] or ""))
    if not game or not game.variations:
        return None
    at, res = g["ts_start"], {"white": "1-0", "black": "0-1", "draw": "1/2-1/2"}.get(g["result"], "*")
    h = game.headers
    h.clear()
    who = lambda uid: (names.get(uid) or ("Stockfish" if g["is_bot_game"] else "Игрок")).replace("\\", "").replace('"', "'").replace("\n", " ")
    h["Event"] = "Турнир" if g["tournament_id"] else "Партия с ботом" if g["is_bot_game"] else "Партия на ставку" if g["stake_cents"] else "Рейтинговая партия"
    h["Site"], h["Round"] = "Полночь", "-"
    h["Date"] = at.strftime("%Y.%m.%d") if at else "????.??.??"
    h["White"], h["Black"], h["Result"] = who(g["white_tg_id"]), who(g["black_tg_id"]), res
    if at:
        h["UTCTime"] = at.strftime("%H:%M:%S")
    h["TimeControl"] = f"{g['base_sec'] or 0}+{g['inc_sec'] or 0}"
    if g["end_reason"]:
        h["Termination"] = ENDS.get(g["end_reason"], g["end_reason"])
    h["GameId"] = g["match_id"]
    if admin:
        h["WhiteId"], h["BlackId"] = g["white_tg_id"] or "-", g["black_tg_id"] or "-"
        h["Stake"] = f"{(g['stake_cents'] or 0) / 100:.2f} USD"
    rows = {(m["move_number"], m["color"]): m for m in moves}
    left = {"w": float(g["base_sec"] or 0), "b": float(g["base_sec"] or 0)}
    node, i = game, 0
    while node.variations:
        node = node.variations[0]
        color, m = "wb"[i % 2], rows.get((i // 2 + 1, "wb"[i % 2]))
        nxt = rows.get(((i + 1) // 2 + 1, "wb"[(i + 1) % 2]))
        i += 1
        _comment(node, "")
        if not m:
            continue
        spent = (m["duration_ms"] or 0) / 1000
        left[color] += (g["inc_sec"] or 0) - spent
        parts = [f"[%emt {_clock(round(spent))}]", f"[%clk {_clock(left[color])}]"]
        if admin:
            if nxt and nxt["eval_before"] is not None and abs(nxt["eval_before"]) < 9000:
                ev = nxt["eval_before"] * (1 if color == "b" else -1)      # глазами белых
                parts.insert(0, f"[%eval {ev / 100:.2f}]")
            parts.append(f"{spent:.1f} с")
            if m["away_ms"]:
                parts.append(f"вне партии {m['away_ms'] / 1000:.1f} с")
            if m["cpl"] is not None:
                parts.append("лучший ход движка" if m["best_match"] else "ход из тройки движка" if m["top3"] else "не из тройки движка")
                parts.append("решающая ошибка" if m["cpl"] >= 1000 else f"потеря {m['cpl'] / 100:.2f}")
        tags, words = [x for x in parts if x.startswith("[%")], [x for x in parts if not x.startswith("[%")]
        _comment(node, " ".join(tags + ([", ".join(words)] if words else [])))
    return str(game) + "\n"


async def load(match_id: str, uid: Optional[str], admin: bool):
    conn = await db_connect()
    try:
        g = await conn.fetchrow("SELECT * FROM games WHERE match_id = $1 AND result IS NOT NULL AND ($2::text IS NULL OR $2 IN (white_tg_id, black_tg_id))",
                                (match_id or "").strip(), None if admin else uid)
        if not g:
            return None, None
        moves = await conn.fetch("SELECT * FROM game_moves WHERE match_id = $1 ORDER BY move_id", g["match_id"])
        names = {r["tg_id"]: r["username"] for r in await conn.fetch("SELECT tg_id, username FROM users WHERE tg_id = ANY($1::text[])",
                                                                     [x for x in (g["white_tg_id"], g["black_tg_id"]) if x])}
    finally:
        await db_release(conn)
    return g, build(g, moves, names, admin)


async def send(uid: str, match_id: str, admin: bool = False) -> dict:
    """Собрать файл и прислать в чат с ботом. В ответе и сам текст — чтобы скопировать."""
    g, pgn = await load(match_id, uid, admin)
    if not g:
        return {"ok": False, "error": "not_found"}
    if not pgn:
        return {"ok": False, "error": "empty_game"}
    now = time.time()
    q = _sent[uid] = [t for t in _sent.get(uid, []) if now - t < 3600]
    if len(q) >= PER_HOUR and not admin:
        return {"ok": False, "error": "rate_limited"}
    q.append(now)
    from aiogram.types import BufferedInputFile
    from app.instances import bot
    try:
        await bot.send_document(int(uid), BufferedInputFile(pgn.encode("utf-8"), f"game-{g['match_id']}.pgn"),
                                caption=f"♟ Партия {g['match_id']}. Откройте файл в любой шахматной программе" + (" — в комментариях время и данные проверки." if admin else "."))
    except Exception as e:
        print(f"[PGN] Файл {g['match_id']} не отправлен: {e}")
        return {"ok": True, "sent": False, "pgn": pgn}
    return {"ok": True, "sent": True, "pgn": pgn}


async def info(match_id: str) -> dict:
    """Карточка партии для админа: кто играл, чем кончилось, что с проверкой, жалобами и выплатой."""
    conn = await db_connect()
    try:
        g = await conn.fetchrow(
            """SELECT g.*, uw.username AS wn, ub.username AS bn, q.status AS analysis, q.white_cpl, q.black_cpl, h.status AS hold,
                      (SELECT COUNT(*) FROM reports r WHERE r.match_id = g.match_id) AS reports, (SELECT COUNT(*) FROM game_moves m WHERE m.match_id = g.match_id) AS n
               FROM games g LEFT JOIN users uw ON uw.tg_id = g.white_tg_id LEFT JOIN users ub ON ub.tg_id = g.black_tg_id
               LEFT JOIN analysis_queue q ON q.match_id = g.match_id LEFT JOIN payout_holds h ON h.match_id = g.match_id
               WHERE LOWER(g.match_id) = LOWER($1)""", (match_id or "").strip().lstrip("#"))
    finally:
        await db_release(conn)
    if not g:
        return {"ok": False, "error": "not_found"}
    side = lambda uid, name, cpl, away: {"id": uid, "name": name or ("Stockfish" if g["is_bot_game"] else "Игрок"), "cpl": round(cpl, 1) if cpl is not None else None,
                                         "away_sec": round(away or 0)}
    return {"ok": True, "match_id": g["match_id"], "white": side(g["white_tg_id"], g["wn"], g["white_cpl"], g["total_blur_sec_w"]),
            "black": side(g["black_tg_id"], g["bn"], g["black_cpl"], g["total_blur_sec_b"]), "result": g["result"], "reason": ENDS.get(g["end_reason"], g["end_reason"]),
            "tc": f"{(g['base_sec'] or 0) // 60}+{g['inc_sec'] or 0}", "stake_cents": int(g["stake_cents"] or 0), "tournament": g["tournament_id"] is not None,
            "bot": bool(g["is_bot_game"]), "moves": (g["n"] + 1) // 2, "at": (g["ts_end"] or g["ts_start"]).isoformat() if g["ts_end"] or g["ts_start"] else None,
            "analysis": g["analysis"], "hold": g["hold"], "reports": g["reports"]}
