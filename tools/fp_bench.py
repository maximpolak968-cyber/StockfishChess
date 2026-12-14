"""
Замер античита на чужих партиях: сколько честных игроков он задел бы и скольких читеров поймал бы.

Партии прогоняются тем же разбором Stockfish (app/core/analysis.analyze_game_cpl, те же 250 000 узлов
и три лучших хода), что и на сервере, а оценка — теми же правилами (anticheat_rules, verdict).
База данных не нужна.

    # 1) разбор (долго; результат кэшируется, можно прервать и продолжить)
    python tools/fp_bench.py analyse games/*.pgn --out cache.jsonl --jobs 10
    # 2) отчёт
    python tools/fp_bench.py report cache.jsonl [--elo-shift -300] [--cheaters sim.jsonl]

PGN — например, партии турнира Lichess: https://lichess.org/api/tournament/{id}/games?clocks=true
(часы [%clk] нужны, чтобы знать время на ход).

--elo-shift: рейтинги Lichess выше наших примерно на 200–400. Сдвиг вниз делает проверку строже
к игроку (ожидаемая точность ниже) — так замер получается с запасом.
"""
import argparse
import asyncio
import io
import json
import os
import re
import sys
from collections import defaultdict
from statistics import fmean

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
for k, v in dict(BOT_TOKEN="1:bench", WEBHOOK_SECRET="bench", PUBLIC_BASE="http://localhost",
                 DATABASE_URL="postgresql://bench@127.0.0.1:1/bench", REDIS_URL="redis://fake:6379").items():
    os.environ.setdefault(k, v)

import chess.pgn  # noqa: E402

CLK = re.compile(r"\[%clk (\d+):(\d+):(\d+(?:\.\d+)?)\]")


def read_games(paths):
    for p in paths:
        with open(p, encoding="utf-8") as f:
            while True:
                g = chess.pgn.read_game(f)
                if g is None:
                    break
                h = g.headers
                if h.get("Variant", "Standard") != "Standard" or "FEN" in h:
                    continue
                tc = h.get("TimeControl", "-")
                if "+" not in tc:
                    continue
                base, inc = (int(x) for x in tc.split("+"))
                clocks, moves = [], []
                for node in g.mainline():
                    cm = node.comments if hasattr(node, "comments") else [node.comment]
                    m = CLK.search(" ".join(c for c in cm if c))
                    clocks.append(int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else None)
                    moves.append(node.move)
                if len(moves) < 20:
                    continue
                gid = h.get("Site", "").rsplit("/", 1)[-1] or h.get("GameId") or f"{p}:{len(moves)}"
                plain = chess.pgn.Game()
                node = plain
                for mv in moves:
                    node = node.add_variation(mv)
                yield {"id": gid, "white": h.get("White"), "black": h.get("Black"),
                       "white_elo": int(h.get("WhiteElo", "1500") or 1500), "black_elo": int(h.get("BlackElo", "1500") or 1500),
                       "base": base, "inc": inc, "clocks": clocks, "pgn": str(plain), "result": h.get("Result"),
                       "date": h.get("UTCDate", "") + " " + h.get("UTCTime", "")}


def durations(g):
    """Время на каждый ход (мс) по часам: прошлое показание своих часов − текущее + добавка."""
    out, last = [], {0: g["base"], 1: g["base"]}
    for i, c in enumerate(g["clocks"]):
        side = i % 2
        if c is None:
            out.append(None)
            continue
        out.append(max(0, int((last[side] - c + (g["inc"] if i >= 2 else 0)) * 1000)))
        last[side] = c
    return out


async def analyse(args):
    from app.core.analysis import analyze_game_cpl
    done = set()
    if os.path.exists(args.out):
        with open(args.out, encoding="utf-8") as f:
            done = {json.loads(line)["id"] for line in f if line.strip()}
    games = [g for g in read_games(args.pgn) if g["id"] not in done]
    if args.limit:
        games = games[: args.limit]
    print(f"к разбору {len(games)} партий (уже есть {len(done)})", flush=True)
    sem = asyncio.Semaphore(args.jobs)
    lock = asyncio.Lock()
    n = 0

    async def one(g):
        nonlocal n
        async with sem:
            _, _, data = await analyze_game_cpl(g["pgn"])
        if not data:
            return
        g = dict(g, moves=data, durations=durations(g))
        g.pop("pgn")
        async with lock:
            with open(args.out, "a", encoding="utf-8") as f:
                f.write(json.dumps(g, ensure_ascii=False) + "\n")
            n += 1
            if n % 25 == 0:
                print(f"разобрано {n} из {len(games)}", flush=True)

    await asyncio.gather(*(one(g) for g in games))
    print(f"готово: {n}", flush=True)


def side_moves(g, color):
    ci = 0 if color == "w" else 1
    out = []
    for i, m in enumerate(g["moves"]):
        if m["color"] != color:
            continue
        d = g["durations"][i] if i < len(g["durations"]) else None
        out.append({"move_number": m["num"], "cpl": m["cpl"], "duration_ms": d, "legal": m.get("legal"),
                    "eval_before": m.get("eval"), "best_match": m.get("best"), "top3": m.get("top3"),
                    "gap": m.get("gap"), "only_move": m.get("only"), "away_ms": None, "back_ms": None})
    return out


