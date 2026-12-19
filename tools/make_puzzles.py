"""
Делает задачи дня из разобранных партий: выигрывает только один ход.

  python tools/make_puzzles.py --games разбор.jsonl --pgn партии1.pgn партии2.pgn --sf путь/к/stockfish --out app/data/puzzles.json

Каждый ход решения проверяет движок: лучший ход должен быть намного сильнее второго (разница
шансов на победу от 0.30), иначе у задачи было бы два ответа. Имена игроков в файл не попадают.
"""
import argparse
import hashlib
import json
import math
import sys
import time
from concurrent.futures import ProcessPoolExecutor

import chess
import chess.engine
import chess.pgn

NODES = 300_000
MIN_DIFF = 0.30        # на сколько лучший ход выгоднее второго по шансам на победу (0..1)
MAX_PLIES = 5          # не больше трёх ходов решающего и двух ответов соперника


def win(cp):
    return 1 / (1 + math.exp(-0.00368208 * max(-2000, min(2000, cp))))


def candidates(args):
    """Из разбора берём позиции, где выигрывает только один ход."""
    data = {}
    for line in open(args.games, encoding="utf-8"):
        g = json.loads(line)
        data[g["id"]] = g
    out = []
    for path in args.pgn:
        with open(path, encoding="utf-8") as f:
            while True:
                game = chess.pgn.read_game(f)
                if game is None:
                    break
                g = data.get(game.headers.get("GameId"))
                if not g:
                    continue
                moves = list(game.mainline_moves())
                board = game.board()
                for i, mv in enumerate(moves):
                    m = g["moves"][i] if i < len(g["moves"]) else None
                    if m and i >= 8 and m["legal"] > 3 and (m["gap"] or 0) >= 150 and m["eval"] >= 150:
                        out.append((board.fen(), moves[i - 1].uci()))
                    board.push(mv)
    return out


def trivial(board, mv):
    """Один ход, который видит любой: забрать незащищённую фигуру, увести свою из-под боя, уйти от шаха."""
    if board.is_check() or mv.promotion:
        return True
    if board.is_capture(mv):
        return not board.is_attacked_by(not board.turn, mv.to_square)
    return board.is_attacked_by(not board.turn, mv.from_square) and not board.gives_check(mv)


def solve(job):
    fen, last, sf = job
    board = chess.Board(fen)
    line, mate = [], False
    try:
        with chess.engine.SimpleEngine.popen_uci(sf) as eng:
            eng.configure({"Threads": 1, "Hash": 32})
            while len(line) < MAX_PLIES:
                infos = eng.analyse(board, chess.engine.Limit(nodes=NODES), multipv=2)
                best = infos[0]["pv"][0]
                s1 = infos[0]["score"].relative
                if len(infos) > 1:
                    s2 = infos[1]["score"].relative
                    both_mate1 = s1.mate() == 1 and s2.mate() == 1      # любой мат в один ход засчитаем
                    if not both_mate1 and win(s1.score(mate_score=10000)) - win(s2.score(mate_score=10000)) < MIN_DIFF:
                        break
                elif not line:
                    break                                               # единственный легальный ход — не задача
                if win(s1.score(mate_score=10000)) < 0.65:
                    break
                quiet = not board.is_capture(best) and not board.gives_check(best) and not best.promotion
                line.append((best.uci(), quiet))
                board.push(best)
                if board.is_checkmate():
                    mate = True
                    break
                if board.is_game_over() or len(line) >= MAX_PLIES:
                    break
                reply = eng.play(board, chess.engine.Limit(nodes=NODES)).move
                line.append((reply.uci(), False))
                board.push(reply)
                if board.is_game_over():
                    break
    except chess.engine.EngineError:
        return None
    if len(line) % 2 == 0:          # последний ход — всегда за решающим
        line = line[:-1]
    own = line[0::2]
    if not own:
        return None
    start = chess.Board(fen)
    first = chess.Move.from_uci(own[0][0])
    retake = start.is_capture(first) and first.to_square == chess.parse_square(last[2:4])
    if len(own) == 1 and not mate and (retake or trivial(start, first)):
        return None
    # Насколько трудно найти: длина, тихие ходы (без взятия и шаха), мат заметнее, выбор из большего числа ходов
    score = len(own) + 2 * sum(q for _, q in own) + (0 if mate else 1) - (1 if retake else 0) + start.legal_moves.count() / 60
    return {"id": hashlib.sha1(fen.encode()).hexdigest()[:10], "fen": fen, "last": last,
            "line": [u for u, _ in line], "mate": mate, "score": score}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--games", required=True)
    p.add_argument("--pgn", nargs="+", required=True)
    p.add_argument("--sf", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--workers", type=int, default=6)
    p.add_argument("--limit", type=int, default=0)
    a = p.parse_args()
    t = time.time()
    c = sorted(set(candidates(a)), key=lambda x: hashlib.sha1(x[0].encode()).hexdigest())
    print(f"кандидатов {len(c)}, {time.time() - t:.0f} c", flush=True)
    if a.limit:
        c = c[:a.limit]
    found = {}
    with ProcessPoolExecutor(a.workers) as ex:
        for n, r in enumerate(ex.map(solve, [(f, l, a.sf) for f, l in c], chunksize=4), 1):
            if r:
                found[r["id"]] = r
            if n % 200 == 0:
                print(f"{n}/{len(c)}: задач {len(found)}, {time.time() - t:.0f} c", flush=True)
    ranked = sorted(found.values(), key=lambda x: (x["score"], x["id"]))
    for n, x in enumerate(ranked):          # делим поровну: лёгкая, средняя и трудная — по одной на день
        x["level"] = ("easy", "medium", "hard")[n * 3 // len(ranked)]
        del x["score"]
    items = sorted(ranked, key=lambda x: x["id"])
    with open(a.out, "w", encoding="utf-8", newline="\n") as f:
        f.write("[\n" + ",\n".join(json.dumps(x, separators=(",", ":")) for x in items) + "\n]\n")
    cnt = {k: sum(x["level"] == k for x in items) for k in ("easy", "medium", "hard")}
    print(f"готово: {len(items)} {cnt}, {time.time() - t:.0f} c")


if __name__ == "__main__":
    sys.exit(main())
