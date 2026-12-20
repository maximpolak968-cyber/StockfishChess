"""Шаг 1 сбора данных для античита: кого брать.

Читает начало месячной базы Lichess (CC0, database.lichess.org) потоком, без сохранения на диск, берёт из
заголовков ники и рейтинги, затем спрашивает у Lichess статус аккаунтов (помечен за нарушение или нет).
Итог — players.json: {ник: {level, rating, title, label}}. Можно перезапускать: продолжит с места.

python tools/lichess_players.py ПАПКА [--month 2026-03] [--mb 60] [--labels 45000]
"""
import argparse
import io
import json
import os
import random
import re
import time
import urllib.error
import urllib.request

UA = {"User-Agent": "chess-anticheat-research/1.0"}
# Уровни по рейтингу Lichess (он примерно на 300 выше нашего)
LEVELS = [(0, "1_новички"), (1100, "2_начинающие"), (1400, "3_любители"), (1700, "4_крепкие"),
          (2000, "5_сильные"), (2300, "6_мастера"), (2600, "7_гроссмейстеры")]
MASTER_TITLES = ("GM", "WGM", "IM", "WIM", "FM", "WFM", "CM", "WCM", "NM", "WNM")


def level(rating: int, title: str = "") -> str:
    if title in ("GM", "IM"):
        return LEVELS[6][1]
    return [n for lo, n in LEVELS if rating >= lo][-1]


def fetch(url, data=None, accept="application/json", tries=8):
    for i in range(tries):
        try:
            h = {**UA, "Accept": accept, **({"Content-Type": "text/plain"} if data else {})}
            return urllib.request.urlopen(urllib.request.Request(url, data=data, headers=h), timeout=90).read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return b""
            time.sleep(75 if e.code == 429 else 10)
        except Exception as e:
            print("сеть:", str(e)[:80], flush=True)
            time.sleep(10)
    return None


def save(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


def names_from_month(month: str, mb: int) -> dict:
    import zstandard
    url = f"https://database.lichess.org/standard/lichess_db_standard_rated_{month}.pgn.zst"
    req = urllib.request.Request(url, headers={**UA, "Range": f"bytes=0-{mb * 1024 * 1024 - 1}"})
    out, h, games = {}, {}, 0
    raw = urllib.request.urlopen(req, timeout=60)
    text = io.TextIOWrapper(zstandard.ZstdDecompressor(max_window_size=2 ** 31).stream_reader(raw), encoding="utf-8", errors="replace")
    tag = re.compile(r'\[(\w+) "(.*)"\]')
    try:
        for line in text:
            if line.startswith("["):
                m = tag.match(line)
                if m:
                    h[m.group(1)] = m.group(2)
            elif line.startswith("1.") and h:
                games += 1
                base = int(h.get("TimeControl", "0").split("+")[0]) if h.get("TimeControl", "-")[0].isdigit() else 0
                if base >= 180 and "Rated" in h.get("Event", ""):
                    for s in ("White", "Black"):
                        if h.get(s + "Elo", "?").isdigit() and h.get(s + "Title") != "BOT":
                            p = out.setdefault(h[s], {"rating": int(h[s + "Elo"]), "title": h.get(s + "Title", ""), "analysed": 0})
                            p["analysed"] += "[%eval" in line
                h = {}
    except (zstandard.ZstdError, EOFError, OSError) as e:
        print("конец куска:", str(e)[:60])
    print(f"партий просмотрено {games}, игроков {len(out)}", flush=True)
    return out


def titled() -> dict:
    """Титулованные: топ рейтинга и участники титульных турниров."""
    out = {}
    for perf in ("blitz", "rapid", "bullet", "classical"):
        for u in json.loads(fetch(f"https://lichess.org/api/player/top/200/{perf}", accept="application/vnd.lichess.v3+json") or b'{"users":[]}')["users"]:
            if u.get("title") and u["title"] != "BOT":
                out[u["username"]] = {"rating": u["perfs"][perf]["rating"], "title": u["title"], "analysed": 1}
        time.sleep(2)
    for tid in ("oct25lta", "mar26lta", "oct24lta", "mar25lta", "mar24lta", "oct23lta"):      # Titled Arena
        time.sleep(3)
        for r in map(json.loads, (fetch(f"https://lichess.org/api/tournament/{tid}/results?nb=600", accept="application/x-ndjson") or b"").splitlines()):
            if r.get("title") and r["title"] != "BOT":
                out.setdefault(r["username"], {"rating": r["rating"], "title": r["title"], "analysed": 1})
    print("титулованных:", len(out), flush=True)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dir")
    ap.add_argument("--month", default="2026-03")
    ap.add_argument("--mb", type=int, default=60)
    ap.add_argument("--labels", type=int, default=45000)
    a = ap.parse_args()
    path = os.path.join(a.dir, "players.json")
    if os.path.exists(path):
        pl = json.load(open(path, encoding="utf-8"))
    else:
        pl = names_from_month(a.month, a.mb)
        pl.update(titled())
        for p in pl.values():
            p["level"] = level(p["rating"], p["title"])
        save(path, pl)
    # сначала титулованные, сильные и те, у кого есть партии с анализом: их меньше всего
    todo = [u for u, p in pl.items() if "label" not in p]
    random.Random(42).shuffle(todo)
    todo.sort(key=lambda u: (not pl[u]["title"], pl[u]["level"] < "6", not pl[u]["analysed"]))
    todo = todo[:max(0, a.labels - (len(pl) - len(todo)))]
    for i in range(0, len(todo), 300):
        batch = todo[i:i + 300]
        raw = fetch("https://lichess.org/api/users", ",".join(batch).encode())
        if raw is None:
            continue
        by = {u["id"]: u for u in json.loads(raw)}
        for name in batch:
            u = by.get(name.lower())
            pl[name]["label"] = "gone" if not u else "cheat" if u.get("tosViolation") else "closed" if u.get("disabled") else \
                "bot" if u.get("title") == "BOT" else "clean"
            if u:
                pl[name]["games"] = (u.get("count") or {}).get("rated") or sum(x.get("games", 0) for x in (u.get("perfs") or {}).values())
                pl[name]["created"] = u.get("createdAt")
                if u.get("title") and u["title"] != "BOT":
                    pl[name]["title"], pl[name]["level"] = u["title"], level(pl[name]["rating"], u["title"])
        save(path, pl)
        if (i // 300) % 10 == 0:
            lab = [p["label"] for p in pl.values() if "label" in p]
            print(f"метки {len(lab)}, помечено Lichess {lab.count('cheat')}", flush=True)
        time.sleep(6)
    print("МЕТКИ ГОТОВЫ", flush=True)


if __name__ == "__main__":
    main()
