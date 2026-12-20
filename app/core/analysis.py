from app.core.database import db_release
import asyncio
import io
import chess
import chess.pgn
import chess.engine
from typing import Optional, Dict, Tuple

# ❗️ ИЗМЕНЕНИЕ: Используем db_connect
from app.core.database import db_connect 
from app.core.config import (
    STOCKFISH_PATH, SUSPICION_SCORE_BAN_THRESHOLD, ADMIN_TG_ID,
    TIME_PATTERN_MIN_MOVES, TIME_PATTERN_STABLE_THRESHOLD, 
    TIME_PATTERN_SAME_TIME_PERCENT, BLUR_EXTREME_THRESHOLD,
    BLUR_SUSPICIOUS_THRESHOLD, BLUR_PER_MOVE_HIGH_THRESHOLD,
    MIN_MOVES_FOR_ANALYSIS, MIN_GAMES_FOR_BAN, POSITION_COMPLEXITY_THRESHOLD,
    FAST_MOVE_THRESHOLD_MS, FAST_MOVE_COMPLEX_POSITION,
    HIGH_RATING_THRESHOLD, MEDIUM_RATING_THRESHOLD,
    SUSPICION_SCORE_CPL_LT_10_BASE, SUSPICION_SCORE_CPL_LT_20_BASE,
    SUSPICION_SCORE_CPL_LT_30_BASE, SUSPICION_SCORE_CPL_GT_100,
    HIGH_RATING_CPL_MULTIPLIER, MEDIUM_RATING_CPL_MULTIPLIER, LOW_RATING_CPL_MULTIPLIER,
    FAST_COMPLEX_SUSPICION_HIGH, FAST_COMPLEX_SUSPICION_BASE
)

import os

from app.core.review import cpu_limit, wait_free

# Сколько партий разбирается одновременно: не больше ядер процессора — иначе движки делят одно ядро
# и каждый считает мельче, а оценка ходов «плывёт» от нагрузки.
ANALYSIS_WORKER_COUNT = max(1, int(os.getenv("ANALYSIS_WORKERS", "0")) or min(4, cpu_limit()))
# Глубина разбора — фиксированное число позиций на ход (а не секунды): результат одинаков
# при любой нагрузке на сервер. ~250 тыс. ≈ глубина 16–18, хватает для любительских партий.
ANALYSIS_NODES = int(os.getenv("ANALYSIS_NODES", "250000"))
ONLY_GAP_CP = 150     # лучший ход лучше второго на 1.5 пешки и больше — «единственный ход»
MULTIPV = 3           # смотрим три лучших хода: читер, который маскируется, берёт второй-третий ход движка
_VALUE = {chess.PAWN: 1, chess.KNIGHT: 3, chess.BISHOP: 3, chess.ROOK: 5, chess.QUEEN: 9, chess.KING: 0}


def hard_only_move(board: chess.Board, best: Optional[chess.Move], gap: Optional[int],
                   prev: Optional[chess.Move]) -> bool:
    """Позиция, где спасает только один ход, и найти его непросто. Очевидные «единственные» ходы
    не считаем — их находит любой: уйти от шаха, отыграть фигуру, увести атакованную фигуру,
    забрать незащищённую фигуру."""
    if best is None or gap is None or gap < ONLY_GAP_CP or board.is_check():
        return False
    if prev is not None and board.is_capture(best) and best.to_square == prev.to_square:
        return False                                   # размен: взять в ответ
    piece = board.piece_at(best.from_square)
    if piece and _VALUE[piece.piece_type] >= 3 and board.is_attacked_by(not board.turn, best.from_square):
        return False                                   # увести атакованную фигуру
    if board.is_capture(best):
        victim = board.piece_at(best.to_square)
        if victim is None or not board.is_attacked_by(not board.turn, best.to_square):
            return False                               # забрать то, что висит
    return True


STALE_MIN = 15        # «в работе» дольше — значит сервер перезапускался, берём партию заново
MAX_ATTEMPTS = 3      # столько раз пробуем разобрать партию, потом — «ошибка» (выплата уйдёт на ручную проверку)

