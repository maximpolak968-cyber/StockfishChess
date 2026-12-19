"""
Ежедневная шифрованная копия базы в Telegram админу.

Зачем: если базу на Render удалят, испортят или закончится оплата — балансы и партии игроков
можно вернуть из файла. Копия лежит отдельно от Render, у админа в чате с ботом.

Как работает:
• раз в сутки (BACKUP_HOUR_UTC, по умолчанию 02:00 UTC) все таблицы снимаются одним снимком —
  как на один момент времени, даже если в это время идут партии;
• файл сжимается и шифруется паролем BACKUP_PASSWORD (scrypt + AES-256-GCM). Пароль нигде не
  сохраняется: без него копию не откроет никто, в том числе Telegram. Потеряли пароль — потеряли копии;
• файл приходит в чат BACKUP_CHAT_ID (по умолчанию — ADMIN_TG_ID). Больше 45 МБ — частями;
• без BACKUP_PASSWORD копии не делаются: отправлять базу с балансами без шифрования нельзя.

Восстановление: tools/restore_backup.py, порядок действий — docs/backup.md.
"""
import asyncio
import datetime
import json
import os
import secrets
import shutil
import tempfile
import zipfile
from typing import Dict, List, Optional

MAGIC = b"CHESSBK1"
CHUNK = 1024 * 1024
PART_BYTES = 45 * 1024 * 1024        # Telegram принимает от бота файлы до 50 МБ
MIN_PASSWORD = 12
SKIP_TABLES = {"ml_models"}          # модель античита обучается заново сама
HOUR_UTC = int(os.getenv("BACKUP_HOUR_UTC", "2"))
SETTING = "backup_last"
_lock = asyncio.Lock()


def password() -> str:
    return os.getenv("BACKUP_PASSWORD", "")


def problem() -> Optional[str]:
    """Почему копии не делаются (None — всё настроено)."""
    p = password()
    if not p:
        return "no_backup_password"
    if len(p) < MIN_PASSWORD:
        return "short_backup_password"
    if not _chat_id():
        return "no_backup_chat"
    return None


def _chat_id() -> str:
    from app.core.config import ADMIN_TG_ID
    return (os.getenv("BACKUP_CHAT_ID", "") or str(ADMIN_TG_ID or "")).strip()


# ---------------------------------------------------------------- шифрование

def _key(pwd: str, salt: bytes) -> bytes:
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
    return Scrypt(salt=salt, length=32, n=2 ** 15, r=8, p=1).derive(pwd.encode("utf-8"))


