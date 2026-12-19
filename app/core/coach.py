"""
Тренер: объясняет словами, чем плох ход, чем хорош лучший, и даёт подсказки.

Всё, что он говорит, проверяется по доске: «теряете коня» — только если в линии движка конь и правда
пропадает, «вилка» — только если фигура действительно бьёт две цели. Не уверен — говорит общими словами.
Ходы в тексте стоят в фигурных скобках ({Nf3}) — приложение рисует их фигурками.

Движок для проверки хода игрока один на сервер, по очереди, и сам выключается без дела.
Проверить можно только позиции задач и своих законченных партий: произвольную позицию сюда не послать,
иначе тренер стал бы подсказчиком во время игры.
"""
import asyncio
import time
from collections import OrderedDict, deque
from typing import Dict, List, Optional, Tuple

import chess
import chess.engine

from app.core.anticheat_rules import win_chance

VALUE = {chess.PAWN: 1, chess.KNIGHT: 3, chess.BISHOP: 3, chess.ROOK: 5, chess.QUEEN: 9, chess.KING: 100}
NAME = {chess.PAWN: "пешка", chess.KNIGHT: "конь", chess.BISHOP: "слон", chess.ROOK: "ладья", chess.QUEEN: "ферзь", chess.KING: "король"}
ACC = {chess.PAWN: "пешку", chess.KNIGHT: "коня", chess.BISHOP: "слона", chess.ROOK: "ладью", chess.QUEEN: "ферзя", chess.KING: "короля"}
INS = {chess.PAWN: "пешкой", chess.KNIGHT: "конём", chess.BISHOP: "слоном", chess.ROOK: "ладьёй", chess.QUEEN: "ферзём", chess.KING: "королём"}
SLIDERS = (chess.BISHOP, chess.ROOK, chess.QUEEN)

MOTIFS = {   # название, чему учит, первая подсказка
    "mate1": ("Мат в один ход", "Король зажат. Ищите шах, от которого нет спасения.", "Здесь есть мат в один ход. Проверьте каждый шах."),
    "mate": ("Матовая атака", "Считайте шахи: после каждого у соперника мало ответов.", "Король соперника в опасности. Начните с самого сильного шаха или удара рядом с ним."),
    "fork": ("Вилка", "Одна фигура бьёт сразу две цели. Обе не спасти.", "Ищите вилку: одна фигура нападает сразу на две цели."),
    "discovered": ("Открытый удар", "Фигура уходит и открывает линию для той, что стояла за ней.", "Одна ваша фигура закрывает линию другой. Что будет, если она уйдёт с ударом?"),
    "pin": ("Связка", "Фигура не может уйти: за ней король или ферзь.", "Ищите связку: за одной фигурой соперника стоит другая, важнее."),
    "sacrifice": ("Жертва", "Отдать фигуру, чтобы получить больше.", "Иногда фигуру стоит отдать. Какая жертва даёт больше, чем стоит?"),
    "hanging": ("Незащищённая фигура", "Перед ходом проверяйте, что у соперника висит.", "У соперника есть фигура без защиты."),
    "promotion": ("Превращение", "Пешка на последней горизонтали становится ферзём.", "Посмотрите на свою проходную пешку."),
    "quiet": ("Тихий ход", "Не шах и не взятие, но угрозу не отразить.", "Сильный ход здесь тихий: не шах и не взятие. Какую угрозу нельзя отразить?"),
    "win": ("Выигрыш материала", "Считайте размены до конца: кто берёт последним.", "Посчитайте взятия до конца: где вы заберёте больше?"),
}


# ---------------------------------------------------------------- что происходит на доске

def line_moves(board: chess.Board, ucis: List[str]) -> List[chess.Move]:
    """Линия из записанных ходов: всё, что не подходит к позиции, отбрасываем."""
    b, out = board.copy(stack=False), []
    for u in ucis or []:
        try:
            m = chess.Move.from_uci(u)
        except ValueError:
            break
        if m not in b.legal_moves:
            break
        out.append(m)
        b.push(m)
    return out


