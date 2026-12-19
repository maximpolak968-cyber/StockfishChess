"""
Разбор партии словами: вид и объяснение каждого хода, ключевые моменты, точность по стадиям и итог тренера.
Всё считается из готовых оценок движка (game_review.data), сам движок здесь не нужен.
"""
import io
import math
from typing import Dict, List, Optional

import chess
import chess.pgn

from app.core import coach, openings
from app.core.anticheat_rules import win_chance

# Потеря шансов на победу за ход, в процентных пунктах (пороги Lichess)
MARKS = ((15.0, "blunder"), (10.0, "mistake"), (5.0, "inaccuracy"))
CLASSES = ("brilliant", "great", "best", "good", "book", "inaccuracy", "mistake", "blunder")
PHASES = (("opening", "Дебют"), ("middle", "Середина игры"), ("end", "Эндшпиль"))

LESSONS = {   # вид ошибки → (как назвать, что делать)
    "threat": ("не заметили угрозу, которая уже стояла на доске", "Перед каждым ходом спрашивайте себя: что соперник хотел последним ходом?"),
    "hang": ("оставляли фигуры под боем", "Перед тем как отпустить фигуру, проверьте, кто бьёт поле, на которое она встаёт, и что осталось без защиты."),
    "fork": ("попадали под вилку", "Следите за конями и ферзём соперника, когда две ваши фигуры стоят без защиты."),
    "mated": ("пропустили мат своему королю", "Если фигуры соперника рядом с королём, сначала проверьте все его шахи."),
    "missed_mate": ("не увидели свой мат", "Когда король соперника открыт, посчитайте каждый шах до конца."),
    "missed_win": ("не забрали материал, который можно было выиграть", "После каждого хода соперника смотрите, не осталось ли что-то без защиты."),
    "promotion": ("пропустили проходную пешку", "Проходную останавливают заранее: ставьте фигуру перед ней."),
    "stalemate": ("дали пат", "Когда побеждаете, оставляйте королю соперника хотя бы один ход."),
    "weak": ("делали пассивные ходы", "Если тактики нет, улучшайте самую плохо стоящую фигуру."),
}


def mark_of(loss: float) -> Optional[str]:
    return next((name for lim, name in MARKS if loss >= lim), None)


def accuracy(losses: List[float]) -> Optional[int]:
    """Точность игры 0–100 % — формула Lichess по средней потере шансов каждого хода."""
    if not losses:
        return None
    xs = [max(0.0, min(100.0, 103.1668 * math.exp(-0.04354 * x) - 3.1669)) for x in losses]
    return round(sum(xs) / len(xs))


def _rank(board: chess.Board, after: chess.Board, mv: chess.Move, row: list, loss: float, before: float, win_after: float,
          prev: Optional[chess.Move], prev_loss: float) -> str:
    """Вид хода без ошибки: блестящий, сильный, лучший, хороший."""
    is_best = row[2] == mv.uci()
    if not is_best:
        return "best" if loss < 0.5 else "good"
    piece = coach.VALUE[board.piece_type_at(mv.from_square)]
    cap = board.piece_type_at(mv.to_square)
    if piece >= 3 and win_after >= 50 and before < 95 and not mv.promotion and not board.is_check():
        takers = [coach.VALUE[after.piece_type_at(a)] for a in after.attackers(after.turn, mv.to_square)
                  if chess.Move(a, mv.to_square) in after.legal_moves]
        cost = piece - (coach.VALUE[cap] if cap else 0)
        if takers and cost >= 2 and (min(takers) < piece - 1 or not after.is_attacked_by(board.turn, mv.to_square)):
            return "brilliant"
    alts = row[5] if len(row) > 5 else []
    retake = prev is not None and prev.to_square == mv.to_square
    if len(alts) > 1 and before - win_chance(alts[1][1]) >= (10 if prev_loss >= 10 else 20) and not retake and not board.is_check() \
            and not (cap and not after.is_attacked_by(after.turn, mv.to_square)):
        return "great"
    return "best"


def _praise(kind: str, board: chess.Board, mv: chess.Move, row: list, prev: Optional[chess.Move], mine: bool) -> str:
    san = board.san(mv)
    tactic = row[2] == mv.uci() and len(row) > 3 and row[3] and coach.motif(board, row[3]) not in ("quiet", "win", "hanging", "sacrifice")
    text = coach.why_good(board, row[3], mine) if tactic else f"{{{san}}} {coach.idea(board, row[3] if row[2] == mv.uci() else [mv.uci()] + row[4], prev)}."
    if kind == "brilliant":
        text += " Фигуру отдают не зря: взять её соперник не может без потерь." if mine else " Фигуру отдают не зря: взять её без потерь нельзя."
    elif kind == "great":
        alt = coach.parse(board, row[5][1][0])
        text += f" Единственный сильный ход: уже {{{board.san(alt)}}} отпускал перевес." if alt and row[0] >= 100 else " Это единственный ход, который держит позицию."
    return text


