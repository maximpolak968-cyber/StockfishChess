"""
Задачи: три на каждый день и тренировка с тренером.

Задачи дня — лёгкая, средняя и трудная, у всех одинаковые, новые в полночь по Москве. Их каждый день
составляет сам сервер (puzzle_factory.py). Если свежих не хватило, берём из набора app/data/puzzles.json —
там задачи из настоящих партий, проверенные движком (tools/make_puzzles.py).

Тренировка — дорожка из того же набора: главы по темам (вилка, связка, мат…), от лёгких к трудным.
Следующая клетка открывается, когда пройдена предыдущая. Звёзды: 3 — сам и без ошибок, меньше — с ошибками
или подсказками, 0 — посмотрел решение.

Ответ проверяет сервер, решение заранее в приложение не отправляется. На неверный ход тренер показывает,
чем ответит соперник (coach.py). Денег за задачи нет.
"""
import datetime
import hashlib
import json
import os
from functools import lru_cache
from typing import Dict, List, Optional, Tuple

import chess

from app.core import coach
from app.core.database import db_connect, db_release

PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "puzzles.json")
LEVELS = ("easy", "medium", "hard")
MSK = datetime.timezone(datetime.timedelta(hours=3))
EPOCH = datetime.date(2026, 12, 1)
CHAPTER = 8


async def ensure_schema(conn):
    from app.core import puzzle_factory
    await puzzle_factory.ensure_schema(conn)
    await conn.execute("""CREATE TABLE IF NOT EXISTS puzzle_progress (
        tg_id TEXT NOT NULL, day DATE NOT NULL, n SMALLINT NOT NULL, puzzle_id TEXT NOT NULL,
        step SMALLINT NOT NULL DEFAULT 0, mistakes INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'open',
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), PRIMARY KEY (tg_id, day, n))""")
    await conn.execute("ALTER TABLE puzzle_progress ADD COLUMN IF NOT EXISTS hints INTEGER NOT NULL DEFAULT 0")
    await conn.execute("""CREATE TABLE IF NOT EXISTS trainer_progress (
        tg_id TEXT NOT NULL, puzzle_id TEXT NOT NULL, step SMALLINT NOT NULL DEFAULT 0, mistakes INTEGER NOT NULL DEFAULT 0,
        hints INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'open', stars SMALLINT, updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (tg_id, puzzle_id))""")


@lru_cache(maxsize=1)
def _items() -> List[dict]:
    with open(PATH, encoding="utf-8") as f:
        return json.load(f)


@lru_cache(maxsize=1)
def _pool() -> Dict[str, List[dict]]:
    """Порядок перемешан, но постоянен: одна и та же задача не вернётся, пока не пройдут все."""
    order = lambda x: hashlib.sha1(("order" + x["id"]).encode()).hexdigest()
    return {lv: sorted((x for x in _items() if x["level"] == lv), key=order) for lv in LEVELS}


def today(now: Optional[datetime.datetime] = None) -> datetime.date:
    return (now or datetime.datetime.now(datetime.timezone.utc)).astimezone(MSK).date()


def spare(day: datetime.date) -> List[dict]:
    """Задачи из готового набора — на день, когда свежих не хватило."""
    i, pool = (day - EPOCH).days, _pool()
    return [pool[lv][i % len(pool[lv])] for lv in LEVELS]


async def of_day(conn, day: datetime.date) -> List[dict]:
    """Задачи дня. Выбираются один раз и до полуночи не меняются."""
    read = lambda rows: [json.loads(r["data"]) if isinstance(r["data"], str) else r["data"] for r in rows]
    sql = "SELECT data FROM puzzle_days WHERE day = $1 ORDER BY n"
    got = read(await conn.fetch(sql, day))
    if len(got) == len(LEVELS):
        return got
    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext('puzzle_day'))")
        got = read(await conn.fetch(sql, day))
        if len(got) == len(LEVELS):
            return got
        out = []
        for n, (lv, old) in enumerate(zip(LEVELS, spare(day))):
            fresh = await conn.fetchval(
                """UPDATE puzzles SET used_on = $2 WHERE id = (
                       SELECT id FROM puzzles WHERE level = $1 AND used_on IS NULL ORDER BY created_at, id LIMIT 1) RETURNING data""", lv, day)
            p = (json.loads(fresh) if isinstance(fresh, str) else fresh) or old
            await conn.execute("INSERT INTO puzzle_days (day, n, data) VALUES ($1, $2, $3::jsonb) ON CONFLICT (day, n) DO UPDATE SET data = $3::jsonb",
                               day, n, json.dumps(p))
            out.append(p)
        return out


