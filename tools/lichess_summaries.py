"""Этап 2, шаг 1: сводка каждой партии games.jsonl теми же функциями, что работают на сервере.

Пишет summaries.jsonl: строка — игрок, в games числа по партиям без ходов. Имён нет, как и в исходном файле.
python tools/lichess_summaries.py ПАПКА [--workers 4]
"""
import argparse
import json
import os
import sys
from concurrent.futures import ProcessPoolExecutor

import chess

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from app.core.cheat_model import game_summary          # noqa: E402
from lichess_check import cp                           # noqa: E402


def moves_of(g: dict):
    """Ходы игрока в виде, который понимает game_summary."""
    board, side = chess.Board(), g["c"] == "w"
    ev, clk, out = g["ev"], g["clk"], []
    for i, san in enumerate(g["moves"].split()):
        mine = board.turn == side
        if mine and i >= 2 and i < len(ev) and i < len(clk):
            a, b = cp(ev[i - 1]), cp(ev[i])
            if a is not None and b is not None:
                s = 1 if side else -1
                out.append({"move_number": i // 2 + 1, "cpl": max(0, (a - b) * s), "eval_before": a * s,
                            "legal": board.legal_moves.count(),
                            "duration_ms": max(0, clk[i - 2] - clk[i] + g["inc"] * 100) * 10})
        board.push_san(san)
    return out


def one(line: str) -> str:
    r = json.loads(line)
    games = []
    for g in r["games"]:
        try:
            s = game_summary(moves_of(g), g["elo"], g["base"], g["inc"])
        except ValueError:
            continue
        if not s:
            continue
        games.append({"at": g["at"], "elo": g["elo"], "opp": g["opp"], "prov": g["prov"], "base": g["base"], "inc": g["inc"],
                      "win": g["win"], "n": s["n"], "acpl": round(s["acpl"], 2), "match": round(s["match"], 4),
                      "blunders": s["blunders"], "mistakes": s["mistakes"], "cv": s["time_cv"] and round(s["time_cv"], 4),
                      "think": s["think_share"] and round(s["think_share"], 4), "fast": s["fast"], "n_times": s["n_times"]})
    return json.dumps({k: r[k] for k in ("id", "group", "label", "title")} | {"games": games}, ensure_ascii=False)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dir")
    ap.add_argument("--workers", type=int, default=4)
    a = ap.parse_args()
    out = os.path.join(a.dir, "summaries.jsonl")
    with open(os.path.join(a.dir, "games.jsonl"), encoding="utf-8") as f, open(out + ".tmp", "w", encoding="utf-8") as w, \
            ProcessPoolExecutor(a.workers) as pool:
        n = sum(w.write(x + "\n") > 0 for x in pool.map(one, f, chunksize=20))
    os.replace(out + ".tmp", out)
    print("игроков:", n)


if __name__ == "__main__":
    main()