def encrypt_file(src: str, dst: str, pwd: str) -> None:
    """Куски по 1 МБ: у каждого свой номер и отметка «последний» — обрезать или переставить файл незаметно нельзя."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    salt, prefix = secrets.token_bytes(16), secrets.token_bytes(8)
    aes = AESGCM(_key(pwd, salt))
    with open(src, "rb") as f, open(dst, "wb") as o:
        o.write(MAGIC + salt + prefix)
        i, chunk = 0, f.read(CHUNK)
        while True:
            nxt = f.read(CHUNK)
            o.write(aes.encrypt(prefix + i.to_bytes(4, "big"), chunk, MAGIC + (b"\0" if nxt else b"\1")))
            if not nxt:
                return
            i, chunk = i + 1, nxt


def decrypt_files(parts: List[str], dst: str, pwd: str) -> None:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    joined = dst + ".enc"
    try:
        with open(joined, "wb") as o:
            for p in parts:
                with open(p, "rb") as f:
                    shutil.copyfileobj(f, o)
        with open(joined, "rb") as f, open(dst, "wb") as o:
            head = f.read(len(MAGIC) + 24)
            if len(head) < len(MAGIC) + 24 or head[:len(MAGIC)] != MAGIC:
                raise ValueError("Это не файл копии (или первая часть не на первом месте)")
            salt, prefix = head[len(MAGIC):len(MAGIC) + 16], head[len(MAGIC) + 16:]
            aes = AESGCM(_key(pwd, salt))
            i, chunk = 0, f.read(CHUNK + 16)
            while True:
                nxt = f.read(CHUNK + 16)
                try:
                    o.write(aes.decrypt(prefix + i.to_bytes(4, "big"), chunk, MAGIC + (b"\0" if nxt else b"\1")))
                except InvalidTag:
                    raise ValueError("Неверный пароль, файл повреждён или не хватает части")
                if not nxt:
                    return
                i, chunk = i + 1, nxt
    finally:
        if os.path.exists(joined):
            os.remove(joined)


# ---------------------------------------------------------------- снимок базы

def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


async def _tables(conn) -> List[str]:
    """Таблицы в таком порядке, чтобы при восстановлении сначала шли те, на которые ссылаются."""
    names = [r["t"] for r in await conn.fetch(
        "SELECT tablename AS t FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename")]
    refs = await conn.fetch(
        """SELECT c.relname AS child, p.relname AS parent FROM pg_constraint k
           JOIN pg_class c ON c.oid = k.conrelid JOIN pg_class p ON p.oid = k.confrelid WHERE k.contype = 'f'""")
    need = {n: {r["parent"] for r in refs if r["child"] == n and r["parent"] != n} for n in names}
    out: List[str] = []
    while need:
        ready = sorted(n for n, ps in need.items() if not (ps & need.keys())) or sorted(need)   # круг ссылок — как есть
        out += ready
        for n in ready:
            need.pop(n)
    return out


async def dump(path: str, dsn: str) -> Dict:
    """Все таблицы → zip с CSV. Один снимок: балансы и операции в файле всегда сходятся между собой."""
    import asyncpg
    conn = await asyncpg.connect(dsn, command_timeout=600)
    tmp = path + ".csv"
    try:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            meta = {"version": 1, "at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"), "tables": []}
            with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
                for t in await _tables(conn):
                    if t in SKIP_TABLES:
                        continue
                    cols = [r["c"] for r in await conn.fetch(
                        """SELECT column_name AS c FROM information_schema.columns WHERE table_schema = 'public'
                           AND table_name = $1 AND is_generated = 'NEVER' ORDER BY ordinal_position""", t)]
                    res = await conn.copy_from_query(f"SELECT {', '.join(map(_q, cols))} FROM public.{_q(t)}", output=tmp, format="csv")
                    meta["tables"].append({"name": t, "columns": cols, "rows": int(res.split()[-1])})
                    await asyncio.to_thread(z.write, tmp, f"{t}.csv")
                z.writestr("manifest.json", json.dumps(meta, ensure_ascii=False))
    finally:
        await conn.close()
        if os.path.exists(tmp):
            os.remove(tmp)
    return meta


async def restore(path: str, dsn: str, replace: bool = False) -> Dict:
    """zip → база. Таблицы уже должны существовать (их создаёт само приложение). Всё одной транзакцией:
    либо восстановлено целиком, либо база не тронута."""
    import asyncpg
    conn = await asyncpg.connect(dsn, command_timeout=1800)
    try:
        with zipfile.ZipFile(path) as z:
            meta = json.loads(z.read("manifest.json"))
            have = set(await _tables(conn))
            missing = [t["name"] for t in meta["tables"] if t["name"] not in have]
            if missing:
                raise ValueError("В базе нет таблиц: " + ", ".join(missing) + ". Сначала запустите приложение с этой базой")
            if not replace and await conn.fetchval("SELECT EXISTS(SELECT 1 FROM users)"):
                raise ValueError("В базе уже есть игроки. Чтобы заменить их данными из копии, нужен ключ --replace")
            async with conn.transaction():
                await conn.execute("TRUNCATE " + ", ".join(f"public.{_q(t['name'])}" for t in meta["tables"]) + " CASCADE")
                for t in meta["tables"]:
                    with z.open(f"{t['name']}.csv") as f:
                        res = await conn.copy_to_table(t["name"], schema_name="public", source=f, columns=t["columns"], format="csv")
                    if int(res.split()[-1]) != t["rows"]:
                        raise ValueError(f"{t['name']}: в копии {t['rows']} строк, загружено {res.split()[-1]}")
                # Счётчики номеров (id) продолжаются после последнего восстановленного
                for r in await conn.fetch(
                        """SELECT c.relname AS t, a.attname AS c, pg_get_serial_sequence(format('public.%I', c.relname), a.attname) AS s
                           FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace AND n.nspname = 'public'
                           JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
                           WHERE c.relkind = 'r' AND pg_get_serial_sequence(format('public.%I', c.relname), a.attname) IS NOT NULL"""):
                    top = await conn.fetchval(f"SELECT MAX({_q(r['c'])}) FROM public.{_q(r['t'])}")
                    await conn.execute("SELECT setval($1::text::regclass, $2, $3)", r["s"], int(top or 1), top is not None)
    finally:
        await conn.close()
    return meta


# ---------------------------------------------------------------- отправка и расписание

def _split(path: str) -> List[str]:
    size = os.path.getsize(path)
    if size <= PART_BYTES:
        return [path]
    out = []
    with open(path, "rb") as f:
        for n in range(1, (size + PART_BYTES - 1) // PART_BYTES + 1):
            p = f"{path}.part{n:02d}"
            with open(p, "wb") as o:
                o.write(f.read(PART_BYTES))
            out.append(p)
    return out


async def run(kind: str = "day") -> Dict:
    """Снять копию и отправить админу. Итог (время, размер, ошибка) виден в админке."""
    bad = problem()
    if bad:
        return {"ok": False, "error": bad}
    if _lock.locked():
        return {"ok": False, "error": "backup_running"}
    from app.core import trust
    from app.core.config import DATABASE_URL
    async with _lock:
        now = datetime.datetime.now(datetime.timezone.utc)
        folder = tempfile.mkdtemp(prefix="chessbk_")
        try:
            raw, enc = os.path.join(folder, "db.zip"), os.path.join(folder, f"chess-{now:%Y-%m-%d-%H%M}.chessbk")
            meta = await dump(raw, DATABASE_URL)
            await asyncio.to_thread(encrypt_file, raw, enc, password())
            os.remove(raw)
            parts = await asyncio.to_thread(_split, enc)
            rows = {t["name"]: t["rows"] for t in meta["tables"]}
            size = os.path.getsize(enc)
            from aiogram.types import FSInputFile
            from app.instances import bot
            for n, p in enumerate(parts, 1):
                cap = (f"💾 Копия базы за {now:%d.%m.%Y %H:%M} UTC\n{rows.get('users', 0)} игроков · {rows.get('games', 0)} партий"
                       + (f"\nЧасть {n} из {len(parts)} — храните все" if len(parts) > 1 else "")
                       + "\nФайл зашифрован паролем BACKUP_PASSWORD.")
                await bot.send_document(int(_chat_id()), FSInputFile(p), caption=cap, disable_notification=kind == "day", request_timeout=300)
            res = {"ok": True, "at": now.isoformat(timespec="seconds"), "bytes": size, "parts": len(parts),
                   "users": rows.get("users", 0), "games": rows.get("games", 0)}
            await trust.set_setting(SETTING, res)
            print(f"[Backup] Копия отправлена: {size} байт, {rows.get('users', 0)} игроков")
            return res
        except Exception as e:
            print(f"[Backup] !!! Не удалось: {type(e).__name__}: {e}")
            return {"ok": False, "error": "backup_failed", "detail": type(e).__name__}
        finally:
            shutil.rmtree(folder, ignore_errors=True)


async def status(conn) -> Dict:
    from app.core import trust
    last = await trust.get_setting(conn, SETTING)
    age = None
    if last:
        age = (datetime.datetime.now(datetime.timezone.utc) - datetime.datetime.fromisoformat(last["at"])).total_seconds() / 3600
    return {"problem": problem(), "last": last, "stale": age is None or age > 36, "running": _lock.locked()}


async def loop():
    """Раз в сутки. Сервер спал или копия не удалась — догоняем при первой возможности (повтор через час)."""
    from app.core import trust
    from app.core.database import db_connect, db_release
    if problem():
        print(f"[Backup] Копии базы выключены: {problem()}")
        return
    await asyncio.sleep(90)
    warned = None
    while True:
        wait = 600
        try:
            now = datetime.datetime.now(datetime.timezone.utc)
            due = now.replace(hour=HOUR_UTC, minute=0, second=0, microsecond=0)
            if due > now:
                due -= datetime.timedelta(days=1)
            conn = await db_connect()
            try:
                last = await trust.get_setting(conn, SETTING)
            finally:
                await db_release(conn)
            if not last or datetime.datetime.fromisoformat(last["at"]) < due:
                res = await run()
                if not res["ok"] and res["error"] != "backup_running":
                    wait = 3600
                    if warned != now.date():
                        warned = now.date()
                        from app.instances import bot
                        await bot.send_message(int(_chat_id()), "⚠️ Копия базы за сегодня не удалась "
                                               f"({res.get('detail') or res['error']}). Повторю через час, подробности — в логах Render.")
        except Exception as e:
            print(f"[Backup] Ошибка расписания: {e}")
        await asyncio.sleep(wait)