def _board(p: dict, step: int) -> chess.Board:
    """Позиция после step верных ходов игрока и ответов на них."""
    b = chess.Board(p["fen"])
    for u in p["line"][:step * 2]:
        b.push_uci(u)
    return b


def _moves(p: dict) -> int:
    return (len(p["line"]) + 1) // 2


def _solution(p: dict) -> List[dict]:
    b, out = chess.Board(p["fen"]), []
    for u in p["line"]:
        m = chess.Move.from_uci(u)
        row = {"san": b.san(m), "from": u[:2], "to": u[2:4], "side": "w" if b.turn else "b"}
        b.push(m)
        out.append({**row, "fen": b.board_fen()})
    return out


def _view(p: dict, n: int, row) -> dict:
    step, status = (row["step"], row["status"]) if row else (0, "new")
    done = status in ("solved", "shown")
    b = _board(p, 0 if done else step)
    last = p["last"] if done or not step else p["line"][step * 2 - 1]
    v = {"n": n, "id": p["id"], "level": p["level"], "status": status, "mistakes": row["mistakes"] if row else 0,
         "hints": row["hints"] if row else 0, "side": "w" if chess.Board(p["fen"]).turn else "b", "moves": _moves(p),
         "mate": bool(p["mate"]), "step": 0 if done else step,
         "fen": b.board_fen(), "last": [last[:2], last[2:4]], "dests": {} if done else coach.dests(b)}
    if b.is_check():
        v["check"] = chess.square_name(b.king(b.turn))
    if done:
        v["solution"] = _solution(p)
        v["why"] = _why(p, 0)
        v["motif"] = coach.MOTIFS[_motif(p)][0]
    return v


def _why(p: dict, step: int) -> str:
    """Чем хорош ход решения. "after" — продолжение движка за решением: по нему видно, что выигрывается."""
    return coach.why_good(_board(p, step), p["line"][step * 2:] + p.get("after", []), only=True)


def _motif(p: dict) -> str:
    return p.get("motif") or coach.motif(chess.Board(p["fen"]), p["line"], p["mate"])


async def _streak(conn, uid: str, day: datetime.date) -> Dict:
    days = [r["day"] for r in await conn.fetch(
        "SELECT DISTINCT day FROM puzzle_progress WHERE tg_id = $1 AND status = 'solved' ORDER BY day DESC", uid)]
    streak, want = 0, day if days and days[0] == day else day - datetime.timedelta(days=1)   # сегодня ещё не решал — серия жива
    for d in days:
        if d != want:
            break
        streak, want = streak + 1, want - datetime.timedelta(days=1)
    total = await conn.fetchval("SELECT COUNT(*) FROM puzzle_progress WHERE tg_id = $1 AND status = 'solved'", uid)
    return {"streak": streak, "solved_total": int(total or 0)}


async def daily(uid: str) -> Dict:
    day = today()
    conn = await db_connect()
    try:
        todays = await of_day(conn, day)
        rows = {r["n"]: r for r in await conn.fetch("SELECT * FROM puzzle_progress WHERE tg_id = $1 AND day = $2", uid, day)}
        st = await _streak(conn, uid, day)
    finally:
        await db_release(conn)
    midnight = datetime.datetime.combine(day + datetime.timedelta(days=1), datetime.time(), MSK)
    left = int((midnight - datetime.datetime.now(datetime.timezone.utc)).total_seconds())
    return {"ok": True, "day": day.isoformat(), "next_in": max(0, left), **st,
            "items": [_view(p, n, rows[n] if n in rows and rows[n]["puzzle_id"] == p["id"] else None) for n, p in enumerate(todays)]}


# ---------------------------------------------------------------- ход, подсказка, решение — одинаково для дня и тренировки

def _check(p: dict, row: dict, uci: str) -> Tuple[str, dict, dict]:
    """Итог хода, новое состояние и что показать."""
    step = row["step"]
    b = _board(p, step)
    m = coach.parse(b, uci)
    if not m:
        return "illegal", {}, {}
    text = _why(p, step)
    b.push(m)
    if m.uci() == p["line"][step * 2] or b.is_checkmate():      # любой мат — тоже решение
        if b.is_checkmate() or step + 1 >= _moves(p):
            return "solved", {"step": step + 1, "status": "solved"}, {"played": b.board_fen(), "text": text if not b.is_checkmate() else "Мат. Красиво!"}
        return "right", {"step": step + 1}, {"played": b.board_fen(), "text": text}
    return "wrong", {"mistakes": row["mistakes"] + 1}, {}


