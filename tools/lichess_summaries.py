"""Этап 2, шаг 1: сводка каждой партии games.jsonl теми же функциями, что работают на сервере.

Пишет summaries.jsonl: строка — игрок, в games числа по партиям без ходов. Имён нет, как и в исходном файле.
python tools/lichess_summaries.py ПАПКА [--workers 4]
"""
import argparse
import json
import os
import sys
from concurrent.futures import ProcessPoolExecutor
from statistics import fmean, median, pstdev

import chess

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from app.core.cheat_model import game_summary          # noqa: E402
from app.core.anticheat_rules import DECIDED_CP, FORCED_LEGAL, OPENING_SKIP   # noqa: E402
from lichess_check import cp                           # noqa: E402

FLOOR = 1.5            # секунд: всё, что быстрее, считаем одинаково быстрым


def moves_of(g: dict):
    """Ходы игрока в виде, который понимает game_summary."""
    board, side = chess.Board(), g["c"] == "w"
    ev, clk, out, took = g["ev"], g["clk"], [], None
    for i, san in enumerate(g["moves"].split()):
        mine = board.turn == side
        if mine and i >= 2 and i < len(ev) and i < len(clk):
            a, b = cp(ev[i - 1]), cp(ev[i])
            if a is not None and b is not None:
                s = 1 if side else -1
                out.append({"move_number": i // 2 + 1, "cpl": max(0, (a - b) * s), "eval_before": a * s,
                            "legal": board.legal_moves.count(),
                            "duration_ms": max(0, clk[i - 2] - clk[i] + g["inc"] * 100) * 10})
                out[-1]["opening"] = i // 2 + 1 <= OPENING_SKIP
        move = board.parse_san(san)
        cap = move.to_square if board.is_capture(move) else None
        if mine and out and out[-1]["move_number"] == i // 2 + 1:
            out[-1]["recapture"] = cap is not None and cap == took      # очевидный ход: забрал в ответ
        took = cap
        board.push(move)
    return out


def rhythm(ms: list, g: dict) -> dict:
    """Ритм и дебют. Время не меньше FLOOR: на Lichess есть предходы, у нас их нет."""
    crit = [m for m in ms if not m["opening"] and m["legal"] > FORCED_LEGAL and abs(m["eval_before"]) <= DECIDED_CP]
    op = [m for m in ms if m["opening"]]
    budget = g["base"] / 40 + g["inc"]
    t = [max(FLOOR, m["duration_ms"] / 1000) for m in crit]
    rec = [max(FLOOR, m["duration_ms"] / 1000) for m in ms if not m["opening"] and m.get("recapture")]
    oth = [max(FLOOR, m["duration_ms"] / 1000) for m in crit if not m.get("recapture")]
    return {"cvf": round(pstdev(t) / fmean(t), 4), "medt": round(median(t) / fmean(t), 4), "quick": round(sum(x <= budget / 4 for x in t) / len(t), 4),
            "top": round(max(t) / sum(t) * len(t), 3), "op_loss": round(fmean(min(m["cpl"], 300) for m in op), 2) if op else None,
            "op_t": round(fmean(max(FLOOR, m["duration_ms"] / 1000) for m in op) / budget, 4) if op else None,
            "rec": round(fmean(rec) / fmean(oth), 4) if len(rec) >= 2 and oth else None}


def one(line: str) -> str:
    r = json.loads(line)
    games = []
    for g in r["games"]:
        try:
            ms = moves_of(g)
            s = game_summary(ms, g["elo"], g["base"], g["inc"])
        except ValueError:
            continue
        if not s:
            continue
        games.append({"at": g["at"], "elo": g["elo"], "opp": g["opp"], "prov": g["prov"], "base": g["base"], "inc": g["inc"],
                      "win": g["win"], "n": s["n"], "acpl": round(s["acpl"], 2), "match": round(s["match"], 4),
                      "blunders": s["blunders"], "mistakes": s["mistakes"], "cv": s["time_cv"] and round(s["time_cv"], 4),
                      "think": s["think_share"] and round(s["think_share"], 4), "fast": s["fast"], "n_times": s["n_times"]} | rhythm(ms, g))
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