def view_line(board: chess.Board, ucis: List[str], limit: int = 6) -> List[dict]:
    b, out = board.copy(stack=False), []
    for m in line_moves(board, ucis)[:limit]:
        row = {"san": b.san(m), "from": chess.square_name(m.from_square), "to": chess.square_name(m.to_square), "side": "w" if b.turn else "b"}
        b.push(m)
        row["fen"] = b.board_fen()
        if b.is_check():
            row["check"] = chess.square_name(b.king(b.turn))
        out.append(row)
    return out


def dests(b: chess.Board) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = {}
    for m in b.legal_moves:
        to = out.setdefault(chess.square_name(m.from_square), [])
        if chess.square_name(m.to_square) not in to:
            to.append(chess.square_name(m.to_square))
    return out


def parse(b: chess.Board, uci: str) -> Optional[chess.Move]:
    try:
        m = chess.Move.from_uci(uci)
        if m not in b.legal_moves and len(uci) == 4:
            m = chess.Move.from_uci(uci + "q")
    except ValueError:
        return None
    return m if m in b.legal_moves else None


def _captured(b: chess.Board, m: chess.Move) -> Optional[int]:
    if b.is_en_passant(m):
        return chess.PAWN
    return b.piece_type_at(m.to_square) if b.is_capture(m) else None


def exchange(board: chess.Board, moves: List[chess.Move], side: bool) -> Tuple[List[int], List[int], int]:
    """Что side теряет и что берёт в линии, и итог в пешках. Последнее взятие не считаем:
    линия могла оборваться посреди размена."""
    b, seq = board.copy(stack=False), []
    for m in moves:
        seq.append((b.turn, _captured(b, m), m.promotion))
        b.push(m)
    while seq and seq[-1][1] and not b.is_checkmate():
        seq.pop()
    lost = [c for who, c, _ in seq if c and who != side]
    won = [c for who, c, _ in seq if c and who == side]
    promo = sum((VALUE[p] - 1) * (1 if who == side else -1) for who, _, p in seq if p)
    return lost, won, sum(VALUE[c] for c in won) - sum(VALUE[c] for c in lost) + promo


def fork_targets(b: chess.Board, sq: int) -> List[int]:
    """Фигура на sq только что пошла (очередь соперника). Какие ценные цели она бьёт?"""
    p = b.piece_at(sq)
    if not p or b.attackers(not p.color, sq) and not b.is_attacked_by(p.color, sq):
        return []          # саму фигуру просто заберут
    out = []
    for t in b.attacks(sq):
        q = b.piece_at(t)
        if not q or q.color == p.color or q.piece_type == chess.PAWN:
            continue
        if q.piece_type == chess.KING or VALUE[q.piece_type] > VALUE[p.piece_type] or not b.is_attacked_by(q.color, t):
            out.append(t)
    return out if len(out) >= 2 else []


def pinned_by(before: chess.Board, after: chess.Board, m: chess.Move) -> Optional[int]:
    """Фигура соперника (не пешка), которую этот ход связал с королём."""
    p = after.piece_at(m.to_square)
    if not p or p.piece_type not in SLIDERS:
        return None
    foe = not p.color
    for sq in after.pieces(chess.KNIGHT, foe) | after.pieces(chess.BISHOP, foe) | after.pieces(chess.ROOK, foe) | after.pieces(chess.QUEEN, foe):
        if after.is_pinned(foe, sq) and m.to_square in after.pin(foe, sq) and not before.is_pinned(foe, sq):
            return sq
    return None