def _hint(p: dict, row: dict, level: int) -> Tuple[str, dict, dict]:
    hs = coach.hints(_board(p, row["step"]), p["line"][row["step"] * 2:], p["mate"])
    return "hint", {"hints": row["hints"] + 1}, {"hint": hs[max(0, min(len(hs), level) - 1)]}


def _shown(p: dict, row: dict) -> Tuple[str, dict, dict]:
    return "shown", {"status": "shown"}, {}


async def _teach(uid: str, p: dict, step: int, uci: str) -> dict:
    """Почему ход неверный. Движок спрашиваем уже без блокировок в базе."""
    b = _board(p, step)
    if not coach.allowed(uid):
        return {"text": "Есть ход сильнее.", "reply": []}
    return await coach.wrong_move(b, coach.parse(b, uci), p["line"][step * 2:], p["mate"])


DONE = ("solved", "shown")


async def _act(uid: str, pid: str, fn) -> Tuple[Dict, Optional[dict], int]:
    """Действие с задачей дня: строка заблокирована, двойное нажатие не засчитается дважды."""
    day = today()
    conn = await db_connect()
    try:
        todays = await of_day(conn, day)
        n = next((i for i, p in enumerate(todays) if p["id"] == pid), None)
        if n is None:
            return {"ok": False, "error": "puzzle_expired"}, None, 0
        p = todays[n]
        async with conn.transaction():
            await conn.execute(
                """INSERT INTO puzzle_progress (tg_id, day, n, puzzle_id) VALUES ($1, $2, $3, $4)
                   ON CONFLICT (tg_id, day, n) DO UPDATE SET puzzle_id = $4, step = 0, mistakes = 0, hints = 0, status = 'open'
                   WHERE puzzle_progress.puzzle_id <> $4""", uid, day, n, p["id"])
            row = dict(await conn.fetchrow("SELECT * FROM puzzle_progress WHERE tg_id = $1 AND day = $2 AND n = $3 FOR UPDATE", uid, day, n))
            step, result, extra = row["step"], "done", {}
            if row["status"] not in DONE:
                result, change, extra = fn(p, row)
                row.update(change)
                await conn.execute(
                    "UPDATE puzzle_progress SET step = $4, mistakes = $5, hints = $6, status = $7, updated_at = NOW() WHERE tg_id = $1 AND day = $2 AND n = $3",
                    uid, day, n, row["step"], row["mistakes"], row["hints"], row["status"])
            return {"ok": True, "result": result, **extra, "puzzle": _view(p, n, row), **await _streak(conn, uid, day)}, p, step
    finally:
        await db_release(conn)


# ---------------------------------------------------------------- тренировка с тренером

@lru_cache(maxsize=1)
def _path() -> Tuple[List[dict], List[dict]]:
    """Главы и клетки дорожки. Внутри уровня темы чередуются, чтобы не решать одно и то же подряд."""
    chapters, path = [], []
    for lv in LEVELS:
        groups: Dict[str, List[dict]] = {}
        for p in sorted((x for x in _items() if x["level"] == lv), key=lambda x: (x.get("score", 0), x["id"])):
            groups.setdefault(_motif(p), []).append(p)
        rest = [p for k in [k for k, v in groups.items() if len(v) < 5] for p in groups.pop(k)]
        if rest:
            groups["mix"] = rest
        parts = []
        for kind, ps in groups.items():
            cut = [ps[i:i + CHAPTER] for i in range(0, len(ps), CHAPTER)]
            if len(cut) > 1 and len(cut[-1]) < 4:
                short = cut.pop()
                cut[-1] += short
            parts += [(i / len(cut), min(p.get("score", 0) for p in c), kind, c) for i, c in enumerate(cut)]
        for _, _, kind, ps in sorted(parts, key=lambda x: x[:3]):
            title, about, _ = coach.MOTIFS.get(kind, ("Разные удары", "Темы вперемешку, как в настоящей партии.", ""))
            chapters.append({"title": title, "about": about, "level": lv, "from": len(path), "to": len(path) + len(ps), "kind": kind})
            path += ps
    return chapters, path


def _stars(row) -> int:
    return max(1, 3 - min(2, row["mistakes"]) - min(1, row["hints"]))