async def analyze_game_cpl(pgn_string: str) -> Tuple[Optional[float], Optional[float], Optional[list]]:
    """
    Анализирует PGN через Stockfish.
    """
    transport = None
    try:
        pgn = io.StringIO(pgn_string)
        game = chess.pgn.read_game(pgn)
        if not game:
            print("[Analyzer] Ошибка: Не удалось прочитать PGN.")
            return None, None, None

        mainline_moves = list(game.mainline_moves())
        if not mainline_moves:
            print("[Analyzer] Ошибка: PGN не содержит ходов.")
            return 0.0, 0.0, []

        print(f"[Analyzer] PGN прочитан. Всего {len(mainline_moves)} ходов. Запускаю Stockfish...")
        transport, engine = await chess.engine.popen_uci(STOCKFISH_PATH)
        try:
            await engine.configure({"Threads": 1, "Hash": 32})
        except Exception:
            pass
        analysis_limit = chess.engine.Limit(nodes=ANALYSIS_NODES)
        boards = []
        board = game.board()
        for move in mainline_moves:
            boards.append(board.copy())
            board.push(move)
        boards.append(board.copy())

        print(f"[Analyzer] Собрано {len(boards)} позиций. Начинаю {len(boards)} анализ(а)...")
        scores_pov = []
        legal_counts = []
        best_moves = []
        top3s, gaps = [], []
        lines, alts = [], []          # линия движка и три лучших хода с оценками — для тренера
        for i, b in enumerate(boards):
            complexity = len(list(b.legal_moves))
            legal_counts.append(complexity)
            if b.is_game_over():   # мат или пат на доске: движку нечего считать
                outcome = b.outcome()
                scores_pov.append(-10000 if outcome and outcome.winner is not None else 0)
                best_moves.append(None); top3s.append(set()); gaps.append(None); lines.append([]); alts.append([])
                continue
            await wait_free()      # игрок ждёт разбор на экране — пропускаем его вперёд
            infos = await engine.analyse(b, analysis_limit, multipv=MULTIPV)
            if isinstance(infos, dict):
                infos = [infos]
            info = infos[0]
            score_val = info["score"].relative.score(mate_score=10000)
            top3s.append({ln["pv"][0] for ln in infos if ln.get("pv")})
            if len(infos) >= 2:
                second = infos[1]["score"].relative.score(mate_score=10000)
                gaps.append(max(0, min(2000, int(score_val - second))))
            else:
                gaps.append(2000 if complexity == 1 else None)
            scores_pov.append(score_val)
            pv = info.get("pv") or []
            best_moves.append(pv[0] if pv else None)
            lines.append([m.uci() for m in pv[:8]])
            alts.append([[ln["pv"][0].uci(), int(ln["score"].relative.score(mate_score=10000))] for ln in infos if ln.get("pv")])

        print(f"[Analyzer] Анализ всех позиций завершен. Расчет CPL...")
        white_cpl_total = 0; white_moves = 0
        black_cpl_total = 0; black_moves = 0
        move_cpl_data = [] 
        move_num = 1
        for i in range(len(scores_pov) - 1):
            is_white_move = (i % 2 == 0)
            best_move_score = scores_pov[i]
            opponent_score_after = scores_pov[i+1]
            player_move_score = -opponent_score_after
            cpl = best_move_score - player_move_score
            if cpl < 0: cpl = 0
            move_cpl_data.append({
                "num": move_num,
                "color": 'w' if is_white_move else 'b',
                "cpl": round(cpl),
                # для античита: оценка до хода (со стороны ходящего), число ходов, первая линия движка
                "eval": max(-10000, min(10000, int(best_move_score))),
                "legal": legal_counts[i],
                "best": (best_moves[i] == mainline_moves[i]) if best_moves[i] is not None else None,
                "top3": (mainline_moves[i] in top3s[i]) if top3s[i] else None,
                "gap": gaps[i],
                "best_uci": best_moves[i].uci() if best_moves[i] is not None else None,   # для разбора ошибок игроку
                "line": lines[i], "reply": lines[i + 1], "alts": alts[i],
                "only": hard_only_move(boards[i], best_moves[i], gaps[i], mainline_moves[i - 1] if i else None),
            })
            if is_white_move:
                white_cpl_total += cpl
                white_moves += 1
            else:
                black_cpl_total += cpl
                black_moves += 1
                move_num += 1 

        avg_white_cpl = (white_cpl_total / white_moves) if white_moves > 0 else 0
        avg_black_cpl = (black_cpl_total / black_moves) if black_moves > 0 else 0
        return avg_white_cpl, avg_black_cpl, move_cpl_data
    except Exception as e:
        print(f"[Analyzer] Критическая ошибка анализа: {e}")
        return None, None, None
    finally:
        if transport:
            print("[Analyzer] Закрываю движок Stockfish.")
            transport.close()