def evaluate(path, shift, group=False):
    from app.core import anticheat_rules as R
    from app.core.verdict import build
    rows = [json.loads(line) for line in open(path, encoding="utf-8") if line.strip()]
    rows.sort(key=lambda g: g.get("date", ""))
    per_player = defaultdict(list)
    games = []
    history = defaultdict(list)     # metrics прошлых партий игрока, от новых к старым — как на сервере
    for g in rows:
        for color, name, elo in (("w", g["white"], g["white_elo"]), ("b", g["black"], g["black_elo"])):
            if group and name.startswith("cheat_"):
                name = "_".join(name.split("_")[:2])          # все партии одного вида — один игрок (серия)
            res = R.assess_game(side_moves(g, color), rating=max(600, elo + shift), base_sec=g["base"])
            res = R.apply_series(res, history[name])
            history[name].insert(0, res["metrics"])
            rec = {"game": g["id"], "player": name, "elo": elo, "res": res}
            games.append(rec)
            per_player[name].append(rec)
    return games, per_player


def summarize(games, per_player, shift, title):
    from app.core import anticheat_rules as R
    from app.core.verdict import build
    assessed = [x for x in games if x["res"]["assessed"]]
    lv = defaultdict(int)
    for x in assessed:
        lv[x["res"]["level"]] += 1
    n = len(assessed) or 1
    print(f"\n=== {title} (сдвиг рейтинга {shift:+d}) ===")
    print(f"партий игроков: {len(games)}, оценено: {len(assessed)}")
    for k in (0, 1, 2, 3):
        print(f"  уровень {k}: {lv[k]:5d}  ({lv[k] / n:.1%})")
    reasons = defaultdict(int)
    for x in assessed:
        if x["res"]["level"] >= 2:
            reasons[x["res"]["reasons"][0].split(":")[0]] += 1
    if reasons:
        print("  причины уровня 2+:", dict(reasons))
    # игроки: счёт подозрений по порядку партий, автобан, карточка
    review = ban = red = 0
    multi = 0
    worst = []
    for name, recs in per_player.items():
        score, levels, total = 0, [], 0
        peak = 0
        for i, x in enumerate(recs):
            total += 1
            score = R.next_score(score, x["res"], new_player=total < R.BAN_MIN_GAMES)
            if x["res"]["assessed"]:
                levels.append(x["res"]["level"])
            peak = max(peak, score)
        if len(recs) >= 3:
            multi += 1
        hit_ban = R.should_autoban(peak, total, levels[-R.BAN_WINDOW:])
        review += peak >= R.REVIEW_SCORE
        ban += hit_ban
        ev = [{"level": x["res"]["level"], "metrics": x["res"]["metrics"]} for x in reversed(recs)]
        card = build(ev, rating=max(600, recs[-1]["elo"] + shift))
        red += card["light"] == "red"
        worst.append((peak, name, recs[-1]["elo"], len(recs), card["light"]))
    pn = len(per_player) or 1
    print(f"игроков: {len(per_player)} (из них с 3+ партиями: {multi})")
    print(f"  дошли до ручной проверки (счёт ≥ {R.REVIEW_SCORE}): {review} ({review / pn:.1%})")
    print(f"  попали бы под автобан: {ban} ({ban / pn:.1%})")
    print(f"  красная карточка: {red} ({red / pn:.1%})")
    worst.sort(reverse=True)
    print("  самые подозрительные: " + "; ".join(f"{s} очк., {e}, {k} парт., {c}" for s, _, e, k, c in worst[:5]))
    return {"levels": dict(lv), "assessed": len(assessed), "players": len(per_player), "review": review, "ban": ban, "red": red}


def report(args):
    games, per_player = evaluate(args.cache, args.elo_shift)
    summarize(games, per_player, args.elo_shift, "Честные партии")
    if args.cheaters:
        cg, cp = evaluate(args.cheaters, 0, group=True)     # смоделированные игроки уже в нашей шкале рейтинга
        kinds = defaultdict(list)
        for x in cg:
            kinds[x["player"].split("_")[1] if x["player"].startswith("cheat_") else "(соперник-движок без подсказок)"].append(x)
        print("\n=== Читеры (смоделированные) ===")
        for kind, xs in sorted(kinds.items()):
            a = [x for x in xs if x["res"]["assessed"]] or [None]
            caught = sum(1 for x in a if x and x["res"]["level"] >= 2)
            any_ = sum(1 for x in a if x and x["res"]["level"] >= 1)
            first = next((i + 1 for i, x in enumerate(xs) if x["res"]["assessed"] and x["res"]["level"] >= 2), None)
            print(f"  {kind}: партий {len(xs)}, оценено {len([x for x in xs if x['res']['assessed']])}, "
                  f"уровень 2+ (выплата на проверку) {caught / len(a):.0%}, уровень 1+ {any_ / len(a):.0%}; "
                  f"первый уровень 2 — в партии №{first or '—'}")
        from app.core import anticheat_rules as R
        from app.core.verdict import build
        for name, recs in sorted(cp.items()):
            if not name.startswith("cheat_"):
                continue
            score, levels = 0, []
            for i, x in enumerate(recs):
                score = R.next_score(score, x["res"], new_player=i + 1 < R.BAN_MIN_GAMES)
                if x["res"]["assessed"]:
                    levels.append(x["res"]["level"])
            ev = [{"level": x["res"]["level"], "metrics": x["res"]["metrics"]} for x in reversed(recs)]
            card = build(ev, rating=recs[-1]["elo"])
            print(f"    {name}: счёт {score}, автобан {'да' if R.should_autoban(score, len(recs), levels[-R.BAN_WINDOW:]) else 'нет'}, карточка {card['light']}")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("analyse")
    a.add_argument("pgn", nargs="+")
    a.add_argument("--out", required=True)
    a.add_argument("--jobs", type=int, default=4)
    a.add_argument("--limit", type=int, default=0)
    r = sub.add_parser("report")
    r.add_argument("cache")
    r.add_argument("--elo-shift", type=int, default=0)
    r.add_argument("--cheaters")
    args = ap.parse_args()
    if args.cmd == "analyse":
        asyncio.run(analyse(args))
    else:
        report(args)


if __name__ == "__main__":
    main()