async def _walk(conn, uid: str) -> Tuple[Dict[str, dict], int]:
    """Прогресс и номер первой не пройденной клетки."""
    rows = {r["puzzle_id"]: dict(r) for r in await conn.fetch("SELECT * FROM trainer_progress WHERE tg_id = $1", uid)}
    _, path = _path()
    cur = next((i for i, p in enumerate(path) if not (r := rows.get(p["id"])) or r["stars"] is None), len(path))
    return rows, cur


async def trainer(uid: str) -> Dict:
    from app.core import history
    chapters, path = _path()
    conn = await db_connect()
    try:
        rows, cur = await _walk(conn, uid)
    finally:
        await db_release(conn)
    marks = "".join(str(r["stars"]) if (r := rows.get(p["id"])) and r["stars"] is not None else "." for p in path[:cur])
    return {"ok": True, "chapters": chapters, "total": len(path), "current": cur, "stars": marks,
            "stars_total": sum(int(c) for c in marks if c != "."), "mistakes": await history.my_mistakes(uid)}


async def train_open(uid: str, n: int, again: bool = False) -> Dict:
    _, path = _path()
    conn = await db_connect()
    try:
        rows, cur = await _walk(conn, uid)
        if not 0 <= n < len(path) or n > cur:
            return {"ok": False, "error": "puzzle_locked"}
        row = rows.get(path[n]["id"])
        if again and row and row["status"] in DONE:       # решаем ещё раз; лучший результат не пропадёт
            row = dict(await conn.fetchrow(
                "UPDATE trainer_progress SET step = 0, mistakes = 0, hints = 0, status = 'open' WHERE tg_id = $1 AND puzzle_id = $2 RETURNING *", uid, path[n]["id"]))
    finally:
        await db_release(conn)
    return {"ok": True, "puzzle": _train_view(n, row)}


def _train_view(n: int, row) -> dict:
    chapters, path = _path()
    ch = next(c for c in chapters if c["from"] <= n < c["to"])
    return {**_view(path[n], n, row), "chapter": ch["title"], "about": ch["about"], "first": n == ch["from"],
            "stars": row["stars"] if row else None, "total": len(path), "last_one": n + 1 >= len(path)}


async def _train_act(uid: str, pid: str, fn) -> Tuple[Dict, Optional[dict], int]:
    _, path = _path()
    n = next((i for i, p in enumerate(path) if p["id"] == pid), None)
    if n is None:
        return {"ok": False, "error": "puzzle_expired"}, None, 0
    p = path[n]
    conn = await db_connect()
    try:
        _, cur = await _walk(conn, uid)
        if n > cur:
            return {"ok": False, "error": "puzzle_locked"}, None, 0
        async with conn.transaction():
            await conn.execute("INSERT INTO trainer_progress (tg_id, puzzle_id) VALUES ($1, $2) ON CONFLICT DO NOTHING", uid, pid)
            row = dict(await conn.fetchrow("SELECT * FROM trainer_progress WHERE tg_id = $1 AND puzzle_id = $2 FOR UPDATE", uid, pid))
            step, result, extra = row["step"], "done", {}
            if row["status"] not in DONE:
                result, change, extra = fn(p, row)
                row.update(change)
                if row["status"] in DONE:
                    got = _stars(row) if row["status"] == "solved" else 0
                    extra["got"] = got
                    row["stars"] = max(got, row["stars"] or 0)
                await conn.execute(
                    "UPDATE trainer_progress SET step = $3, mistakes = $4, hints = $5, status = $6, stars = $7, updated_at = NOW() WHERE tg_id = $1 AND puzzle_id = $2",
                    uid, pid, row["step"], row["mistakes"], row["hints"], row["status"], row["stars"])
            return {"ok": True, "result": result, **extra, "puzzle": _train_view(n, row)}, p, step
    finally:
        await db_release(conn)


# ---------------------------------------------------------------- для приложения

def _actor(train: bool):
    return _train_act if train else _act


async def move(uid: str, pid: str, uci: str, train: bool = False) -> Dict:
    out, p, step = await _actor(train)(uid, pid, lambda p, row: _check(p, row, uci))
    if out.get("result") == "wrong":
        out["teach"] = await _teach(uid, p, step, uci)
    return out


async def hint(uid: str, pid: str, level: int, train: bool = False) -> Dict:
    return (await _actor(train)(uid, pid, lambda p, row: _hint(p, row, level)))[0]


async def show(uid: str, pid: str, train: bool = False) -> Dict:
    """Показать решение: задача закрыта, но не засчитана."""
    return (await _actor(train)(uid, pid, _shown))[0]
