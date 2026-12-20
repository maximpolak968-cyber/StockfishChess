"""Читеры с точными метками: партии честных игроков, в которые подставлены ходы движка.

У помеченных на Lichess метка стоит на аккаунте: неизвестно, в каких партиях и как человек жульничал.
Здесь известно всё. Семь способов:
  full     — все ходы после дебюта по движку, время ровное (посмотрел и сходил)
  human    — все ходы по движку, но время своё, с небольшой задержкой
  half     — примерно каждый второй ход
  key      — только там, где сам надолго задумался
  losing   — включает, когда стало хуже, и играет так до перевеса
  weak     — движок, которому нарочно занизили силу (часто берёт 2–3-й ход)
  some     — как human, но только в 4 партиях из 10, остальные честные

Потеря «движкового» хода берётся из замера: настоящий Stockfish с малым временем, оценённый более глубоким
(шум оценок тот же, что у обычных ходов). После подсказки оценка позиции сдвигается на сбережённое.

python tools/synth_cheaters.py ПАПКА --engine stockfish   — замер, engine_loss.json
python tools/synth_cheaters.py ПАПКА                      — synth.jsonl (id — тот же, что у честного игрока)
"""
import argparse
import json
import os
import random
import sys
from concurrent.futures import ProcessPoolExecutor

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from app.core.cheat_features import game_features     # noqa: E402

KEYS = ("n", "cpl", "ev", "legal", "ms", "rec", "cap", "pieces")
KINDS = ("full", "human", "half", "key", "losing", "weak", "some")
LIMIT = 15
LOSS = None


# ---------------------------------------------------------------- замер движка

def measure(job):
    """[(потеря, |оценка| до хода)] для ходов быстрого движка."""
    import chess
    import chess.engine
    path, fens = job
    out = []
    with chess.engine.SimpleEngine.popen_uci(path) as fast, chess.engine.SimpleEngine.popen_uci(path) as deep:
        for e in (fast, deep):
            e.configure({"Threads": 1, "Hash": 32})
        val = lambda b, s: deep.analyse(b, chess.engine.Limit(nodes=400000), game=object())["score"].pov(s).score(mate_score=10000)
        for fen in fens:
            b = chess.Board(fen)
            s = b.turn
            mv = fast.play(b, chess.engine.Limit(nodes=60000), game=object()).move
            a = val(b, s)
            b.push(mv)
            if not b.is_game_over():
                out.append((max(0, a - val(b, s)), abs(a)))
    return out


def positions(path, n):
    import chess
    rnd, out = random.Random(1), []
    lines = open(os.path.join(path, "games.jsonl"), encoding="utf-8").readlines()
    while len(out) < n:
        r = json.loads(rnd.choice(lines))
        if r["label"] or not r["games"]:
            continue
        b, mv = chess.Board(), rnd.choice(r["games"])["moves"].split()
        if len(mv) < 30:
            continue
        for san in mv[:rnd.randint(20, len(mv) - 2)]:
            b.push_san(san)
        if b.legal_moves.count() > 3:
            out.append(b.fen())
    return out


# ---------------------------------------------------------------- подстановка

def cheat(g, kind, rnd):
    """Ходы партии g, сыгранной с подсказками."""
    budget = g["base"] / 40 + g["inc"]
    start = rnd.randint(4, 12)
    own = sorted(m[4] for m in g["m"])
    long_think = own[int(len(own) * rnd.uniform(.65, .8))]
    pace, lag = budget * rnd.uniform(.5, 1.1), rnd.uniform(.5, min(4, budget * .4))
    gain, out, on, left, won = 0, [], False, float(g["base"]), 0
    for m in g["m"]:
        n, cpl, ev, legal, ms = m[:5]
        ev2 = max(-3000, min(3000, ev + gain))
        if kind == "losing":
            on = ev2 <= -80 if not on else ev2 < 150
        use = n >= start and legal > 1 and {"half": rnd.random() < .5, "key": ms >= long_think, "losing": on}.get(kind, True)
        sec = ms / 1000
        if use:
            best = rnd.choice(LOSS)
            if kind == "weak" and rnd.random() < .45:
                best += rnd.uniform(10, 70)
            best = min(best, cpl) if kind in ("human", "some") and cpl <= 5 else best
            gain += cpl - best
            cpl = round(best)
            sec = pace * rnd.lognormvariate(0, .35) if kind == "full" else sec + lag * rnd.uniform(.5, 1.5)
        sec = min(sec, max(.3, left * .15))             # не проигрывает по времени из-за подсказок
        left += g["inc"] - sec
        out.append([n, cpl, round(ev2), legal, round(sec * 1000)] + m[5:])
        won = won + 1 if ev2 > 900 else 0
        if won >= 5:                                    # соперник сдался
            break
    return out


def feats(ms, g):
    f = game_features([dict(zip(KEYS, m)) for m in ms], g["base"], g["inc"])
    return {"elo": g["elo"], "opp": g["opp"], "base": g["base"], "inc": g["inc"],
            "f": {k: v if v is None else round(v, 4) for k, v in f.items()}} if f else None


def init(loss):
    global LOSS
    LOSS = loss


def one(line):
    r = json.loads(line)
    if r["label"]:
        return ""
    games, out = [g for g in r["games"] if g["base"] + 40 * g["inc"] >= 180], []
    for kind in KINDS:
        rnd, res = random.Random(r["id"] + kind), []
        for g in games:
            bad = kind != "some" or rnd.random() < .4
            f = feats(cheat(g, kind, rnd) if bad else g["m"], g)
            if f:
                res.append(f)
            if len(res) >= LIMIT:
                break
        if len(res) >= 5:
            out.append(json.dumps({"id": r["id"], "label": 1, "kind": kind, "title": r["title"], "games": res}, separators=(",", ":")) + "\n")
    return "".join(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dir")
    ap.add_argument("--engine")
    ap.add_argument("--positions", type=int, default=1600)
    ap.add_argument("--workers", type=int, default=8)
    a = ap.parse_args()
    lp = os.path.join(a.dir, "engine_loss.json")
    if a.engine:
        F = positions(a.dir, a.positions)
        with ProcessPoolExecutor(a.workers) as pool:
            res = [x for part in pool.map(measure, [(a.engine, F[i::a.workers]) for i in range(a.workers)]) for x in part]
        loss = sorted(c for c, ev in res if ev <= 800)
        json.dump(loss, open(lp, "w"))
        q = lambda p: loss[int(len(loss) * p)]
        print(f"позиций {len(loss)}: средняя потеря {sum(min(c, 500) for c in loss) / len(loss):.1f}, половина до {q(.5)}, 90% до {q(.9)}, 99% до {q(.99)}")
        return
    out = os.path.join(a.dir, "synth.jsonl")
    with open(os.path.join(a.dir, "moves.jsonl")) as f, open(out + ".tmp", "w") as w, \
            ProcessPoolExecutor(a.workers, initializer=init, initargs=(json.load(open(lp)),)) as pool:
        n = sum(w.write(x) > 0 for x in pool.map(one, f, chunksize=20))
    os.replace(out + ".tmp", out)
    print("игроков:", n)


if __name__ == "__main__":
    main()
