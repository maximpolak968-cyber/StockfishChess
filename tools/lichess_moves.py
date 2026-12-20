"""Этап 4, шаг 1: ходы игрока числами, чтобы признаки считались быстро и без шахматной доски.

Пишет moves.jsonl. Ход: [номер, потеря cp, оценка до хода, легальных ходов, мс, забрал в ответ, взятие, фигур на доске, был шах].
python tools/lichess_moves.py ПАПКА [--workers 8]
"""
import argparse
import json
import os
from concurrent.futures import ProcessPoolExecutor

import chess

from lichess_check import cp


def game(g):
    board, side, ev, clk, out, took = chess.Board(), g["c"] == "w", g["ev"], g["clk"], [], None
    for i, san in enumerate(g["moves"].split()):
        move = board.parse_san(san)
        cap = move.to_square if board.is_capture(move) else None
        if board.turn == side and 2 <= i < len(ev) and i < len(clk):
            a, b = cp(ev[i - 1]), cp(ev[i])
            if a is not None and b is not None:
                s = 1 if side else -1
                out.append([i // 2 + 1, max(0, (a - b) * s), a * s, board.legal_moves.count(), max(0, clk[i - 2] - clk[i] + g["inc"] * 100) * 10,
                            int(cap is not None and cap == took), int(cap is not None), chess.popcount(board.occupied), int(board.is_check())])
        took = cap
        board.push(move)
    return out


def one(line):
    r = json.loads(line)
    games = []
    for g in r["games"]:
        try:
            games.append({k: g[k] for k in ("elo", "opp", "base", "inc", "win")} | {"m": game(g)})
        except ValueError:
            continue
    return json.dumps({k: r[k] for k in ("id", "label", "title")} | {"games": games}, separators=(",", ":"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dir")
    ap.add_argument("--workers", type=int, default=8)
    a = ap.parse_args()
    out = os.path.join(a.dir, "moves.jsonl")
    with open(os.path.join(a.dir, "games.jsonl"), encoding="utf-8") as f, open(out + ".tmp", "w") as w, ProcessPoolExecutor(a.workers) as pool:
        print("игроков:", sum(w.write(x + "\n") > 0 for x in pool.map(one, f, chunksize=20)))
    os.replace(out + ".tmp", out)


if __name__ == "__main__":
    main()
