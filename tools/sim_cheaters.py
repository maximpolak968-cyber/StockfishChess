"""
Партии смоделированных читеров для замера: насколько часто античит их ловит (tools/fp_bench.py).

«Человек» — Stockfish с ограниченной силой (UCI_Elo), читер в части ходов берёт ход полного движка:
  full  — все ходы после дебюта от движка;
  half  — каждый второй ход от движка;
  spot  — движок только в ключевые моменты (лучший ход заметно сильнее второго), остальное сам;
  top3  — маскировка: случайный из трёх лучших ходов движка.
Время на ход: у «человека» разное (быстро в простых позициях, дольше в сложных), у подсказанного
хода — время на то, чтобы посмотреть подсказку (5–10 с).

    python tools/sim_cheaters.py --out sim.pgn --games 30 --elo 1400
"""
import argparse
import asyncio
import os
import random

import chess
import chess.engine
import chess.pgn

KINDS = ("full", "half", "spot", "top3")


async def play(kind, idx, elo, rnd, path):
    _, human = await chess.engine.popen_uci(path)
    _, strong = await chess.engine.popen_uci(path)
    await human.configure({"UCI_LimitStrength": True, "UCI_Elo": elo, "Threads": 1, "Hash": 16})
    await strong.configure({"Threads": 1, "Hash": 32})
    board = chess.Board()
    cheat_white = idx % 2 == 0
    clocks = {True: 300.0, False: 300.0}
    game = chess.pgn.Game()
    game.headers.update({"Event": f"sim {kind}", "Site": f"https://sim/{kind}{idx}",
                         "White": f"cheat_{kind}_{idx}" if cheat_white else f"human_{kind}_{idx}",
                         "Black": f"human_{kind}_{idx}" if cheat_white else f"cheat_{kind}_{idx}",
                         "WhiteElo": str(elo), "BlackElo": str(elo), "TimeControl": "300+0", "Variant": "Standard"})
    node = game
    try:
        ply = 0
        while not board.is_game_over() and ply < 160:
            me_cheat = board.turn == (chess.WHITE if cheat_white else chess.BLACK)
            hint = False
            if me_cheat and board.fullmove_number > 6:
                if kind == "full":
                    hint = True
                elif kind == "half":
                    hint = rnd.random() < 0.5
                elif kind in ("spot", "top3"):
                    hint = True
            if hint:
                infos = await strong.analyse(board, chess.engine.Limit(nodes=150000), multipv=3)
                infos = infos if isinstance(infos, list) else [infos]
                lines = [i for i in infos if i.get("pv")]
                if kind == "spot":
                    s = [i["score"].relative.score(mate_score=10000) for i in lines]
                    critical = len(s) >= 2 and s[0] - s[1] >= 150
                    if critical:
                        move = lines[0]["pv"][0]
                    else:
                        hint = False
                elif kind == "top3":
                    move = rnd.choice(lines)["pv"][0]
                else:
                    move = lines[0]["pv"][0]
            if not hint:
                move = (await human.play(board, chess.engine.Limit(time=0.05))).move
            n_legal = board.legal_moves.count()
            spent = rnd.uniform(5, 10) if hint else min(40.0, rnd.lognormvariate(0.6 + 0.04 * n_legal, 0.7))
            clocks[board.turn] = max(1.0, clocks[board.turn] - spent)
            board.push(move)
            node = node.add_variation(move)
            c = clocks[not board.turn]
            node.comment = f"[%clk {int(c // 3600)}:{int(c % 3600 // 60):02d}:{c % 60:04.1f}]"
            ply += 1
        game.headers["Result"] = board.result(claim_draw=True) if board.is_game_over() else "*"
    finally:
        await human.quit()
        await strong.quit()
    return str(game)


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--games", type=int, default=30)
    ap.add_argument("--elo", type=int, default=1400)
    ap.add_argument("--jobs", type=int, default=6)
    args = ap.parse_args()
    path = os.environ.get("STOCKFISH_PATH", "./stockfish")
    rnd = random.Random(7)
    sem = asyncio.Semaphore(args.jobs)
    out = []

    async def one(kind, i):
        async with sem:
            out.append(await play(kind, i, args.elo, random.Random(rnd.random()), path))

    await asyncio.gather(*(one(k, i) for k in KINDS for i in range(args.games)))
    with open(args.out, "w", encoding="utf-8") as f:
        f.write("\n\n".join(out) + "\n")
    print(f"партий: {len(out)}")


if __name__ == "__main__":
    asyncio.run(main())
