"""Этап 4, шаг 2: признаки партий новой модели и оценка тех же партий нынешней моделью.

python tools/cheat_dataset.py ПАПКА [--workers 8]   →   features.jsonl
"""
import argparse
import json
import os
import sys
from concurrent.futures import ProcessPoolExecutor

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
from app.core.cheat_features import game_features                                     # noqa: E402
from app.core.cheat_model import ForestModel, game_summary, player_features           # noqa: E402

KEYS = ("n", "cpl", "ev", "legal", "ms", "rec", "cap", "pieces")
LIMIT = 15             # партий на игрока, как на сервере (WINDOW)
OLD = None


def one(line):
    global OLD
    OLD = OLD or ForestModel.load(os.path.join(ROOT, "app", "models", "cheat_model.json.gz"))
    r = json.loads(line)
    games, used = [], []
    for g in r["games"]:
        f = game_features([dict(zip(KEYS, m)) for m in g["m"]], g["base"], g["inc"]) if g["base"] + 40 * g["inc"] >= 180 else None
        if f:
            games.append({k: g[k] for k in ("elo", "opp", "base", "inc")} | {"f": {k: v if v is None else round(v, 4) for k, v in f.items()}})
            used.append(g)

    def old(gs, rating=None):
        s = [game_summary([{"move_number": m[0], "cpl": m[1], "eval_before": m[2], "legal": m[3], "duration_ms": m[4]} for m in g["m"]],
                          rating or g["elo"], g["base"], g["inc"]) for g in gs]
        f = player_features(s)
        return round(OLD.predict(f), 4) if f else None
    return json.dumps({k: r[k] for k in ("id", "label", "title")} | {
        "old": old(used[:LIMIT]), "old1200": old(used[:LIMIT], 1200), "old5": old(used[:5]), "games": games}, separators=(",", ":"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dir")
    ap.add_argument("--workers", type=int, default=8)
    a = ap.parse_args()
    out = os.path.join(a.dir, "features.jsonl")
    with open(os.path.join(a.dir, "moves.jsonl")) as f, open(out + ".tmp", "w") as w, ProcessPoolExecutor(a.workers) as pool:
        print("игроков:", sum(w.write(x + "\n") > 0 for x in pool.map(one, f, chunksize=20)))
    os.replace(out + ".tmp", out)


if __name__ == "__main__":
    main()
