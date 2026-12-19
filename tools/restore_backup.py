"""
Восстановление базы из копии, которую бот прислал админу. Подробно — docs/backup.md.

Проверить файл, ничего не меняя:
  python tools/restore_backup.py chess-2026-12-20-0200.chessbk --check

Загрузить в базу (адрес — в переменной DATABASE_URL, таблицы создаст сама программа):
  python tools/restore_backup.py chess-2026-12-20-0200.chessbk

Несколько частей — перечислить по порядку. Пароль спросит сама программа (или переменная BACKUP_PASSWORD).
"""
import argparse
import asyncio
import getpass
import json
import os
import sys
import tempfile
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


async def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("files", nargs="+", help="файл копии или все его части по порядку")
    p.add_argument("--check", action="store_true", help="только расшифровать и показать, что внутри")
    p.add_argument("--replace", action="store_true", help="заменить данные, если в базе уже есть игроки")
    a = p.parse_args()
    if not a.check and not os.getenv("DATABASE_URL"):
        print("Нужна переменная DATABASE_URL — адрес базы, куда восстанавливать")
        return 2
    # Настройки, без которых приложение не загружается; к Telegram программа не обращается
    for k, v in (("BOT_TOKEN", "0:restore"), ("PUBLIC_BASE", "http://localhost"), ("WEBHOOK_SECRET", "restore-only")):
        os.environ.setdefault(k, v)
    from app.core import backup
    pwd = os.getenv("BACKUP_PASSWORD") or getpass.getpass("Пароль копии (BACKUP_PASSWORD): ")
    with tempfile.TemporaryDirectory(prefix="chessbk_") as d:
        path = os.path.join(d, "db.zip")
        try:
            backup.decrypt_files(a.files, path, pwd)
            with zipfile.ZipFile(path) as z:
                bad = z.testzip()
                meta = json.loads(z.read("manifest.json"))
            if bad:
                raise ValueError(f"Повреждён файл {bad}")
            print(f"Копия от {meta['at']}:")
            for t in meta["tables"]:
                print(f"  {t['name']}: {t['rows']}")
            if a.check:
                print("Файл целый, пароль верный. База не менялась.")
                return 0
            from app.core.database import init_db, _run_db_migration, close_db_pool
            await init_db()
            await _run_db_migration()
            await close_db_pool()
            await backup.restore(path, os.environ["DATABASE_URL"], replace=a.replace)
        except ValueError as e:
            print(f"Ошибка: {e}")
            return 1
    print("Готово: база восстановлена.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