async def _update_suspicion_score(match_id: str, bot_instance):
    """
    Античит после анализа партии (правила — app/core/anticheat_rules.py).

    Для каждого игрока: оценка партии → изменение счётчика подозрений (чистая партия его уменьшает)
    → запись в anticheat_events (админ видит причины в досье) → уведомление админа «на проверку»
    или автобан только при устойчивой картине по нескольким партиям.
    """
    import json
    from app.core import anticheat_rules as rules
    conn = None
    try:
        conn = await db_connect()
        game = await conn.fetchrow(
            """SELECT white_tg_id, black_tg_id, total_blur_sec_w, total_blur_sec_b, base_sec,
                      COALESCE(is_bot_game, FALSE) AS bot FROM games WHERE match_id = $1""", match_id)
        if not game or game["bot"] or not (game["white_tg_id"] and game["black_tg_id"]):
            print(f"[AntiCheat] {match_id}: партия с ботом или без двух игроков — пропуск.")
            return

        players = {game["white_tg_id"]: game["total_blur_sec_w"], game["black_tg_id"]: game["total_blur_sec_b"]}
        for tg_id, blur in players.items():
            if ADMIN_TG_ID and str(tg_id) == str(ADMIN_TG_ID):
                continue
            user = await conn.fetchrow(
                "SELECT suspicion_score, is_banned, username, elo FROM users WHERE tg_id = $1", tg_id)
            if not user:
                continue
            moves = await conn.fetch(
                """SELECT move_number, cpl, duration_ms, legal_moves AS legal, eval_before, best_match, top3, gap, only_move,
                          away_ms, back_ms
                   FROM game_moves WHERE match_id = $1 AND tg_id = $2 ORDER BY move_number""", match_id, tg_id)
            mouse = await conn.fetchrow(
                "SELECT * FROM mouse_stats WHERE match_id = $1 AND tg_id = $2 ORDER BY recorded_at DESC LIMIT 1",
                match_id, tg_id)
            total_games = await conn.fetchval(
                """SELECT COUNT(*) FROM games WHERE (white_tg_id = $1 OR black_tg_id = $1)
                   AND result IS NOT NULL AND result <> 'aborted' AND COALESCE(is_bot_game, FALSE) = FALSE""", tg_id) or 0

            res = rules.assess_game([dict(m) for m in moves], rating=int(user["elo"] or 1200),
                                    base_sec=int(game["base_sec"] or 600), blur_sec=float(blur or 0.0),
                                    mouse=dict(mouse) if mouse else None)
            # Серия партий почти без потерь шансов (ловит и тех, у кого позиция быстро стала выигранной)
            prev = []
            for r in await conn.fetch(
                    """SELECT details FROM anticheat_events WHERE tg_id = $1 AND match_id <> $2
                       ORDER BY created_at DESC LIMIT 9""", tg_id, match_id):
                d = r["details"]
                d = json.loads(d) if isinstance(d, str) else (d or {})
                prev.append(d.get("metrics") or {})
            res = rules.apply_series(res, prev)
            old_score = int(user["suspicion_score"] or 0)
            new_score = rules.next_score(old_score, res, new_player=total_games < rules.BAN_MIN_GAMES)

            # ML: обученная модель добавляет очки только к уже подозрительной партии.
            # Очень высокий риск по серии партий — один раз просим админа посмотреть игрока (без очков и без бана).
            ml_prob, ml_notice, strength = None, False, None
            try:
                from app.core.ml_anticheat import detector as ml_detector
                ml_points, ml_prob, strength = await ml_detector.score_bonus(tg_id)
                if ml_prob is not None:
                    res["metrics"]["ml"] = round(ml_prob, 3)
                if ml_points and res["level"] >= 1:
                    new_score += ml_points
                    res["points"] += ml_points
                    res["reasons"].append(f"модель: повышенный риск по серии партий (+{ml_points})")
                if ml_points >= 6 and not any(m.get("ml_notice") for m in prev):
                    ml_notice = res["metrics"]["ml_notice"] = True
            except Exception as e:
                print(f"[ML AntiCheat] Ошибка для {tg_id}: {e}")

            await conn.execute(
                """INSERT INTO anticheat_events (match_id, tg_id, level, points, decay, score_after, details)
                   VALUES ($1, $2, $3, $4, $5, $6, $7) ON CONFLICT (match_id, tg_id) DO UPDATE
                   SET level = EXCLUDED.level, points = EXCLUDED.points, decay = EXCLUDED.decay,
                       score_after = EXCLUDED.score_after, details = EXCLUDED.details, created_at = NOW()""",
                match_id, tg_id, res["level"] if res["assessed"] else None, res["points"], res["decay"], new_score,
                json.dumps({"reasons": res["reasons"], "metrics": res["metrics"]}, ensure_ascii=False))
            levels = [r["level"] for r in await conn.fetch(
                """SELECT level FROM anticheat_events WHERE tg_id = $1 AND level IS NOT NULL
                   ORDER BY created_at DESC LIMIT $2""", tg_id, rules.BAN_WINDOW)]

            ban = int(user["is_banned"] or 0) == 0 and rules.should_autoban(new_score, total_games, levels)
            await conn.execute(
                "UPDATE users SET suspicion_score = $1, is_banned = CASE WHEN $2 THEN 1 ELSE is_banned END, "
                "ml_cheat_probability = COALESCE($3, ml_cheat_probability), style_strength = $5 WHERE tg_id = $4",
                new_score, ban, ml_prob, tg_id, strength)
            print(f"[AntiCheat] {tg_id} в {match_id}: уровень {res['level']}, +{res['points']} −{res['decay']}, "
                  f"счёт {old_score} → {new_score}. {'; '.join(res['reasons'])}")

            note = None
            if ban:
                note = "🚨 <b>Автобан за помощь движка</b>"
            elif old_score < rules.REVIEW_SCORE <= new_score:
                note = "🔎 <b>Игрок на проверку</b>"
            elif ml_notice and int(user["is_banned"] or 0) == 0:
                note = "🧠 <b>Модель просит посмотреть игрока</b>"
                res = {**res, "reasons": ["по последним партиям играет точнее, чем честные люди с таким же ритмом и дебютом",
                                          "это не доказательство: бана нет, решаете вы — откройте досье"]}
            if note and ADMIN_TG_ID and bot_instance:
                await _notify_admin_anticheat(bot_instance, note, tg_id, user["username"], match_id, new_score, total_games, levels, res)

            if total_games % 10 == 0:
                try:
                    profile = await build_player_profile(tg_id)
                    if profile:
                        await save_player_profile(profile)
                except Exception as e:
                    print(f"[Profile] Ошибка обновления профиля {tg_id}: {e}")
    except Exception as e:
        print(f"[AntiCheat] !!! Ошибка в _update_suspicion_score({match_id}): {e}")
    finally:
        if conn:
            await db_release(conn)