def motif(board: chess.Board, line: List[str], mate: bool = False) -> str:
    """Главная идея сильного хода."""
    moves = line_moves(board, line)
    if not moves:
        return "win"
    m, me = moves[0], board.turn
    after = board.copy(stack=False)
    after.push(m)
    if after.is_checkmate():
        return "mate1"
    end = board.copy(stack=False)
    for x in moves:
        end.push(x)
    if mate or (end.is_checkmate() and end.turn != me):
        return "mate"
    if any(x.promotion for x in moves[0::2]):
        return "promotion"
    if after.is_check() and m.to_square not in after.checkers():
        return "discovered"
    cap = _captured(board, m)
    if fork_targets(after, m.to_square):
        return "fork"
    if pinned_by(board, after, m) is not None and VALUE.get(cap, 0) < 3:      # взять фигуру важнее, чем связать
        return "pin"
    mover = board.piece_type_at(m.from_square)
    takers = [a for a in after.attackers(not me, m.to_square)]
    if takers and mover != chess.PAWN:
        cheap = min(VALUE[after.piece_type_at(a)] for a in takers)
        if (cheap < VALUE[mover] or not after.is_attacked_by(me, m.to_square)) and VALUE[mover] > (VALUE[cap] if cap else 0):
            return "sacrifice"
    if cap and not board.is_attacked_by(not me, m.to_square):
        return "hanging"
    if not cap and not after.is_check():
        return "quiet"
    return "win"


# ---------------------------------------------------------------- слова

def _cell(b: chess.Board, sq: int) -> str:
    return f"{ACC[b.piece_type_at(sq)]} на {chess.square_name(sq)}"


def _loss_words(lost: List[int], won: List[int]) -> str:
    lost, won = sorted(lost, key=VALUE.get, reverse=True), sorted(won, key=VALUE.get, reverse=True)
    for c in list(won):                  # равные размены в объяснение не берём
        if c in lost:
            lost.remove(c)
            won.remove(c)
    if not lost:
        return ""
    if not won:
        if len(lost) == 1:
            return ACC[lost[0]]
        if len(lost) == 2 and lost[0] != lost[1]:
            return f"{ACC[lost[0]]} и {ACC[lost[1]]}"
        return "сразу несколько фигур" if VALUE[lost[0]] > 1 else "несколько пешек"
    if len(lost) == 1 and len(won) == 1:
        return f"{ACC[lost[0]]} за {ACC[won[0]]}"
    return "материал в разменах"


def _moves_word(n: int) -> str:
    return "ход" if n == 1 else "хода" if n < 5 else "ходов"


def _safe(after: chess.Board, sq: int) -> bool:
    """Фигуру, которая только что пришла на sq, не выиграть простым взятием."""
    p = after.piece_at(sq)
    foes = after.attackers(not p.color, sq)
    return not foes or after.is_attacked_by(p.color, sq) and min(VALUE[after.piece_type_at(a)] for a in foes) >= VALUE[p.piece_type]


def _hit(board: chess.Board, after: chess.Board, m: chess.Move) -> Optional[int]:
    """Самая ценная фигура, на которую ход нападает всерьёз."""
    me, piece = board.turn, after.piece_type_at(m.to_square)
    if not _safe(after, m.to_square):
        return None
    ts = [t for t in after.attacks(m.to_square) if (q := after.piece_at(t)) and q.color != me and q.piece_type not in (chess.PAWN, chess.KING)
          and (VALUE[q.piece_type] > VALUE[piece] or not after.is_attacked_by(not me, t))]
    return max(ts, key=lambda x: VALUE[after.piece_type_at(x)]) if ts else None


def stops(board: chess.Board, played: chess.Move, reply: List[str], best: chess.Move) -> str:
    """Ход соперника, который наказал сделанный ход и которому мешает лучший: мат или взятие фигуры."""
    after = board.copy(stack=False)
    after.push(played)
    ms = line_moves(after, reply)
    if not ms:
        return ""
    r, prey = ms[0], _captured(after, ms[0])
    san, was = after.san(r), after.copy(stack=False)
    was.push(r)
    if not was.is_checkmate() and VALUE.get(prey, 0) < 3:
        return ""
    now = board.copy(stack=False)
    now.push(best)
    if r not in now.legal_moves:
        return san
    again = now.copy(stack=False)
    again.push(r)
    if was.is_checkmate():
        return "" if again.is_checkmate() else san
    hunter = VALUE[now.piece_type_at(r.from_square)]
    held = now.is_attacked_by(board.turn, r.to_square) and hunter >= VALUE.get(_captured(now, r), 0)
    return san if held or _captured(now, r) != prey else ""


