"""Шаг 2 сбора данных для античита: партии с оценками движка и часами.

Берёт players.json (tools/lichess_players.py), по очереди идёт по уровням и набирает поровну честных игроков,
плюс помеченных Lichess. Пишет games.jsonl: строка — игрок без ника (только хэш). Продолжает с места.

python tools/lichess_games.py ПАПКА [--per-level 430] [--cheaters 1000] [--limit N]
"""
import argparse
import collections
import hashlib
import json
import os
import random
import time

from lichess_players import fetch

MIN_GAMES = 5
KEEP = 15


def compact(g: dict, me: str):
    """Партия глазами игрока — без имён. None, если нет анализа или часов."""
    p = g.get("players", {})
    side = next((c for c in ("white", "black") if (p.get(c, {}).get("user") or {}).get("id") == me), None)
    if not side or g.get("variant") != "standard" or not g.get("analysis") or not g.get("clocks") or "clock" not in g:
        return None
    opp = p["black" if side == "white" else "white"]
    if not g.get("moves") or "rating" not in opp or len(g["moves"].split()) < 20:
        return None
    return {"at": g["createdAt"], "c": side[0], "elo": p[side]["rating"], "opp": opp["rating"], "prov": bool(p[side].get("provisional")),
            "opp_title": (opp.get("user") or {}).get("title", ""), "base": g["clock"]["initial"], "inc": g["clock"]["increment"],
            "win": {side: 1, None: 0.5}.get(g.get("winner"), 0), "end": g.get("status"), "moves": g["moves"],
            "ev": [a["eval"] if "eval" in a else ("m%d" % a["mate"] if "mate" in a else None) for a in g["analysis"]],
            "best": [a.get("best") for a in g["analysis"]], "clk": g["clocks"]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dir")
    ap.add_argument("--per-level", type=int, default=430)
    ap.add_argument("--cheaters", type=int, default=1000)
    ap.add_argument("--limit", type=int, default=10 ** 9)
    a = ap.parse_args()
    pl = json.load(open(os.path.join(a.dir, "players.json"), encoding="utf-8"))
    out, skip_path = os.path.join(a.dir, "games.jsonl"), os.path.join(a.dir, "skipped.txt")
    have, done = collections.Counter(), set()
    if os.path.exists(out):
        with open(out, encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue          # недописанная строка после обрыва
                done.add(r["id"])
                have[r["group"]] += 1
    if os.path.exists(skip_path):
        done |= set(open(skip_path).read().split())
    uid = lambda name: hashlib.sha256(("ac1:" + name.lower()).encode()).hexdigest()[:16]
    pools = collections.defaultdict(list)
    for name, p in pl.items():
        if uid(name) in done:
            continue
        if p.get("label") == "cheat":
            pools["читеры"].append(name)
        elif p.get("label") == "clean" and (p.get("games") or 0) >= 30:
            pools[p["level"]].append(name)
    rnd = random.Random(7)
    for ps in pools.values():
        rnd.shuffle(ps)
        ps.sort(key=lambda n: -min(1, pl[n]["analysed"]))      # сначала те, у кого точно есть анализ
    quota = lambda grp: a.cheaters if grp == "читеры" else a.per_level
    n, t0 = 0, time.time()
    while n < a.limit:
        # самая отстающая группа (по доле от нужного), в которой ещё есть кандидаты
        open_ = [k for k, ps in pools.items() if ps and have[k] < quota(k)]
        if not open_:
            break
        grp = min(open_, key=lambda k: have[k] / quota(k))
        name = pools[grp].pop(0)
        strong = grp[0] in "567"
        raw = fetch(f"https://lichess.org/api/games/user/{name}?max={40 if strong else KEEP}&analysed=true&clocks=true&evals=true"
                    "&moves=true&rated=true&perfType=blitz,rapid,classical", accept="application/x-ndjson")
        n += 1
        if raw is None:
            continue
        try:
            games = [x for x in (compact(json.loads(line), name.lower()) for line in raw.splitlines() if line.strip()) if x]
        except (ValueError, KeyError) as e:
            print("пропуск:", type(e).__name__, flush=True)
            games = []
        # у сильных дополнительно храним партии против заметно более слабых — для сценария «мастер с рейтингом 1200»
        games = games[:KEEP] + [g for g in games[KEEP:] if g["elo"] - g["opp"] >= 300]
        if len(games) >= MIN_GAMES:
            p = pl[name]
            rec = {"id": uid(name), "group": grp, "level": p["level"], "label": int(p["label"] == "cheat"), "title": p["title"],
                   "rated_games": p.get("games"), "created": p.get("created"), "games": games}
            with open(out, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
            have[grp] += 1
        else:
            with open(skip_path, "a") as f:
                f.write(uid(name) + "\n")
        if n % 100 == 0:
            print(f"{(time.time() - t0) / 60:.0f} мин: запросов {n}, набрано {dict(sorted(have.items()))}, "
                  f"{os.path.getsize(out) / 1e6:.0f} МБ", flush=True)
        time.sleep(0.7)
    print("ПАРТИИ СОБРАНЫ" if n < a.limit else "ПРОБА", dict(sorted(have.items())), flush=True)


if __name__ == "__main__":
    main()