async def _notify_admin_anticheat(bot_instance, title, tg_id, name, match_id, score, total_games, levels, res):
    from html import escape
    from aiogram.types import InlineKeyboardMarkup
    from app.core.keyboard_policy import open_button, app_url
    flagged = sum(1 for lv in levels if lv >= 2)
    text = (f"{title}\n\nИгрок: {escape(str(name or tg_id))} (<code>{tg_id}</code>)\nПартия: <code>{escape(match_id)}</code>\n"
            f"Счётчик подозрений: {score} · партий: {total_games} · подозрительных из последних {len(levels)}: {flagged}\n\n"
            + "\n".join("• " + escape(r) for r in res["reasons"]))
    try:
        await bot_instance.send_message(int(ADMIN_TG_ID), text, reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[open_button("👑 Открыть досье", app_url("admin"))]]))
    except Exception as e:
        print(f"[AntiCheat] Не смог уведомить админа: {e}")


async def analyze_job(match_id, pgn_str, bot_instance):
    """
    Основная задача анализа, запускаемая в воркер-пуле.
    """
    conn_status = None
    try:
        conn_status = await db_connect()
        try:
            # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1'
            await conn_status.execute("UPDATE analysis_queue SET status='processing' WHERE match_id=$1", match_id)
        finally:
            await db_release(conn_status)

        white_cpl, black_cpl, move_cpl_data = await analyze_game_cpl(pgn_str) 

        if white_cpl is not None and move_cpl_data is not None:
            print(f"[Analyzer] Анализ {match_id} завершен. CPL(W/B): {white_cpl:.2f} / {black_cpl:.2f}")
            status = 'done'
            conn_cpl = None
            try:
                conn_cpl = await db_connect()
                try:
                    update_data = [
                        (move['cpl'], match_id, move['num'], move['color'], move.get('eval'), move.get('legal'), move.get('best'),
                         move.get('top3'), move.get('gap'), move.get('only'))
                        for move in move_cpl_data
                    ]
                    await conn_cpl.executemany(
                        "UPDATE game_moves SET cpl = $1, eval_before = $5, legal_moves = $6, best_match = $7, "
                        "top3 = $8, gap = $9, only_move = $10 "
                        "WHERE match_id = $2 AND move_number = $3 AND color = $4",
                        update_data
                    )
                    print(f"[Analyzer] Обновлено {len(update_data)} CPL-записей в 'game_moves' для {match_id}.")
                    from app.core import history
                    await history.save(conn_cpl, match_id, move_cpl_data)
                finally:
                    await db_release(conn_cpl)
            except Exception as e:
                print(f"!!! Ошибка обновления CPL в 'game_moves': {e}")

            await _update_suspicion_score(match_id, bot_instance)
        else:
            print(f"[Analyzer] Ошибка анализа матча {match_id}.")
            status = await _failed_status(match_id)

        conn_status = await db_connect()
        try:
            # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1, $2, $3, $4'
            await conn_status.execute(
                "UPDATE analysis_queue SET status=$1, white_cpl=$2, black_cpl=$3 WHERE match_id=$4",
                status, white_cpl, black_cpl, match_id
            )
        finally:
            await db_release(conn_status)

    except Exception as e:
        print(f"[Analyzer] Сбой задачи {match_id}: {e}")
        try:
            conn_err = await db_connect()
            try:
                # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1'
                await conn_err.execute("UPDATE analysis_queue SET status=$2 WHERE match_id=$1", match_id, await _failed_status(match_id))
            finally:
                await db_release(conn_err)
        except: pass

