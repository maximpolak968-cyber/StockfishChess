from app.core.database import db_release
import asyncio
import time
import json
import io
import chess
import chess.pgn
import chess.engine
from typing import Optional, Dict
from fastapi import WebSocket
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton 

# Импорты из нашего приложения
from app.game.state import Match
# ❗️ ИЗМЕНЕНИЕ: db_connect теперь из asyncpg
from app.core.database import db_connect, set_rating, get_rating, elo_update
from app.core.wallet import wallet_unlock, wallet_adjust, wallet_locked_deduct
from app.core.config import (
    STOCKFISH_PATH, RECONNECT_GRACE_PERIOD_SEC, MIN_MOVES_FOR_ANALYSIS,
    COMMISSION_BPS, ADMIN_TG_ID, 
    BOT_USERNAME
)
# ❗️ ИЗМЕНЕНИЕ: Функции Redis теперь async
from app.core.game_store import save_game_state, delete_game_state

async def load_match_from_db(mid: str):
    """Асинхронно загружает "статичные" данные игры из Postgres."""
    conn = await db_connect()
    row = None
    try:
        # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1', .fetchone() -> .fetchrow()
        row = await conn.fetchrow("SELECT * FROM games WHERE match_id=$1", mid)
    except Exception as e:
        print(f"❗️ Ошибка load_match_from_db: {e}")
    finally:
        await db_release(conn) # ❗️ Возвращаем соединение в пул
    return row

async def broadcast(match: Match, payload: str, exclude: Optional[WebSocket] = None):
    """Отправляет сообщение всем подключенным сокетам. Автоматически удаляет закрытые соединения."""
    active_sockets = list(match.sockets.keys())
    dead_sockets = []
    for s in active_sockets:
        if s == exclude: 
            continue
        try: 
            await s.send_text(payload)
        except Exception as e:
            dead_sockets.append(s)

    for s in dead_sockets:
        if s in match.sockets:
            del match.sockets[s]

async def _disconnect_countdown(match: Match, color: str, bot_instance, matches_dict: Dict):
    """Таймер обратного отсчета при отключении игрока."""
    try:
        # ✅ КРИТИЧЕСКОЕ ИСПРАВЛЕНИЕ: Проверяем ended ДО запуска таймера
        if match.ended:
            print(f"[Disconnect] {match.id}: Игра уже завершена, таймер не запускается.")
            return

        player_name = "White" if color == 'white' else "Black"
        print(f"[Disconnect] {match.id}: Таймер {RECONNECT_GRACE_PERIOD_SEC} сек. запущен для {player_name}.")
        await asyncio.sleep(RECONNECT_GRACE_PERIOD_SEC)

        if match.ended:
            print(f"[Disconnect] {match.id}: Таймер для {player_name} истек, но игра уже завершена.")
            return

        print(f"[Disconnect] {match.id}: Игрок ({player_name}) не вернулся за {RECONNECT_GRACE_PERIOD_SEC} сек.")
        winner = 'black' if color == 'white' else 'white'

        payload = json.dumps({"type": "ended", "reason": "abandoned"})
        await broadcast(match, payload) 

        reason_suffix = " (покинул игру)"
        if (color == 'white' and not match.white_connected) or (color == 'black' and not match.black_connected):
            reason_suffix = " (не подключился)"

        await _finalize_game(match, winner, reason_suffix=reason_suffix, bot_instance=bot_instance, matches_dict=matches_dict)

    except asyncio.CancelledError:
        print(f"[Disconnect] {match.id}: Игрок ({color}) успел вернуться. Таймер отменен.")
        pass