def build(pgn: str, data: Optional[List[list]], me: str = "w", outcome: str = "", reason: str = "") -> Dict:
    """Ходы партии с позициями; если есть разбор — с оценками, объяснениями, лучшими ходами и итогом."""
    game = chess.pgn.read_game(io.StringIO(pgn or ""))
    board = game.board() if game else chess.Board()
    moves = list(game.mainline_moves()) if game else []
    sans, b = [], board.copy()
    for m in moves:
        sans.append(b.san(m))
        b.push(m)
    name, idea, book = openings.find(sans)
    plies, losses, stage = [], {"w": [], "b": []}, {}
    counts = {c: dict.fromkeys(CLASSES, 0) for c in "wb"}
    prev, prev_loss, endgame = None, 0.0, False
    for i, mv in enumerate(moves):
        side = "w" if board.turn else "b"
        mine = side == me
        p = {"san": sans[i], "from": chess.square_name(mv.from_square), "to": chess.square_name(mv.to_square), "side": side}
        row = data[i] if data and i < len(data) else None
        after = board.copy(stack=False)
        after.push(mv)
        loss = 0.0
        if row and row[0] is not None and row[1] is not None:
            rich = len(row) > 3
            before, win_after = win_chance(row[0]), win_chance(row[0] - row[1])
            loss = max(0.0, before - win_after)
            losses[side].append(loss)
            endgame = endgame or coach.endgame(board)
            phase = "end" if endgame else "opening" if i < 20 else "middle"
            stage.setdefault(phase, {"w": [], "b": []})[side].append(loss)
            p["win"] = [round(before), round(win_after)]                        # шансы того, кто ходил: до и после
            p["white"] = round(win_after if side == "w" else 100 - win_after)   # шансы белых после хода — для шкалы
            mark = mark_of(loss)
            best = coach.parse(board, row[2]) if row[2] and row[2] != mv.uci() else None
            line = row[3] if rich and row[3] else [row[2]]
            if mark:
                p["mark"] = p["cls"] = mark
                if best:
                    p["best"] = {"san": board.san(best), "from": row[2][:2], "to": row[2][2:4]}
                if best and rich:
                    p["kind"], p["why"] = coach.bad(board, mv, row[4], row[3], before, win_after, mine)
                    if prev_loss >= 10 and p["kind"] in ("missed_win", "missed_mate", "weak"):
                        p["why"] = ("Соперник только что ошибся, а вы этим не воспользовались. " if mine else "Вы только что ошиблись, но соперник этого не заметил. ") + p["why"]
                    threat = coach.stops(board, mv, row[4], best)
                    p["best_why"] = coach.why_good(board, line, mine, threat)
                    p["reply"] = coach.view_line(after, row[4], 5)
                    p["best_line"] = coach.view_line(board, line, 5)
                    if mine:
                        p["dests"] = coach.dests(board)
                        p["hints"] = coach.hints(board, line, False, threat)
            else:
                p["cls"] = "book" if i < book else _rank(board, after, mv, row, loss, before, win_after, prev, prev_loss)
                if rich:
                    if i < book:
                        p["text"] = f"{{{sans[i]}}} {coach.about(board, mv, prev)}. Ход по теории" + (f": {name}." if name and i == book - 1 else ".")
                    else:
                        p["text"] = _praise(p["cls"], board, mv, row, prev, mine)
                    if best and loss >= 2 and i >= book:          # хороший ход, но есть чуть точнее
                        p["best"] = {"san": board.san(best), "from": row[2][:2], "to": row[2][2:4]}
                        p["text"] += f" Чуть точнее {{{board.san(best)}}}: {coach.about(board, best, prev)}."
            counts[side][p["cls"]] += 1
        board.push(mv)
        p["fen"] = board.board_fen()
        if board.is_check():
            p["check"] = chess.square_name(board.king(board.turn))
        plies.append(p)
        prev, prev_loss = mv, loss
    reviewed = bool(losses["w"] or losses["b"])
    out = {"plies": plies, "reviewed": reviewed,
           "summary": {c: {"accuracy": accuracy(losses[c]), **counts[c]} for c in "wb"} if reviewed else None}
    if reviewed and any("text" in p or "why" in p for p in plies):
        foe = "b" if me == "w" else "w"
        phases = [{"name": title, "me": accuracy(stage[k][me]), "foe": accuracy(stage[k][foe])} for k, title in PHASES
                  if k in stage and len(stage[k][me]) >= 2 and len(stage[k][foe]) >= 2]
        out["report"] = {"opening": name, "phases": phases, "moments": moments(plies, me),
                         "text": story(plies, me, outcome, reason, name, idea, book, phases, out["summary"])}
    return out