def why_good(board: chess.Board, line: List[str], mine: bool = True, threat: str = "", only: bool = False) -> str:
    """Чем хорош первый ход линии. threat — ход соперника, которому он мешает (stops);
    only — задача: другие ходы заведомо намного слабее."""
    moves = line_moves(board, line)
    if not moves:
        return ""
    m, me = moves[0], board.turn
    san, after = board.san(m), board.copy(stack=False)
    after.push(m)
    end = board.copy(stack=False)
    for x in moves:
        end.push(x)
    if after.is_checkmate():
        return f"{{{san}}} — мат."
    if end.is_checkmate() and end.turn != me:
        n = (len(moves) + 1) // 2
        return f"{{{san}}} ведёт к мату в {n} {_moves_word(n)}: от угроз королю не уйти."
    lost, won, net = exchange(board, moves, me)
    gain = _loss_words(won, lost) if net >= 1 else ""      # то же самое, глазами соперника
    if gain and any(x.promotion for x in moves[2::2]):
        return f"{{{san}}} ведёт пешку в ферзи, и остановить её {'соперник не успевает' if mine else 'вы не успеваете'}."
    kind = motif(board, line)
    forks = fork_targets(after, m.to_square)
    piece = board.piece_type_at(m.from_square)
    if m.promotion:
        return f"{{{san}}} — пешка становится {INS[m.promotion]}."
    if kind == "fork" and forks:
        a, b = sorted(forks, key=lambda t: -VALUE[after.piece_type_at(t)])[:2]
        return f"{{{san}}} — вилка: {NAME[piece]} бьёт {_cell(after, a)} и {_cell(after, b)}."
    if kind == "discovered":
        return f"{{{san}}} — открытый шах: {NAME[piece]} уходит, а шах даёт фигура за {'ней' if piece in (chess.PAWN, chess.ROOK) else 'ним'}." + (f" Это выигрывает {gain}." if gain else "")
    if kind == "pin":
        sq = pinned_by(board, after, m)
        return f"{{{san}}} связывает {_cell(after, sq)}: за ней стоит король, уйти она не может." if after.piece_type_at(sq) == chess.ROOK \
            else f"{{{san}}} связывает {_cell(after, sq)}: за ним стоит король, уйти он не может."
    cap = _captured(board, m)
    if kind == "hanging":
        return f"{{{san}}} забирает {ACC[cap]} без защиты." if cap else f"{{{san}}} забирает фигуру без защиты."
    if kind == "sacrifice":
        return f"{{{san}}} — жертва." + (f" В ответ вы выигрываете {gain}." if gain and mine else " Взамен атака или материал дороже.")
    if gain:
        if kind == "quiet":
            return f"{{{san}}} — тихий ход с угрозой. Дальше {'вы выигрываете' if mine else 'соперник выигрывает'} {gain}."
        if cap and gain == ACC[cap]:
            return f"{{{san}}} забирает {gain}, и вернуть материал {'соперник не может' if mine else 'вы не сможете'}."
        return f"{{{san}}} выигрывает {gain}."
    if threat:
        t = _hit(board, after, m)
        return f"{{{san}}} отбивает угрозу {{{threat}}}" + (f" и сам нападает на {_cell(after, t)}." if t is not None else ".")
    if board.is_castling(m):
        return f"{{{san}}} прячет короля и вводит ладью в игру."
    hit = [a for a in board.attackers(not me, m.from_square)] if piece != chess.PAWN else []
    if hit and (min(VALUE[board.piece_type_at(a)] for a in hit) < VALUE[piece] or not board.is_attacked_by(me, m.from_square)):
        if not after.is_attacked_by(not me, m.to_square):
            return f"{{{san}}} уводит {ACC[piece]} из-под удара."
    t = _hit(board, after, m)
    if t is not None:
        return f"{{{san}}} нападает на {_cell(after, t)}."
    if only:
        return f"{{{san}}} — единственный ход, который выигрывает. Любой другой отпускает соперника."
    if after.is_check():
        return f"{{{san}}} — шах, и инициатива остаётся у {'вас' if mine else 'соперника'}."
    return f"{{{san}}} держит позицию крепче всего."