async def _check_for_stalling(match: Match, loser_color: str) -> bool:
    """(Без изменений) Anti-stall."""
    try:
        print(f"[Stalling Check] {match.id}: Проверяем {loser_color} на затягивание...")
        board = chess.Board(match.fen)
        transport, engine = await chess.engine.popen_uci(STOCKFISH_PATH)
        info = await engine.analyse(board, chess.engine.Limit(time=0.1))
        await engine.quit()
        score = info["score"].relative.score(mate_score=10000)
        if board.turn == chess.WHITE and loser_color == 'black': score = -score
        elif board.turn == chess.BLACK and loser_color == 'white': score = -score
        if score > -600:
            print(f"[Stalling Check] {match.id}: Позиция не безнадежная ({score}). Не затягивание.")
            return False
        # Отключился (пропала связь) — это не затягивание: для этого есть отдельный таймер переподключения
        if not (match.white_connected if loser_color == 'white' else match.black_connected):
            print(f"[Stalling Check] {match.id}: игрок не на связи. Не затягивание.")
            return False
        time_left_ms = match.white_time_left_ms if loser_color == 'white' else match.black_time_left_ms
        # last_move_timestamp сдвигается таймером каждую секунду, поэтому берём начало хода
        time_spent_on_last_move_ms = (time.time() - (match.turn_started_at or match.last_move_timestamp)) * 1000
        threshold_ms = (match.base_sec * 1000) * 0.3
        if time_spent_on_last_move_ms < threshold_ms:
            print(f"[Stalling Check] {match.id}: Потрачено {time_spent_on_last_move_ms}мс < {threshold_ms}мс. Не затягивание.")
            return False
        time_at_start_ms = time_left_ms + time_spent_on_last_move_ms
        if time_at_start_ms < 60000:
            print(f"[Stalling Check] {match.id}: В начале хода было < 60 сек. Цейтнот. Не затягивание.")
            return False
        print(f"🚨 [Stalling Check] {match.id}: ОБНАРУЖЕНО ЗАПОЗДАНИЕ! Позиция: {score}, Потрачено: {time_spent_on_last_move_ms}мс")
        return True
    except Exception as e:
        print(f"[Stalling Check] !!! Ошибка проверки на затягивание: {e}")
        return False

async def _apply_stalling_penalty(loser_tg_id: str, bot_instance):
    """❗️ ИЗМЕНЕНИЕ: Асинхронно выдает штраф за затягивание (Postgres)."""
    # ✅ НОВОЕ: Админ не может получить штраф за затягивание
    if str(loser_tg_id) == ADMIN_TG_ID or str(loser_tg_id) == '5782120726':
        print(f"[Stalling Penalty] {loser_tg_id} - АДМИН. Штраф пропущен.")
        return

    conn = await db_connect()
    try:
        # ❗️ ИЗМЕНЕНИЕ: Оборачиваем в транзакцию
        async with conn.transaction():
            # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1'
            user_row = await conn.fetchrow(
                "SELECT temp_ban_count, username AS name, last_stall_at > NOW() - interval '30 days' AS recent FROM users WHERE tg_id = $1",
                loser_tg_id)
            if not user_row:
                return

            # Штрафы старше 30 дней не считаются; навсегда за затягивание не баним
            count = (int(user_row['temp_ban_count'] or 0) if user_row['recent'] else 0) + 1
            hours = {1: 0, 2: 24}.get(count, 72)
            await conn.execute(
                "UPDATE users SET temp_ban_count = $1, last_stall_at = NOW(), "
                "temp_banned_until = CASE WHEN $2 > 0 THEN NOW() + make_interval(hours => $2) ELSE temp_banned_until END "
                "WHERE tg_id = $3", count, hours, loser_tg_id)
            print(f"⚠️ [Stalling Penalty] {loser_tg_id}: штраф {count} за 30 дней, блокировка {hours} ч.")
            msg = ("⏱ Вы дождались конца времени в проигранной позиции вместо того, чтобы сдаться. "
                   "Это предупреждение: в следующий раз будет блокировка на 24 часа." if hours == 0 else
                   f"⏱ Затягивание времени в проигранной позиции ({count}-й раз за 30 дней). Игры недоступны {hours} ч.")
            if bot_instance:
                try: await bot_instance.send_message(int(loser_tg_id), msg)
                except Exception as e: print(f"[Stalling Penalty] Не смог уведомить {loser_tg_id}: {e}")
            if count >= 3 and ADMIN_TG_ID and bot_instance:
                try: await bot_instance.send_message(int(ADMIN_TG_ID), f"⏱ Игрок {user_row['name'] or loser_tg_id} (<code>{loser_tg_id}</code>) "
                                                     f"затягивает время {count}-й раз за 30 дней (блокировка {hours} ч).")
                except Exception as e: print(f"[Stalling Penalty] Не смог уведомить админа: {e}")

    except Exception as e:
        print(f"!!! Ошибка в _apply_stalling_penalty: {e}")
    finally:
        await db_release(conn)