async def build_player_profile(tg_id: str) -> Optional[Dict]:
    """
    ✅ НОВОЕ: Строит "цифровой отпечаток" игрока на основе его истории игр.
    Анализирует последние 50-100 партий для создания профиля.
    """
    conn = await db_connect()
    try:
        # 1. Общая статистика игрока
        total_games = await conn.fetchval(
            "SELECT COUNT(*) FROM games WHERE (white_tg_id=$1 OR black_tg_id=$1) AND result IS NOT NULL AND result <> 'aborted' AND is_bot_game = FALSE",
            tg_id
        )

        if not total_games or total_games < 5:
            print(f"[Profile] {tg_id}: Недостаточно игр ({total_games}) для построения профиля.")
            return None

        # 2. Средний CPL
        avg_cpl = await conn.fetchval(
            """SELECT AVG(cpl) FROM game_moves 
               WHERE tg_id=$1 AND cpl IS NOT NULL AND cpl > 0 AND cpl < 500""",
            tg_id
        ) or 50.0

        # 3. Среднее время на ход (в миллисекундах)
        avg_move_time = await conn.fetchval(
            """SELECT AVG(duration_ms) FROM game_moves 
               WHERE tg_id=$1 AND duration_ms > 100 AND duration_ms < 120000""",
            tg_id
        ) or 3000

        # 4. Средняя длина партии (количество ходов)
        avg_game_length = await conn.fetchval(
            """SELECT AVG(move_count) FROM (
                SELECT match_id, COUNT(*) as move_count 
                FROM game_moves 
                WHERE tg_id=$1 
                GROUP BY match_id
            ) subq""",
            tg_id
        ) or 40

        # 5. Дебютный репертуар (первые 5 ходов)
        opening_moves = await conn.fetch(
            """SELECT move_san, COUNT(*) as frequency 
               FROM game_moves 
               WHERE tg_id=$1 AND move_number <= 5 AND color='w'
               GROUP BY move_san 
               ORDER BY frequency DESC 
               LIMIT 10""",
            tg_id
        )
        opening_repertoire = [{"move": row['move_san'], "freq": row['frequency']} for row in opening_moves]

        # 6. Точность в эндшпиле (CPL в последних 15 ходах партий)
        endgame_cpl = await conn.fetchval(
            """SELECT AVG(cpl) FROM (
                SELECT DISTINCT ON (match_id) cpl 
                FROM game_moves 
                WHERE tg_id=$1 AND cpl IS NOT NULL AND cpl > 0
                ORDER BY match_id, move_number DESC
                LIMIT 100
            ) subq""",
            tg_id
        ) or 60.0
        endgame_accuracy = max(0.0, min(1.0, 1.0 - (endgame_cpl / 100.0)))

        # 7. Тактическая острота (% ходов с низким CPL в сложных позициях)
        tactical_games = await conn.fetchval(
            """SELECT COUNT(*) FROM game_moves 
               WHERE tg_id=$1 AND cpl IS NOT NULL AND cpl < 15""",
            tg_id
        ) or 0
        total_analyzed_moves = await conn.fetchval(
            "SELECT COUNT(*) FROM game_moves WHERE tg_id=$1 AND cpl IS NOT NULL",
            tg_id
        ) or 1
        tactical_sharpness = tactical_games / total_analyzed_moves if total_analyzed_moves > 0 else 0.3

        # 8. Процент грубых ошибок (CPL > 200)
        blunders = await conn.fetchval(
            "SELECT COUNT(*) FROM game_moves WHERE tg_id=$1 AND cpl > 200",
            tg_id
        ) or 0
        blunder_rate = blunders / total_analyzed_moves if total_analyzed_moves > 0 else 0.1

        # 9. Производительность под цейтнотом (CPL в ходах <5 сек)
        fast_moves_cpl = await conn.fetchval(
            """SELECT AVG(cpl) FROM game_moves 
               WHERE tg_id=$1 AND duration_ms < 5000 AND cpl IS NOT NULL AND cpl > 0""",
            tg_id
        ) or avg_cpl * 1.5
        time_pressure_performance = avg_cpl / fast_moves_cpl if fast_moves_cpl > 0 else 1.0

        # 10. Типичный уровень blur (средний процент времени вне вкладки)
        recent_games = await conn.fetch(
            """SELECT match_id, total_blur_sec_w, total_blur_sec_b, base_sec 
               FROM games 
               WHERE (white_tg_id=$1 OR black_tg_id=$1) AND result IS NOT NULL 
               ORDER BY ts_end DESC LIMIT 20""",
            tg_id
        )
        total_blur = 0.0
        total_game_time = 0.0
        for game in recent_games:
            if game['white_tg_id'] == tg_id:
                total_blur += float(game['total_blur_sec_w'] or 0.0)
            else:
                total_blur += float(game['total_blur_sec_b'] or 0.0)
            total_game_time += float(game['base_sec'] or 1800)

        typical_blur_rate = total_blur / total_game_time if total_game_time > 0 else 0.1

        # 11. Паттерн движения мыши
        mouse_stats = await conn.fetch(
            """SELECT linearity_score, micro_jitter_score 
               FROM mouse_stats 
               WHERE tg_id=$1 
               ORDER BY recorded_at DESC LIMIT 10""",
            tg_id
        )
        if mouse_stats and len(mouse_stats) >= 3:
            avg_linearity = sum(float(row['linearity_score'] or 0.5) for row in mouse_stats) / len(mouse_stats)
            avg_jitter = sum(float(row['micro_jitter_score'] or 0.05) for row in mouse_stats) / len(mouse_stats)

            if avg_linearity > 0.85 or avg_jitter < 0.03:
                mouse_pattern = 'suspicious'
            else:
                mouse_pattern = 'human'
        else:
            mouse_pattern = 'unknown'

        profile = {
            'tg_id': tg_id,
            'total_games': int(total_games),
            'avg_cpl': float(avg_cpl),
            'avg_move_time_ms': int(avg_move_time),
            'avg_game_length': int(avg_game_length),
            'opening_repertoire': opening_repertoire,
            'endgame_accuracy': float(endgame_accuracy),
            'tactical_sharpness': float(tactical_sharpness),
            'blunder_rate': float(blunder_rate),
            'time_pressure_performance': float(time_pressure_performance),
            'typical_blur_rate': float(typical_blur_rate),
            'mouse_movement_pattern': mouse_pattern
        }

        print(f"[Profile] {tg_id}: Профиль построен. CPL={avg_cpl:.1f}, Games={total_games}, Pattern={mouse_pattern}")
        return profile

    except Exception as e:
        print(f"[Profile] Ошибка построения профиля для {tg_id}: {e}")
        return None
    finally:
        await db_release(conn)


