"""Игроки из потока (tools/lichess_stream.py): кто помечен Lichess и их ходы числами.

python tools/big_players.py ПАПКА labels [--max 60000]   — спросить у Lichess статусы; ники после этого удаляются
python tools/big_players.py ПАПКА moves                  — big/moves.jsonl, формат как у lichess_moves.py
Игроки, которые уже были в прошлых данных, не берутся: нужны новые.
"""
import argparse
import collections
import glob
import hashlib
import io
import json
import os
import time
from concurrent.futures import ProcessPoolExecutor

import zstandard

from lichess_moves import game
from lichess_players import fetch
from lichess_stream import uid

MIN_GAMES, KEEP, SHARDS = 6, 15, 12


def labels(d, limit):
    big, out = os.path.join(d, "big"), os.path.join(d, "big", "labels.json")
    path = os.path.join(big, "names.json")
    names = json.load(open(path, encoding="utf-8"))
    old = {json.loads(x)["id"] for x in open(os.path.join(d, "moves.jsonl"))}
    lab = json.load(open(out)) if os.path.exists(out) else {}
    todo = [n for n, c in names.items() if c >= MIN_GAMES and uid(n) not in old]
    print(f"новых игроков с {MIN_GAMES}+ партиями: {len(todo)}", flush=True)
    todo = sorted(todo, key=lambda n: hashlib.sha256(uid(n).encode()).hexdigest())[:limit]      # случайный порядок, но один и тот же
    todo = [n for n in todo if uid(n) not in lab]
    for i in range(0, len(todo), 300):
        batch = todo[i:i + 300]
        raw = fetch("https://lichess.org/api/users", ",".join(batch).encode())
        if raw is None:
            continue
        by = {u["id"]: u for u in json.loads(raw)}
        for n in batch:
            u = by.get(n.lower())
            total = (u.get("count") or {}).get("rated") or sum(x.get("games", 0) for x in (u.get("perfs") or {}).values()) if u else 0
            lab[uid(n)] = ["нет" if not u else "читер" if u.get("tosViolation") else "закрыт" if u.get("disabled") else
                           "бот" if u.get("title") == "BOT" else "честный" if total >= 30 else "мало партий", (u or {}).get("title", "")]
        json.dump(lab, open(out, "w", encoding="utf-8"), ensure_ascii=False)
        if i % 6000 == 0:
            print(len(lab), dict(collections.Counter(v[0] for v in lab.values())), flush=True)
        time.sleep(15)          # чаще Lichess просит подождать
    print("МЕТКИ ГОТОВЫ", dict(collections.Counter(v[0] for v in lab.values())), flush=True)
    os.remove(path)


def convert(job):
    path, lab, out = job
    need = {k for k, v in lab.items() if v[0] in ("честный", "читер")}
    fs = [open(f"{out}.{s}", "w") for s in range(SHARDS)]
    n = 0
    for line in io.TextIOWrapper(zstandard.ZstdDecompressor().stream_reader(open(path, "rb")), encoding="utf-8"):
        g = json.loads(line)
        for c, o in (("w", "b"), ("b", "w")):
            if g[c] in need:
                try:
                    m = game(g | {"c": c})
                except ValueError:
                    continue
                win = {"1-0": c == "w", "0-1": c == "b"}.get(g["r"], .5)
                fs[int(g[c], 16) % SHARDS].write(json.dumps([g[c], g["at"], {"elo": g[c + "e"], "opp": g[o + "e"], "base": g["base"], "inc": g["inc"],
                                                                             "win": float(win), "m": m}], separators=(",", ":")) + "\n")
                n += 1
    for f in fs:
        f.close()
    return n


def moves(d, workers):
    big = os.path.join(d, "big")
    lab = json.load(open(os.path.join(big, "labels.json"), encoding="utf-8"))
    paths = sorted(glob.glob(os.path.join(big, "games_*.jsonl.zst")))
    with ProcessPoolExecutor(workers) as pool:
        print("партий:", sum(pool.map(convert, [(p, lab, os.path.join(big, f"part{i}")) for i, p in enumerate(paths)])), flush=True)
    n = collections.Counter()
    with open(os.path.join(big, "moves.jsonl"), "w", encoding="utf-8") as w:
        for s in range(SHARDS):
            by = collections.defaultdict(list)
            for i in range(len(paths)):
                p = os.path.join(big, f"part{i}.{s}")
                for line in open(p):
                    u, at, g = json.loads(line)
                    by[u].append((at, line))
                os.remove(p)
            for u, gs in by.items():
                if len(gs) >= 5:
                    v = lab[u]
                    n[v[0]] += 1
                    gs = [json.loads(x[1])[2] for x in sorted(gs, key=lambda x: x[0], reverse=True)[:KEEP]]
                    w.write(json.dumps({"id": u, "label": int(v[0] == "читер"), "title": v[1], "games": gs}, separators=(",", ":")) + "\n")
    print("ИГРОКИ ГОТОВЫ", dict(n), flush=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("dir")
    ap.add_argument("step", choices=("labels", "moves"))
    ap.add_argument("--max", type=int, default=60000)
    ap.add_argument("--workers", type=int, default=6)
    a = ap.parse_args()
    labels(a.dir, a.max) if a.step == "labels" else moves(a.dir, a.workers)