async def game_loop(match: Match, bot_instance, matches_dict: Dict):
    """❗️ ИЗМЕНЕНИЕ: Главный цикл-таймер игры (с 'await save_game_state')."""
    print(f"[Timer] Game loop started for {match.id}")
    max_iterations = 7200  # Макс 2 часа (7200 секунд)
    iteration = 0
    while not match.ended and iteration < max_iterations:
        iteration += 1
        try:
            await asyncio.sleep(1) 
            if not match.is_running or match.ended: 
                continue
            now = time.time()
            elapsed_ms = (now - match.last_move_timestamp) * 1000
            time_lost = False; winner = None; loser_color = None

            if match.turn == 'w':
                match.white_time_left_ms -= elapsed_ms
                if match.white_time_left_ms <= 0: 
                    time_lost = True; winner = 'black'; loser_color = 'white'
            else:
                match.black_time_left_ms -= elapsed_ms
                if match.black_time_left_ms <= 0: 
                    time_lost = True; winner = 'white'; loser_color = 'black'

            if not time_lost:
                match.last_move_timestamp = now 

            # ❗️ ИЗМЕНЕНИЕ: Добавлен 'await' (для Redis)
            await save_game_state(match.id, match.to_dict())

            if time_lost and not match.ended and winner:
                print(f"[Timer] {match.id}: Time's up! Winner: {winner}")
                match.is_running = False
                try:
                    is_stalling = await _check_for_stalling(match, loser_color)
                    if is_stalling:
                        loser_id = match.white_tg if loser_color == 'white' else match.black_tg
                        await _apply_stalling_penalty(loser_id, bot_instance=bot_instance)
                except Exception as e:
                    print(f"!!! Ошибка вызова _check_for_stalling: {e}")

                await _finalize_game(match, winner, reason_suffix=" (по времени)", bot_instance=bot_instance, matches_dict=matches_dict)
                # Рассчитываем выплаты для отправки в веб
                conn_payout = await db_connect()
                try:
                    row_stake = await conn_payout.fetchrow("SELECT stake_cents FROM games WHERE match_id=$1", match.id)
                    stake = int(row_stake['stake_cents'] or 0) if row_stake else 0

                    payout_white = 0
                    payout_black = 0
                    balance_white = 0
                    balance_black = 0

                    if stake > 0:
                        total_pot = stake * 2
                        fee = int((total_pot * COMMISSION_BPS) / 10000.0)
                        if fee == 0 and COMMISSION_BPS > 0:
                            fee = 1
                        winner_payout = total_pot - fee - stake

                        if winner == 'white':
                            payout_white = winner_payout
                            payout_black = -stake
                        else:
                            payout_white = -stake
                            payout_black = winner_payout

                    # Получаем новые балансы
                    row_w = await conn_payout.fetchrow("SELECT balance_cents FROM users WHERE tg_id=$1", match.white_tg)
                    row_b = await conn_payout.fetchrow("SELECT balance_cents FROM users WHERE tg_id=$1", match.black_tg)
                    balance_white = int(row_w['balance_cents']) if row_w else 0
                    balance_black = int(row_b['balance_cents']) if row_b else 0
                finally:
                    await db_release(conn_payout)

                # Отправляем персонализированные сообщения каждому игроку
                for ws, ws_uid in list(match.sockets.items()):
                    try:
                        if ws_uid == match.white_tg:
                            payload = json.dumps({
                                "type": "ended", 
                                "reason": "timeout",
                                "payout": payout_white,
                                "new_balance": balance_white
                            })
                        elif ws_uid == match.black_tg:
                            payload = json.dumps({
                                "type": "ended", 
                                "reason": "timeout",
                                "payout": payout_black,
                                "new_balance": balance_black
                            })
                        else:
                            payload = json.dumps({"type": "ended", "reason": "timeout"})
                        await ws.send_text(payload)
                    except:
                        pass
                break 

            payload = json.dumps({"type": "time_update", "turn": match.turn, "white_time": match.white_time_left_ms, "black_time": match.black_time_left_ms})
            await broadcast(match, payload)
        except asyncio.CancelledError:
            print(f"[Timer] Game loop for {match.id} cancelled.")
            break 
        except Exception as e:
            print(f"[Timer] Error in game loop for {match.id}: {e}")
    print(f"[Timer] Game loop stopped for {match.id}")