async def save_player_profile(profile: Dict):
    """Сохраняет профиль игрока в БД."""
    if not profile:
        return

    conn = await db_connect()
    try:
        import json
        await conn.execute("""
            INSERT INTO player_profiles (
                tg_id, total_games, avg_cpl, avg_move_time_ms, avg_game_length,
                opening_repertoire, endgame_accuracy, tactical_sharpness, 
                blunder_rate, time_pressure_performance, typical_blur_rate,
                mouse_movement_pattern, last_updated
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, NOW())
            ON CONFLICT (tg_id) DO UPDATE SET
                total_games = $2,
                avg_cpl = $3,
                avg_move_time_ms = $4,
                avg_game_length = $5,
                opening_repertoire = $6,
                endgame_accuracy = $7,
                tactical_sharpness = $8,
                blunder_rate = $9,
                time_pressure_performance = $10,
                typical_blur_rate = $11,
                mouse_movement_pattern = $12,
                last_updated = NOW()
        """,
            profile['tg_id'], profile['total_games'], profile['avg_cpl'],
            profile['avg_move_time_ms'], profile['avg_game_length'],
            json.dumps(profile['opening_repertoire']), profile['endgame_accuracy'],
            profile['tactical_sharpness'], profile['blunder_rate'],
            profile['time_pressure_performance'], profile['typical_blur_rate'],
            profile['mouse_movement_pattern']
        )
        print(f"[Profile] Профиль {profile['tg_id']} сохранен в БД.")
    except Exception as e:
        print(f"[Profile] Ошибка сохранения профиля: {e}")
    finally:
        await db_release(conn)


