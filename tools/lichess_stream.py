"""Партии с оценками движка из месячного архива Lichess (CC0) — потоком, без сохранения архива на диск.

Берёт первые --gb файла, оставляет партии с оценками и часами, контроль от 180 секунд на 40 ходов, без ботов.
Пишет big/games_N.jsonl.zst: игроки — только хэш (тот же, что в lichess_games.py).
Ники складывает в big/names.json: они нужны один раз, чтобы спросить у Lichess, кто помечен; потом файл удаляется.

python tools/lichess_stream.py ПАПКА --month 2026-11 --gb 10
"""
import argparse
import collections
import hashlib
import json
import multiprocessing as mp
import os
import re
import time
import urllib.request

import zstandard

UA = {"User-Agent": "chess-anticheat-research/1.0"}
TAG = re.compile(r'\[(\w+) "(.*)"\]')
MOVE = re.compile(r'(?:\d+\.+ )?([^\s{}]+) \{([^}]*)\}')
EV = re.compile(r'%eval (#?)(-?[\d.]+)')
CLK = re.compile(r'%clk (\d+):(\d+):([\d.]+)')


def uid(name):
    return hashlib.sha256(("ac1:" + name.lower()).encode()).hexdigest()[:16]


def parse(text):
    """Одна партия → (запись, ник белых, ник чёрных) или None."""
    head, _, body = text.partition("\n\n")
    h = dict(TAG.findall(head))
    tc = h.get("TimeControl", "-").split("+")
    if len(tc) != 2 or "BOT" in (h.get("WhiteTitle"), h.get("BlackTitle")) or "Rated" not in h.get("Event", ""):
        return None
    base, inc = int(tc[0]), int(tc[1])
    if base + 40 * inc < 180 or not (h.get("WhiteElo", "?").isdigit() and h.get("BlackElo", "?").isdigit()):
        return None
    sans, ev, clk = [], [], []
    for san, com in MOVE.findall(body):
        c = CLK.search(com)
        if not c:
            return None
        e = EV.search(com)
        sans.append(san.rstrip("?!"))
        ev.append(None if not e else "m" + e[2] if e[1] else round(float(e[2]) * 100))
        clk.append(round((int(c[1]) * 3600 + int(c[2]) * 60 + float(c[3])) * 100))
    if len(sans) < 20 or sum(x is not None for x in ev) < len(sans) - 2:
        return None
    g = {"w": uid(h["White"]), "b": uid(h["Black"]), "we": int(h["WhiteElo"]), "be": int(h["BlackElo"]), "wt": h.get("WhiteTitle", ""),
         "bt": h.get("BlackTitle", ""), "base": base, "inc": inc, "r": h.get("Result"), "end": h.get("Termination"),
         "at": h.get("UTCDate", "") + " " + h.get("UTCTime", ""), "moves": " ".join(sans), "ev": ev, "clk": clk}
    return g, h["White"], h["Black"]


def worker(q, out, res):
    seen, n = collections.Counter(), 0
    with open(out, "wb") as f, zstandard.ZstdCompressor(level=6).stream_writer(f) as w:
        while (batch := q.get()) is not None:
            for t in batch:
                x = parse(t.decode("utf-8", "replace"))
                if x:
                    n += 1
                    w.write(json.dumps(x[0], separators=(",", ":")).encode() + b"\n")
                    seen[x[1]] += 1
                    seen[x[2]] += 1
    res.put((n, dict(seen)))


def stream(url, total):
    """Сжатые куски; после обрыва продолжает с того же байта."""
    pos, fails = 0, 0
    while pos < total:
        try:
            r = urllib.request.urlopen(urllib.request.Request(url, headers={**UA, "Range": f"bytes={pos}-{total - 1}"}), timeout=60)
            if r.status != 206:
                raise OSError(f"ответ {r.status}")
            while chunk := r.read(1 << 20):
                pos += len(chunk)
                fails = 0
                yield chunk
        except OSError as e:
            fails += 1
            print(f"сеть: {str(e)[:80]}, продолжаю с {pos / 1e9:.2f} ГБ", flush=True)
            if fails > 60:
                raise
            time.sleep(min(60, 5 * fails))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dir")
    ap.add_argument("--month", default="2026-11")
    ap.add_argument("--gb", type=float, default=10)
    ap.add_argument("--workers", type=int, default=6)
    a = ap.parse_args()
    big = os.path.join(a.dir, "big")
    os.makedirs(big, exist_ok=True)
    q, res = mp.Queue(40), mp.Queue()
    ps = [mp.Process(target=worker, args=(q, os.path.join(big, f"games_{i}.jsonl.zst"), res), daemon=True) for i in range(a.workers)]
    for p in ps:
        p.start()
    new = lambda: zstandard.ZstdDecompressor(max_window_size=2 ** 31).decompressobj()
    dec = new()
    tail, batch, total, got, t0, shown = b"", [], 0, 0, time.time(), 0
    for chunk in stream(f"https://database.lichess.org/standard/lichess_db_standard_rated_{a.month}.pgn.zst", int(a.gb * 1e9)):
        got += len(chunk)
        text = b""
        while chunk:                        # архив склеен из нескольких частей zstd
            text += dec.decompress(chunk)
            chunk = dec.unused_data if dec.eof else b""
            if dec.eof:
                dec = new()
        parts = (tail + text).split(b"\n\n[Event ")
        tail = parts.pop()
        total += len(parts)
        for p in parts:
            if b"[%eval" in p:
                batch.append(p if p.startswith(b"[Event ") else b"[Event " + p)
        if len(batch) >= 400:
            q.put(batch)
            batch = []
        if got - shown >= 5e8:
            shown = got
            print(f"{(time.time() - t0) / 60:.1f} мин: {got / 1e9:.1f} ГБ, партий просмотрено {total:,}", flush=True)
    q.put(batch)
    for _ in ps:
        q.put(None)
    n, seen = 0, collections.Counter()
    for _ in ps:
        k, s = res.get()
        n += k
        seen.update(s)
    for p in ps:
        p.join()
    names = {u: c for u, c in seen.items() if c >= 5}
    json.dump(names, open(os.path.join(big, "names.json"), "w", encoding="utf-8"), ensure_ascii=False)
    print(f"ГОТОВО: просмотрено {total:,}, подошло {n:,}, игроков {len(seen):,}, с 5+ партиями {len(names):,}", flush=True)


if __name__ == "__main__":
    main()