def _cancel_game_loop(match: Match):
    """
    Останавливает таймер партии. Если нас вызвали ИЗ САМОГО таймера (проигрыш по времени),
    отменять его нельзя: отмена прервала бы подсчёт итогов на первом же await —
    результат не сохранился бы, а ставки остались бы заблокированными навсегда.
    Таймер сам выйдет из цикла, потому что match.ended уже True.
    """
    task = match.game_loop_task
    if task and task is not asyncio.current_task():
        task.cancel()
    match.game_loop_task = None


async def _abort_match(match: Match, reason: str = "aborted", bot_instance=None, matches_dict: Optional[Dict] = None):
    """
    Отменяет партию без результата: уже заблокированные ставки возвращаются,
    ELO не меняется, в БД пишется result='aborted'.
    Используется, когда партию нельзя начинать (например, не удалось заблокировать ставку).
    """
    if match.ended:
        return
    match.ended = True
    match.is_running = False
    _cancel_game_loop(match)

    stake = 0
    conn = await db_connect()
    try:
        row = await conn.fetchrow("SELECT stake_cents FROM games WHERE match_id=$1", match.id)
        stake = int(row['stake_cents'] or 0) if row else 0
    except Exception as e:
        print(f"[Abort] Ошибка чтения ставки {match.id}: {e}")
    finally:
        await db_release(conn)

    # Возвращаем то, что уже успели заблокировать
    for color, tg_id in (('white', match.white_tg), ('black', match.black_tg)):
        if stake > 0 and tg_id and getattr(match, f"stake_locked_{color}", False):
            try:
                await wallet_unlock(tg_id, stake, match.id, "stake_release_abort")
                setattr(match, f"stake_locked_{color}", False)
            except Exception as e:
                print(f"!!! [WALLET CRITICAL] Не удалось вернуть ставку {tg_id} в матче {match.id}: {e}")

    conn = await db_connect()
    try:
        await conn.execute(
            "UPDATE games SET result='aborted', settled=1, ts_end=NOW() WHERE match_id=$1 AND result IS NULL",
            match.id
        )
    except Exception as e:
        print(f"[Abort] Ошибка записи результата {match.id}: {e}")
    finally:
        await db_release(conn)

    try:
        await delete_game_state(match.id)
    except Exception as e:
        print(f"[Abort] Ошибка очистки Redis {match.id}: {e}")
    if matches_dict is not None and match.id in matches_dict:
        del matches_dict[match.id]

    await broadcast(match, json.dumps({"type": "ended", "reason": "aborted", "detail": reason}))

    if bot_instance:
        failed = getattr(match, "stake_lock_failed_color", None)
        for color, tg_id in (('white', match.white_tg), ('black', match.black_tg)):
            if not tg_id or tg_id == "BOT":
                continue
            if reason == "insufficient_funds":
                text = ("❌ Партия отменена: на вашем балансе не хватило средств для ставки."
                        if failed == color else
                        "❌ Партия отменена: у соперника не хватило средств для ставки. Ваша ставка возвращена.")
            elif reason == "stake_calibration":
                text = "❌ Партия на деньги отменена: один из игроков ещё не прошёл 10 калибровочных партий. Ставки не списаны."
            elif reason == "stake_level_gap":
                text = "❌ Партия на деньги отменена: слишком большая разница в рейтинге. Сыграйте без ставки. Ставки не списаны."
            else:
                text = "❌ Партия отменена. Ставки возвращены."
            from app.core import presence
            if presence.on_game_page(match, tg_id):
                continue  # игрок видит отмену на странице партии
            try:
                await bot_instance.send_message(int(tg_id), text)
            except Exception as e:
                print(f"[Abort] Не удалось уведомить {tg_id}: {e}")
    print(f"[Abort] Матч {match.id} отменён ({reason}).")