async def detect_anomalies(tg_id: str, recent_games_count: int = 5) -> int:
    """
    ✅ НОВОЕ: Детектор аномалий - сравнивает последние игры с историческим профилем.
    Возвращает количество очков подозрительности (0-20).
    """
    conn = await db_connect()
    try:
        # 1. Загружаем профиль игрока
        profile_row = await conn.fetchrow(
            "SELECT * FROM player_profiles WHERE tg_id=$1",
            tg_id
        )

        if not profile_row:
            # Нет профиля - строим его
            profile = await build_player_profile(tg_id)
            if profile:
                await save_player_profile(profile)
                return 0  # Первый раз, аномалий нет
            else:
                return 0  # Недостаточно игр

        historical_avg_cpl = float(profile_row['avg_cpl'])
        historical_avg_time = int(profile_row['avg_move_time_ms'])
        total_games = int(profile_row['total_games'])

        if total_games < 10:
            return 0  # Недостаточно истории для сравнения

        # 2. Анализируем последние N игр
        recent_matches = await conn.fetch(
            """SELECT match_id FROM games 
               WHERE (white_tg_id=$1 OR black_tg_id=$1) AND result IS NOT NULL AND is_bot_game = FALSE
               ORDER BY ts_end DESC LIMIT $2""",
            tg_id, recent_games_count
        )

        if len(recent_matches) < recent_games_count:
            return 0  # Недостаточно недавних игр

        match_ids = [row['match_id'] for row in recent_matches]

        # 3. Средний CPL в последних играх
        recent_cpl = await conn.fetchval(
            """SELECT AVG(cpl) FROM game_moves 
               WHERE tg_id=$1 AND match_id = ANY($2::text[]) AND cpl IS NOT NULL AND cpl > 0""",
            tg_id, match_ids
        ) or historical_avg_cpl

        # 4. Среднее время хода в последних играх
        recent_avg_time = await conn.fetchval(
            """SELECT AVG(duration_ms) FROM game_moves 
               WHERE tg_id=$1 AND match_id = ANY($2::text[]) AND duration_ms > 100""",
            tg_id, match_ids
        ) or historical_avg_time

        suspicion_points = 0

        # 🚨 АНОМАЛИЯ 1: Внезапное улучшение игры (CPL снизился >50%)
        if recent_cpl < historical_avg_cpl * 0.5:
            improvement_factor = historical_avg_cpl / recent_cpl if recent_cpl > 0 else 3.0
            if improvement_factor >= 3.0:
                suspicion_points += 15
                print(f"[Anomaly] {tg_id}: КРИТИЧЕСКАЯ аномалия! CPL улучшился в {improvement_factor:.1f}x ({historical_avg_cpl:.1f} → {recent_cpl:.1f})")
            elif improvement_factor >= 2.0:
                suspicion_points += 8
                print(f"[Anomaly] {tg_id}: Сильное улучшение CPL в {improvement_factor:.1f}x ({historical_avg_cpl:.1f} → {recent_cpl:.1f})")
            else:
                suspicion_points += 3
                print(f"[Anomaly] {tg_id}: Заметное улучшение CPL ({historical_avg_cpl:.1f} → {recent_cpl:.1f})")

        # 🚨 АНОМАЛИЯ 2: Внезапное изменение скорости игры
        time_change_ratio = abs(recent_avg_time - historical_avg_time) / historical_avg_time if historical_avg_time > 0 else 0
        if time_change_ratio > 0.5:  # Изменение >50%
            if recent_avg_time < historical_avg_time:
                # Стал играть быстрее (подозрительно с улучшением CPL)
                if recent_cpl < historical_avg_cpl * 0.7:
                    suspicion_points += 5
                    print(f"[Anomaly] {tg_id}: Играет быстрее ({historical_avg_time}ms → {recent_avg_time}ms) И лучше!")
            else:
                # Стал играть медленнее (может использовать движок)
                if recent_cpl < historical_avg_cpl * 0.6:
                    suspicion_points += 4
                    print(f"[Anomaly] {tg_id}: Играет медленнее ({historical_avg_time}ms → {recent_avg_time}ms) и НАМНОГО лучше")

        # 🚨 АНОМАЛИЯ 3: Резкий рост точности в эндшпиле
        recent_endgame_cpl = await conn.fetchval(
            """SELECT AVG(cpl) FROM (
                SELECT DISTINCT ON (gm.match_id) gm.cpl 
                FROM game_moves gm
                WHERE gm.tg_id=$1 AND gm.match_id = ANY($2::text[]) AND gm.cpl IS NOT NULL
                ORDER BY gm.match_id, gm.move_number DESC
            ) subq""",
            tg_id, match_ids
        ) or recent_cpl

        historical_endgame_accuracy = float(profile_row['endgame_accuracy'])
        recent_endgame_accuracy = max(0.0, min(1.0, 1.0 - (recent_endgame_cpl / 100.0)))

        if recent_endgame_accuracy > historical_endgame_accuracy + 0.3:  # Улучшение >30%
            suspicion_points += 3
            print(f"[Anomaly] {tg_id}: Резкий рост точности в эндшпиле ({historical_endgame_accuracy:.2f} → {recent_endgame_accuracy:.2f})")

        # 🚨 АНОМАЛИЯ 4: Изменение стиля blur
        recent_blur = await conn.fetchval(
            """SELECT AVG(CASE 
                WHEN g.white_tg_id=$1 THEN g.total_blur_sec_w / NULLIF(g.base_sec, 0)
                ELSE g.total_blur_sec_b / NULLIF(g.base_sec, 0)
            END) FROM games g
            WHERE g.match_id = ANY($2::text[])""",
            tg_id, match_ids
        ) or 0.1

        historical_blur = float(profile_row['typical_blur_rate'])

        # Резкое снижение blur + улучшение игры = подозрительно
        if recent_blur < historical_blur * 0.3 and recent_cpl < historical_avg_cpl * 0.7:
            suspicion_points += 4
            print(f"[Anomaly] {tg_id}: Почти нет blur ({recent_blur:.2%}) + отличная игра")

        return min(suspicion_points, 20)  # Максимум 20 очков от аномалий

    except Exception as e:
        print(f"[Anomaly] Ошибка детекции аномалий для {tg_id}: {e}")
        return 0
    finally:
        await db_release(conn)