def moments(plies: List[dict], me: str) -> List[dict]:
    """Главные места партии: свои большие ошибки, свои сильные ходы и ошибка соперника, которая всё решила."""
    drop = lambda p: p["win"][0] - p["win"][1]
    own = sorted((i for i, p in enumerate(plies) if p["side"] == me and p.get("mark") in ("blunder", "mistake")), key=lambda i: -drop(plies[i]))[:4]
    foe = sorted((i for i, p in enumerate(plies) if p["side"] != me and p.get("mark") == "blunder"), key=lambda i: -drop(plies[i]))[:1]
    good = [i for i, p in enumerate(plies) if p["side"] == me and p.get("cls") in ("brilliant", "great")]
    good = sorted(good, key=lambda i: plies[i]["cls"] != "brilliant")[:2]
    return [{"ply": i + 1, "cls": plies[i]["cls"]} for i in sorted(own + foe + good)]


def story(plies: List[dict], me: str, outcome: str, reason: str, name: Optional[str], idea: str, book: int, phases: List[dict], summary: dict) -> List[str]:
    """Итог партии в нескольких фразах. Каждая проверяется по оценкам, лишнего не говорим."""
    out = []
    num = lambda i: f"{i // 2 + 1}-й ход"
    drop = lambda i: plies[i]["win"][0] - plies[i]["win"][1]
    mine = lambda i: plies[i]["side"] == me
    marks = [i for i, p in enumerate(plies) if p.get("mark") in ("blunder", "mistake")]
    last = next((p["white"] for p in reversed(plies) if "white" in p), 50)
    end = last if me == "w" else 100 - last
    # что решило партию
    loser = {"win": False, "loss": True}.get(outcome)
    key = [i for i in marks if loser is not None and mine(i) == loser and plies[i]["win"][0] >= 35]
    if "time" in (reason or "") and (outcome == "loss" and end >= 60 or outcome == "win" and end <= 40):
        out.append(f"Партию решило время: на доске у {'вас' if outcome == 'loss' else 'соперника'} было лучше, {end if outcome == 'loss' else 100 - end}% шансов.")
    elif key:
        i = max(key, key=drop)
        p = plies[i]
        out.append(f"Партию решил {num(i)}, {{{p['san']}}}: {'ваши шансы' if mine(i) else 'шансы соперника'} упали с {p['win'][0]}% до {p['win'][1]}%.")
    elif marks:
        i = max(marks, key=drop)
        p = plies[i]
        out.append(f"Самая большая ошибка — {num(i)}, {{{p['san']}}}{' у соперника' if not mine(i) else ''}: шансы упали с {p['win'][0]}% до {p['win'][1]}%.")
    else:
        out.append("Крупных ошибок не было ни у вас, ни у соперника." if outcome != "loss" else "Крупных ошибок у вас не было: перевес соперник набрал по чуть-чуть.")
    missed = max((i for i in marks if mine(i) and plies[i]["win"][0] >= 80 and plies[i]["win"][1] <= 60), key=drop, default=None)
    if missed is not None and outcome != "win" and f"{num(missed)}," not in out[0]:
        out.append(f"У вас была выигранная позиция, но {num(missed)}, {{{plies[missed]['san']}}}, её упустил.")
    # чему учиться
    kinds: Dict[str, int] = {}
    price: Dict[str, float] = {}         # урок выбираем по тому, сколько шансов стоили такие ошибки
    for i in marks:
        if mine(i) and plies[i].get("kind"):
            k = plies[i]["kind"]
            kinds[k] = kinds.get(k, 0) + 1
            price[k] = price.get(k, 0) + drop(i) * (0.5 if k == "weak" else 1)
    if kinds:
        k = max(price, key=price.get)
        times = f" ({kinds[k]} {coach.times(kinds[k])})" if kinds[k] > 1 else ""
        out.append(f"Над чем работать: вы {LESSONS[k][0]}{times}. {LESSONS[k][1]}")
    elif summary[me]["accuracy"] and summary[me]["accuracy"] >= 85:
        out.append("Сыграно чисто: ни одной крупной ошибки.")
    ph = [x for x in phases if x["me"] is not None]
    if len(ph) > 1:
        worst, top = min(ph, key=lambda x: x["me"]), max(ph, key=lambda x: x["me"])
        if top["me"] - worst["me"] >= 8:
            out.append(f"Лучше всего вы сыграли {coach.IN_PHASE[top['name']]}, слабее {coach.IN_PHASE[worst['name']]}.")
    if name:
        out.append(f"{name if name.startswith('Дебют') else 'Дебют: ' + name}. {idea}".strip())
    return out