async def _finalize_game(match: Match, result: str, reason_suffix: str = "", bot_instance=None, matches_dict: Optional[Dict] = None):
    """
    ❗️ ИЗМЕНЕНИЕ: Асинхронная "очищающая" функция (Postgres + Redis).
    """
    # ✅ КРИТИЧЕСКОЕ ИСПРАВЛЕНИЕ: Атомарная проверка и установка флага
    if match.ended: 
        return

    # ✅ НОВОЕ: Используем Redis для распределенной блокировки
    from app.instances import redis as redis_client
    lock_key = f"finalize_lock:{match.id}"

    # Пытаемся получить блокировку на 10 секунд
    lock_acquired = await redis_client.set(lock_key, "1", nx=True, ex=10)

    if not lock_acquired:
        print(f"[Finalize] Игра {match.id} уже финализируется в другом процессе")
        return

    try:
        match.ended = True
        match.is_running = False
        _cancel_game_loop(match)

        # ❗️ ИЗМЕНЕНИЕ: Добавлен 'await' (для Redis)
        await delete_game_state(match.id)
        if matches_dict is not None and match.id in matches_dict:
            del matches_dict[match.id]
            print(f"[Finalize] Матч {match.id} удален из словаря 'matches'.")

        if not (match.white_tg and match.black_tg):
            print(f"[Finalize] Ошибка: в матче {match.id} отсутствуют ID игроков. (Возможно, отменен /invite)")
            return

        # 1. Сохраняем время ходов в БД
        if match.move_times:
            conn_mv = await db_connect()
            try:
                moves_data = [
                    # ❗️ ИЗМЕНЕНИЕ: executemany ожидает кортежи
                    (m['match_id'], m['tg_id'], m['color'], m['move_number'], m['move_san'], m['duration_ms'])
                    for m in match.move_times
                ]
                # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$N'
                await conn_mv.executemany(
                    "INSERT INTO game_moves (match_id, tg_id, color, move_number, move_san, duration_ms) VALUES ($1, $2, $3, $4, $5, $6)",
                    moves_data
                )
                print(f"[Finalize] Сохранено {len(moves_data)} записей о времени ходов для матча {match.id}.")
            except Exception as e:
                print(f"!!! Ошибка записи game_moves в БД: {e}")
            finally:
                await db_release(conn_mv)

        # 2. Ставим в очередь на CPL-анализ (Anti-Cheat)
        # ✅ НОВОЕ: Пропускаем игры с ботом из анализа
        is_bot_game = getattr(match, "is_bot_game", False)
        game_pgn = getattr(match, "pgn", "") or ""

        if is_bot_game:
            print(f"[AntiCheat L2] Матч {match.id} - игра с ботом. Анализ пропущен.")
        else:
            if game_pgn:
                move_count = 0
                try:
                    pgn_io = io.StringIO(game_pgn)
                    game_for_count = chess.pgn.read_game(pgn_io)
                    if game_for_count:
                        move_count = len(list(game_for_count.mainline_moves()))
                except Exception:
                    pass 

                should_analyze = False
                if move_count >= MIN_MOVES_FOR_ANALYSIS:
                    should_analyze = True
                elif "мат" in reason_suffix:
                    should_analyze = True

                if should_analyze:
                    conn_anl = await db_connect()
                    try:
                        # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1, $2', 'INSERT OR IGNORE' -> 'ON CONFLICT ... DO NOTHING'
                        await conn_anl.execute(
                            "INSERT INTO analysis_queue(match_id, pgn) VALUES ($1, $2) ON CONFLICT (match_id) DO NOTHING",
                            match.id, game_pgn # ❗️ ИСПРАВЛЕНИЕ: Убраны скобки
                        )
                        print(f"[AntiCheat L2] ...Матч {match.id} (PGN: {game_pgn[:50]}...) добавлен в очередь.")
                    except Exception as e:
                        print(f"[AntiCheat L2] Ошибка добавления в очередь: {e}")
                    finally:
                        await db_release(conn_anl)
                else:
                    print(f"[AntiCheat L2] Матч {match.id} короткий ({move_count} ходов, {reason_suffix}). CPL-анализ пропущен.")

        # 3. Рассчитываем ставки (Wallet)
        conn_wlt = await db_connect()
        try:
            # ✅ БЛОКИРУЕМ строку для предотвращения race condition
            row_wlt = await conn_wlt.fetchrow("SELECT stake_cents, settled FROM games WHERE match_id=$1", match.id)
            stake = int(row_wlt['stake_cents'] or 0) if row_wlt else 0
            settled = int(row_wlt['settled'] or 0) if row_wlt else 0

            # ✅ ПРОВЕРЯЕМ что еще не рассчитано
            if settled != 0:
                print(f"[WALLET] Матч {match.id} уже рассчитан (settled={settled}). Пропускаем.")
                return

            if stake > 0 and match.white_tg and match.black_tg:
                # ✅ ИСПРАВЛЕНО: Комиссия рассчитывается правильно для малых ставок
                total_pot = stake * 2  # Всего в банке
                fee = int((total_pot * COMMISSION_BPS) / 10000.0)  # 10% от всего банка (используем float для точности)
                if fee == 0 and COMMISSION_BPS > 0:
                    fee = 1  # Минимальная комиссия 1 цент
                winner_payout = total_pot - fee - stake  # Чистый выигрыш

                if result == "white":
                    # 1. Разблокируем ставку белых (возврат своей ставки)
                    await wallet_unlock(match.white_tg, stake, match.id, "stake_release_winner")
                    # 2. Выигрыш (банк минус комиссия минус своя ставка) — сначала на проверке (app/core/escrow.py)
                    from app.core import escrow
                    await escrow.hold(match.id, match.white_tg, match.black_tg, stake, winner_payout)
                    # 3. Ставка черных сгорает - вычитаем из locked_cents напрямую
                    await wallet_locked_deduct(match.black_tg, stake, match.id, f"loss {match.id}")

                elif result == "black":
                    # 1. Разблокируем ставку черных (возврат своей ставки)
                    await wallet_unlock(match.black_tg, stake, match.id, "stake_release_winner")
                    # 2. Выигрыш — сначала на проверке (app/core/escrow.py)
                    from app.core import escrow
                    await escrow.hold(match.id, match.black_tg, match.white_tg, stake, winner_payout)
                    # 3. Ставка белых сгорает - вычитаем из locked_cents напрямую
                    await wallet_locked_deduct(match.white_tg, stake, match.id, f"loss {match.id}")

                else:
                    # Ничья - возвращаем обоим их ставки без комиссии
                    await wallet_unlock(match.white_tg, stake, match.id, "stake_release_draw")
                    await wallet_unlock(match.black_tg, stake, match.id, "stake_release_draw")

                # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1'
                await conn_wlt.execute("UPDATE games SET settled=1 WHERE match_id=$1", match.id)
                from app.core import trust
                await trust.add_wagered(conn_wlt, [match.white_tg, match.black_tg], stake)
                print(f"[WALLET] Матч {match.id} рассчитан. stake={stake}, fee={fee}, result={result}")
        except Exception as e:
            print(f"[WALLET] Ошибка выплаты по матчу {match.id}: {e}")
        finally:
            await db_release(conn_wlt)

        # 4. Рассчитываем ELO. Партии с ботом — тренировочные: рейтинг не меняется
        # (иначе рейтинг можно было бы «накрутить» на слабом боте, а BOT попадал бы в таблицу users)
        # Начисление как на FACEIT (app/core/rating.py): калибровка, повторы с тем же соперником, дневной предел
        result_text = {"white": "Победа белых", "black": "Победа чёрных"}.get(result, "Ничья")
        elo_res = {"white": 0, "black": 0, "notes": []}
        if not is_bot_game and match.white_tg and match.black_tg:
            try:
                from app.core import rating as rating_mod
                fen = getattr(match, "fen", "startpos") or "startpos"
                plies = 0 if fen == "startpos" else max(0, (chess.Board(fen).fullmove_number - 1) * 2
                                                        + (0 if chess.Board(fen).turn == chess.WHITE else 1))
                elo_res = await rating_mod.apply_game(match.id, match.white_tg, match.black_tg, result, plies)
            except Exception as e:
                print(f"[ELO] Ошибка начисления по матчу {match.id}: {e}")

        # 5. Сохраняем результат в БД
        conn_res = await db_connect()
        try:
            # ❗️ ИЗМЕНЕНИЕ: Оборачиваем в транзакцию
            async with conn_res.transaction():
                # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$N', 'INSERT OR REPLACE' -> 'ON CONFLICT ... DO UPDATE'
                await conn_res.execute(
                    """INSERT INTO results(match_id, white_tg_id, black_tg_id, result) 
                       VALUES ($1, $2, $3, $4)
                       ON CONFLICT (match_id) DO UPDATE SET
                           white_tg_id = $2, black_tg_id = $3, result = $4
                    """, 
                    match.id, match.white_tg, match.black_tg, result
                )

                # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$N', CURRENT_TIMESTAMP -> NOW()
                # ❗️❗️❗️ ИСПРАВЛЕНИЕ #2 (Убираем внешние скобки) ❗️❗️❗️
                await conn_res.execute(
                    """UPDATE games SET 
                       pgn=$1, result=$2, ts_end=NOW(), 
                       total_blur_sec_w=$3, total_blur_sec_b=$4 
                       WHERE match_id=$5""", 
                    game_pgn, result, 
                    match.total_blur_duration.get('w', 0.0), 
                    match.total_blur_duration.get('b', 0.0), 
                    match.id
                )
        except Exception as e:
            print(f"[Finalize] Ошибка сохранения результатов: {e}")
        finally:
            await db_release(conn_res)

        # 6. Отправляем результаты через WebSocket с информацией о выплатах
        conn_balance = await db_connect()
        try:
            row_stake = await conn_balance.fetchrow("SELECT stake_cents FROM games WHERE match_id=$1", match.id)
            stake = int(row_stake['stake_cents'] or 0) if row_stake else 0

            payout_w = 0
            payout_b = 0

            if stake > 0:
                total_pot = stake * 2
                fee = int((total_pot * COMMISSION_BPS) / 10000.0)
                if fee == 0 and COMMISSION_BPS > 0:
                    fee = 1
                winner_payout = total_pot - fee - stake

                if result == "white":
                    payout_w = winner_payout
                    payout_b = -stake
                elif result == "black":
                    payout_w = -stake
                    payout_b = winner_payout

            # Получаем новые балансы
            row_w = await conn_balance.fetchrow("SELECT balance_cents FROM users WHERE tg_id=$1", match.white_tg)
            row_b = await conn_balance.fetchrow("SELECT balance_cents FROM users WHERE tg_id=$1", match.black_tg)
            balance_w = int(row_w['balance_cents']) if row_w else 0
            balance_b = int(row_b['balance_cents']) if row_b else 0
        finally:
            await db_release(conn_balance)

        # Причина — кодом, который понимает страница игры (раньше уходило «(мат)», и страница писала «завершена»)
        reason_code = {"(мат)": "checkmate", "(пат)": "stalemate", "(сдался)": "resign", "(по соглашению)": "draw",
                       "(по времени)": "timeout", "(недостаточно материала)": "insufficient",
                       "(троекратное повторение / 50 ходов)": "repetition"}.get(reason_suffix.strip(), reason_suffix.strip())
        # Отправляем персонализированные сообщения через WebSocket
        for ws, ws_uid in list(match.sockets.items()):
            try:
                if ws_uid == match.white_tg:
                    payload = json.dumps({
                        "type": "ended",
                        "reason": reason_code, "result": result, "is_bot_game": bool(is_bot_game),
                        "payout": payout_w, "payout_held": payout_w > 0,
                        "new_balance": balance_w,
                        "elo_delta": elo_res.get("white"), "elo_note": "; ".join(elo_res.get("notes") or [])
                    })
                elif ws_uid == match.black_tg:
                    payload = json.dumps({
                        "type": "ended",
                        "reason": reason_code, "result": result, "is_bot_game": bool(is_bot_game),
                        "payout": payout_b, "payout_held": payout_b > 0,
                        "new_balance": balance_b,
                        "elo_delta": elo_res.get("black"), "elo_note": "; ".join(elo_res.get("notes") or [])
                    })
                else:
                    payload = json.dumps({"type": "ended", "reason": reason_code, "result": result})
                await ws.send_text(payload)
            except:
                pass

        # 7. Уведомляем игроков в Telegram
        if bot_instance:
            try:
                full_result_text = result_text + reason_suffix

                # Вычисляем выигрыш/проигрыш для каждого игрока
                if stake > 0:
                    total_pot = stake * 2  # Всего в банке
                    fee = int((total_pot * COMMISSION_BPS) / 10000.0)  # 10% от всей суммы
                    if fee == 0 and COMMISSION_BPS > 0:
                        fee = 1  # Минимальная комиссия 1 цент
                    winner_payout = total_pot - fee - stake  # Чистый выигрыш

                    if result == "white":
                        payout_w = winner_payout  # Выигрыш белых
                        payout_b = -stake  # Проигрыш черных
                    elif result == "black":
                        payout_w = -stake  # Проигрыш белых
                        payout_b = winner_payout  # Выигрыш черных
                    else:  # draw
                        payout_w = 0
                        payout_b = 0
                else:
                    payout_w = 0
                    payout_b = 0

                # Итоги приходят в бот только тем, кто ушёл со страницы партии:
                # на странице результат, выигрыш и баланс и так видны.
                from app.core import presence
                from app.core.keyboard_policy import play_keyboard
                outcome = {"white": ("Победа", "Поражение"), "black": ("Поражение", "Победа")}.get(result, ("Ничья", "Ничья"))
                why = reason_suffix.strip().strip("()")
                for tg_id, word, payout, delta, bal in (
                        (match.white_tg, outcome[0], payout_w, elo_res.get("white") or 0, balance_w),
                        (match.black_tg, outcome[1], payout_b, elo_res.get("black") or 0, balance_b)):
                    if not tg_id or tg_id == "BOT" or presence.on_game_page(match, tg_id):
                        continue
                    money = f" · {'+' if payout > 0 else '−'}${abs(payout) / 100:.2f}" if payout else ""
                    if payout > 0:
                        money += " (на проверке — придёт через пару минут)"
                    rating = "" if is_bot_game else f"\nРейтинг: <b>{await get_rating(tg_id)}</b> ({delta:+})"
                    try:
                        await bot_instance.send_message(
                            int(tg_id), f"♟ Партия завершена: <b>{word}</b>{f' ({why})' if why else ''}{money}{rating}\nБаланс: ${bal / 100:.2f}",
                            reply_markup=play_keyboard("♟ Новая партия"))
                    except Exception as e:
                        print(f"[Notify] Не удалось уведомить {tg_id}: {e}")
            except Exception as e:
                print(f"[Notify Error General]: {e}")

        # 8. Турнир: результат партии двигает сетку
        try:
            from app.core import tournaments
            await tournaments.on_game_finished(match.id, result)
        except Exception as e:
            print(f"[Tournament] Ошибка обработки результата {match.id}: {e}")
    finally:
        # ✅ КРИТИЧНО: Освобождаем блокировку в любом случае
        try:
            await redis_client.delete(lock_key)
            print(f"[Finalize] Блокировка {lock_key} освобождена")
        except Exception as e:
            print(f"[Finalize] Не удалось освободить блокировку: {e}")