async def _failed_status(match_id: str) -> str:
    """Разбор не удался: ещё одна попытка позже ('pending') или окончательно 'error'."""
    conn = await db_connect()
    try:
        n = await conn.fetchval("SELECT attempts FROM analysis_queue WHERE match_id = $1", match_id)
    finally:
        await db_release(conn)
    return "pending" if int(n or 0) < MAX_ATTEMPTS else "error"


# Очередь: сначала партии на деньги и турнирные (от них зависят выплаты), потом обычные с людьми,
# в последнюю очередь — партии с ботом. Внутри — по времени. Забираем атомарно (SKIP LOCKED),
# чтобы одну партию не разбирали дважды; «зависшие» после перезапуска берутся заново.
CLAIM_SQL = """
    UPDATE analysis_queue q SET status = 'processing', started_at = NOW(), attempts = q.attempts + 1
    WHERE q.match_id IN (
        SELECT q2.match_id FROM analysis_queue q2 LEFT JOIN games g ON g.match_id = q2.match_id
        WHERE q2.status = 'pending'
           OR (q2.status = 'processing' AND q2.started_at < NOW() - make_interval(mins => $2))
        ORDER BY (COALESCE(g.stake_cents, 0) > 0 OR g.tournament_id IS NOT NULL) DESC,
                 COALESCE(g.is_bot_game, FALSE) ASC,
                 q2.added_at
        LIMIT $1 FOR UPDATE OF q2 SKIP LOCKED)
    RETURNING q.match_id, q.pgn"""


async def queue_stats(conn) -> dict:
    """Для админки: сколько ждёт разбора, из них на деньги, и сколько ждёт самая старая партия на деньги."""
    r = await conn.fetchrow(
        """SELECT COUNT(*) AS total,
                  COUNT(*) FILTER (WHERE COALESCE(g.stake_cents, 0) > 0 OR g.tournament_id IS NOT NULL) AS money,
                  COALESCE(EXTRACT(EPOCH FROM NOW() - MIN(q.added_at) FILTER (
                      WHERE COALESCE(g.stake_cents, 0) > 0 OR g.tournament_id IS NOT NULL)) / 60, 0) AS oldest_min
           FROM analysis_queue q LEFT JOIN games g ON g.match_id = q.match_id
           WHERE q.status IN ('pending', 'processing')""")
    return {"total": int(r["total"]), "money": int(r["money"]), "oldest_money_min": int(r["oldest_min"]),
            "workers": ANALYSIS_WORKER_COUNT}


async def analysis_worker_pool(bot_instance):
    """Асинхронный воркер."""
    from app.core import history, puzzle_factory, review
    asyncio.create_task(history.review_worker())      # разборы по просьбе игроков идут отдельно и сразу
    asyncio.create_task(review.measure())
    print(f"[Analyzer] Пул воркеров ({ANALYSIS_WORKER_COUNT}) запущен, глубина {ANALYSIS_NODES} позиций на ход.")
    try:   # сервер только что запустился — всё «в работе» осталось от прошлого запуска
        conn = await db_connect()
        try:
            n = await conn.execute("UPDATE analysis_queue SET status = 'pending' WHERE status = 'processing'")
            if n and n != "UPDATE 0":
                print(f"[Analyzer] Возвращено в очередь после перезапуска: {n}")
        finally:
            await db_release(conn)
        await history.reset_stuck()
    except Exception as e:
        print(f"[Analyzer] Сброс очереди: {e}")
    while True:
        try:
            conn = await db_connect()
            jobs = []
            try:
                jobs = await conn.fetch(CLAIM_SQL, ANALYSIS_WORKER_COUNT, STALE_MIN)
            finally:
                await db_release(conn)

            if jobs:
                print(f"[Analyzer] Найдено {len(jobs)} игр для анализа. Запускаю...")
                tasks = []
                for job in jobs:
                    # ❗️ ИЗМЕНЕНИЕ: asyncpg.Record похож на dict
                    match_id, pgn_str = job['match_id'], job['pgn'] 
                    tasks.append(analyze_job(match_id, pgn_str, bot_instance))
                await asyncio.gather(*tasks)
                print(f"[Analyzer] Пачка из {len(jobs)} игр обработана.")
                await asyncio.sleep(1) 
            else:
                # основная очередь пуста — составляем новые задачи дня, по одной партии за раз
                await asyncio.sleep(puzzle_factory.PAUSE if await puzzle_factory.step() else 5)
        except Exception as e:
            print(f"[Analyzer] Ошибка в цикле пула воркеров: {e}")
            await asyncio.sleep(20)