def why_bad(board: chess.Board, played: chess.Move, reply: List[str], best: List[str],
            win_before: Optional[float] = None, win_after: Optional[float] = None, mine: bool = True) -> str:
    """Чем плох сделанный ход: что ответит соперник и что упущено."""
    me, after = board.turn, board.copy(stack=False)
    after.push(played)
    moves = line_moves(after, reply)
    you, foe = ("вы", "соперник") if mine else ("соперник", "вы")
    lose, miss = ("теряете", "упустили") if mine else ("теряет", "упустил")
    if after.is_stalemate():
        return "Это пат: ходов нет, партия закончилась вничью."
    best_moves = line_moves(board, best)
    best_end = board.copy(stack=False)
    for x in best_moves:
        best_end.push(x)
    had_mate = best_end.is_checkmate() and best_end.turn != me
    if moves:
        r = moves[0]
        san, end = after.san(r), after.copy(stack=False)
        for x in moves:
            end.push(x)
        if end.is_checkmate() and end.turn == me:
            n = (len(moves) + 1) // 2
            return (f"Теперь {foe} {'ставит' if mine else 'ставите'} мат: {{{san}}}." if n == 1
                    else f"Теперь {foe} {'ставит' if mine else 'ставите'} мат в {n} {_moves_word(n)}, начиная с {{{san}}}.")
        if had_mate:
            n = (len(best_moves) + 1) // 2
            return f"{you.capitalize()} {miss} мат в {n} {_moves_word(n)}."
        # Итог считаем вместе с самим ходом: если он что-то взял, это уже в плюсе
        lost, won, net = exchange(board, [played] + moves, me)
        _, _, best_net = exchange(board, best_moves, me)
        what = _loss_words(lost, won)
        if net <= -1 and any(x.promotion for x in moves[0::2]):
            return f"После {{{san}}} {foe} {'проводит' if mine else 'проводите'} пешку в ферзи."
        if net <= -1 and what:
            b2 = after.copy(stack=False)
            b2.push(r)
            forks = fork_targets(b2, r.to_square)
            if forks and not after.is_capture(r):
                return f"Ответ {{{san}}} — вилка, и {you} {lose} {what}."
            if after.is_capture(r) and _captured(after, r) == max(lost, key=VALUE.get):
                free = not after.is_attacked_by(me, r.to_square) and not what.startswith("материал") and " за " not in what
                return f"После {{{san}}} {you} {lose} {what}" + (": защиты не было." if free else ".")
            return f"После {{{san}}} {you} {lose} {what}."
        if best_net - net >= 2 and (win_after is None or win_after >= 35):
            _, w, _ = exchange(board, best_moves, me)
            return f"{you.capitalize()} {miss} шанс выиграть материал."
    elif had_mate:
        return f"{you.capitalize()} {miss} мат."
    tail = f" Сильный ответ — {{{after.san(moves[0])}}}." if moves else ""
    if win_before is not None and win_after is not None:
        if win_before >= 70 and win_after >= 45:
            return f"Ход отдаёт большую часть перевеса.{tail}"
        if win_after < 30:
            return f"После этого позиция становится тяжёлой.{tail}"
    return f"Ход ослабляет позицию.{tail}"


def hints(board: chess.Board, line: List[str], mate: bool = False, threat: str = "") -> List[dict]:
    """Подсказки от общей к точной: идея → какая фигура → куда."""
    moves = line_moves(board, line)
    if not moves:
        return []
    m = moves[0]
    frm = chess.square_name(m.from_square)
    piece = NAME[board.piece_type_at(m.from_square)]
    goes = "Ходит" if m.promotion is None else "Идёт"
    kind = motif(board, line, mate)
    idea = MOTIFS[kind][2] if kind != "quiet" or not threat else f"Сначала посмотрите, чем грозит соперник: {{{threat}}}. Как это остановить?"
    return [{"text": idea},
            {"text": f"{goes} {piece} с {frm}. Куда?", "squares": [frm]}]


# ---------------------------------------------------------------- проверка хода движком

JUDGE_NODES = 120_000
IDLE_SEC = 60
PER_MINUTE = 20                 # столько проверок в минуту на игрока
_lock: Optional[asyncio.Lock] = None
_engine = None
_transport = None
_last_used = 0.0
_cache: "OrderedDict[str, dict]" = OrderedDict()
_calls: Dict[str, deque] = {}


def allowed(uid: str) -> bool:
    now, q = time.time(), _calls.setdefault(uid, deque())
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= PER_MINUTE:
        return False
    q.append(now)
    if len(_calls) > 5000:
        for k in [k for k, v in _calls.items() if not v or now - v[-1] > 60]:
            del _calls[k]
    return True


async def _close_idle():
    global _engine, _transport
    while True:
        await asyncio.sleep(IDLE_SEC / 2)
        async with _lock:
            if _engine is None:
                return
            if time.time() - _last_used > IDLE_SEC:
                _transport.close()
                _engine = _transport = None
                return


async def judge(board: chess.Board, move: chess.Move, nodes: int = JUDGE_NODES) -> Optional[dict]:
    """Оценка хода: {'cp': глазами сходившего, 'reply': лучшая линия соперника}. None — движок не ответил."""
    global _lock, _engine, _transport, _last_used
    after = board.copy(stack=False)
    after.push(move)
    if after.is_checkmate():
        return {"cp": 10000, "reply": []}
    if after.is_game_over():
        return {"cp": 0, "reply": []}
    key = " ".join(after.fen().split(" ")[:4])
    if key in _cache:
        _cache.move_to_end(key)
        return _cache[key]
    if _lock is None:
        _lock = asyncio.Lock()
    try:
        async with _lock:
            if _engine is None:
                from app.core.config import STOCKFISH_PATH
                _transport, _engine = await asyncio.wait_for(chess.engine.popen_uci(STOCKFISH_PATH), 15)
                await _engine.configure({"Threads": 1, "Hash": 16})
                asyncio.get_running_loop().create_task(_close_idle())
            _last_used = time.time()
            info = await asyncio.wait_for(_engine.analyse(after, chess.engine.Limit(nodes=nodes)), 12)
            _last_used = time.time()
    except Exception as e:
        print(f"[Coach] Движок: {type(e).__name__}: {e}")
        async with _lock:
            if _transport:
                _transport.close()
            _engine = _transport = None
        return None
    out = {"cp": -info["score"].relative.score(mate_score=10000), "reply": [m.uci() for m in info.get("pv", [])[:8]]}
    _cache[key] = out
    if len(_cache) > 2000:
        _cache.popitem(last=False)
    return out


async def wrong_move(board: chess.Board, move: chess.Move, best: List[str], mate: bool = False) -> dict:
    """Разбор неверного хода в задаче: почему не он и чем ответит соперник."""
    j = await judge(board, move)
    after = board.copy(stack=False)
    san = board.san(move)
    after.push(move)
    shown = {"fen": after.board_fen(), "from": chess.square_name(move.from_square), "to": chess.square_name(move.to_square), "san": san}
    if not j:
        return {"text": "Есть ход сильнее.", "played": shown, "reply": []}
    w = win_chance(j["cp"])
    _, _, net = exchange(board, [move] + line_moves(after, j["reply"]), board.turn)
    if w >= 50 and net >= 0 and not after.is_stalemate():        # ход не проигрывает, просто есть гораздо лучше
        text = (f"{{{san}}} не проигрывает, но мата не даёт." if mate else f"{{{san}}} не проигрывает, но здесь можно выиграть гораздо больше.")
    else:
        text = why_bad(board, move, j["reply"], [], None, w)
        if mate and " упустил" in text:
            text = f"{{{san}}} мата не даёт: король соперника спасается."
    return {"text": text, "played": shown, "reply": view_line(after, j["reply"], 1)}
