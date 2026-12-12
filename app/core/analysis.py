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

ANALYSIS_WORKER_COUNT = 4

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

        analysis_limit = chess.engine.Limit(time=2.0)
        boards = []
        board = game.board()
        for move in mainline_moves:
            boards.append(board.copy())
            board.push(move)
        boards.append(board.copy())

        print(f"[Analyzer] Собрано {len(boards)} позиций. Начинаю {len(boards)} анализ(а)...")
        scores_pov = []
        for i, b in enumerate(boards):
            # Адаптивный лимит: 1 сек для простых позиций, 2 сек для сложных
            complexity = len(list(b.legal_moves))
            time_limit = 1.0 if complexity < 20 else 2.0
            info = await engine.analyse(b, chess.engine.Limit(time=time_limit))
            score_val = info["score"].relative.score(mate_score=10000)
            scores_pov.append(score_val)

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
                "cpl": round(cpl)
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
    Умная система анти-чита с учетом:
    - Сложности позиций
    - Истории игрока
    - Временных паттернов
    - Blur-времени
    """
    conn = None
    try:
        conn = await db_connect()

        # ✅ НОВОЕ: Пропускаем игры с ботом
        is_bot_game = await conn.fetchval("SELECT is_bot_game FROM games WHERE match_id=$1", match_id)
        if is_bot_game:
            print(f"[AutoBan] Матч {match_id} - игра с ботом. Анализ пропущен.")
            await db_release(conn)
            return

        game_row = await conn.fetchrow("SELECT white_tg_id, black_tg_id, total_blur_sec_w, total_blur_sec_b FROM games WHERE match_id=$1", match_id)
        if not (game_row and game_row['white_tg_id'] and game_row['black_tg_id']):
            print(f"[AutoBan] Не найдены ID игроков для матча {match_id}. Пропуск.")
            await db_release(conn)
            return

        players_data = {
            game_row['white_tg_id']: {'blur_sec': game_row['total_blur_sec_w'], 'color': 'white'},
            game_row['black_tg_id']: {'blur_sec': game_row['total_blur_sec_b'], 'color': 'black'}
        }

        # Анализ сложности позиций (новое!)
        async def _get_position_complexity(pgn_string: str) -> list:
            """Возвращает список сложности каждой позиции (кол-во легальных ходов)."""
            try:
                pgn = io.StringIO(pgn_string)
                game = chess.pgn.read_game(pgn)
                if not game:
                    return []

                complexities = []
                board = game.board()
                for move in game.mainline_moves():
                    # Количество легальных ходов = сложность позиции
                    legal_moves_count = len(list(board.legal_moves))
                    complexities.append(legal_moves_count)
                    board.push(move)

                return complexities
            except:
                return []

        # ✅ НОВОЕ: Анализ паттернов движения мыши
        async def _analyze_mouse_patterns(tg_id: str) -> int:
            """Возвращает дополнительные очки подозрительности на основе движения мыши."""
            mouse_row = await conn.fetchrow(
                "SELECT * FROM mouse_stats WHERE match_id = $1 AND tg_id = $2 ORDER BY recorded_at DESC LIMIT 1",
                match_id, tg_id
            )

            if not mouse_row:
                return 0  # Нет данных о мыши (мобильное устройство?)

            suspicion_points = 0
            total_movements = mouse_row['total_movements'] or 0
            linearity = float(mouse_row['linearity_score'] or 0.0)
            teleports = mouse_row['teleport_count'] or 0
            micro_jitter = float(mouse_row['micro_jitter_score'] or 0.0)
            avg_speed = float(mouse_row['avg_speed'] or 0.0)

            # Минимум 50 движений для анализа
            if total_movements < 50:
                return 0

            # 1. Слишком прямолинейное движение (боты двигают по прямой)
            if linearity > 0.90:
                suspicion_points += 3
                print(f"[Mouse] {tg_id}: Очень прямолинейное движение (linearity={linearity:.3f})")
            elif linearity > 0.85:
                suspicion_points += 1

            # 2. Отсутствие микродрожания (у людей всегда есть)
            if micro_jitter < 0.03:
                suspicion_points += 2
                print(f"[Mouse] {tg_id}: Нет микродрожания (jitter={micro_jitter:.3f})")
            elif micro_jitter < 0.05:
                suspicion_points += 1

            # 3. Множественные телепортации (мгновенные прыжки)
            if teleports > 5:
                suspicion_points += 2
                print(f"[Mouse] {tg_id}: Множественные телепортации ({teleports})")
            elif teleports > 3:
                suspicion_points += 1

            # 4. Подозрительная скорость (слишком стабильная или слишком быстрая)
            if avg_speed > 2000:  # >2000 px/s = нечеловечески быстро
                suspicion_points += 2
                print(f"[Mouse] {tg_id}: Нечеловечески быстрое движение (speed={avg_speed:.1f})")
            elif avg_speed < 50 and total_movements > 100:  # Слишком медленное при большом количестве движений
                suspicion_points += 1

            return suspicion_points

        # Анализ временных паттернов (улучшенный)
        async def _analyze_time_patterns(tg_id: str) -> int:
            """Возвращает дополнительные очки подозрительности на основе паттернов времени."""
            moves_times = await conn.fetch(
                "SELECT duration_ms FROM game_moves WHERE match_id = $1 AND tg_id = $2 ORDER BY move_id ASC",
                match_id, tg_id
            )
            if len(moves_times) < TIME_PATTERN_MIN_MOVES:
                return 0

            times = [m['duration_ms'] for m in moves_times]
            avg_time = sum(times) / len(times)
            variance = sum((t - avg_time) ** 2 for t in times) / len(times)
            std_dev = variance ** 0.5

            # Слишком стабильное время (низкий std_dev) = подозрительно
            # НО ТОЛЬКО если среднее время > 1 сек (быстрые игроки могут быть стабильны)
            if avg_time > 1000 and std_dev < TIME_PATTERN_STABLE_THRESHOLD:
                print(f"[AntiCheat Pattern] {tg_id}: Подозрительно стабильное время (avg={avg_time:.0f}ms, std={std_dev:.0f}ms)")
                return 2  # Было 3, снизили

            # Слишком много ходов с одинаковым временем
            time_buckets = {}
            for t in times:
                bucket = round(t / 1000) * 1000  # Округляем до секунд
                time_buckets[bucket] = time_buckets.get(bucket, 0) + 1

            max_same_time = max(time_buckets.values())
            if max_same_time > len(times) * TIME_PATTERN_SAME_TIME_PERCENT:
                print(f"[AntiCheat Pattern] {tg_id}: {max_same_time}/{len(times)} ходов с одинаковым временем")
                return 1  # Было 2, снизили

            return 0

        # Проверка истории игрока
        async def _get_player_history(tg_id: str) -> dict:
            """Возвращает статистику игрока для контекста."""
            total_games = await conn.fetchval(
                "SELECT COUNT(*) FROM games WHERE (white_tg_id=$1 OR black_tg_id=$1) AND result IS NOT NULL AND result <> 'aborted'",
                tg_id
            )

            avg_cpl_history = await conn.fetchval(
                """SELECT AVG(cpl) FROM game_moves 
                   WHERE tg_id=$1 AND cpl IS NOT NULL AND cpl > 0""",
                tg_id
            )

            return {
                'total_games': total_games or 0,
                'avg_cpl': avg_cpl_history or 50.0  # Default для новых игроков
            }

        # 2. Получаем сложность позиций для контекста
        game_pgn = await conn.fetchval("SELECT pgn FROM games WHERE match_id=$1", match_id)
        position_complexities = await _get_position_complexity(game_pgn or "")

        # 3. Проверяем каждого игрока
        for tg_id, data in players_data.items():
            # ✅ НОВОЕ: Админ полностью пропускается античитом
            if str(tg_id) == ADMIN_TG_ID or str(tg_id) == '5782120726':
                print(f"[AutoBan] {tg_id} - АДМИН. Античит пропущен полностью.")
                # Сбрасываем все штрафы на всякий случай
                await conn.execute(
                    "UPDATE users SET is_banned = 0, suspicion_score = 0, temp_ban_count = 0, temp_banned_until = NULL WHERE tg_id = $1", 
                    tg_id
                )
                continue

            user_row = await conn.fetchrow("SELECT suspicion_score, is_banned, username AS name, elo AS rating FROM users WHERE tg_id=$1", tg_id)
            if not user_row: continue

            current_score = user_row['suspicion_score']
            player_blur_sec = float(data['blur_sec'] or 0.0)
            player_rating = int(user_row['rating'] or 1200)

            # ✅ НОВОЕ: Определяем уровень игрока по рейтингу
            if player_rating >= HIGH_RATING_THRESHOLD:
                rating_level = "high"  # Сильный игрок - ожидаем хорошую игру
            elif player_rating >= MEDIUM_RATING_THRESHOLD:
                rating_level = "medium"  # Средний игрок
            else:
                rating_level = "low"  # Слабый игрок

            print(f"[AutoBan] {tg_id}: Рейтинг {player_rating} (уровень: {rating_level})")

            # 4. Получаем историю игрока
            player_history = await _get_player_history(tg_id)

            # ВАЖНО: Если игрок новый (< MIN_GAMES_FOR_BAN партий), не баним
            if player_history['total_games'] < MIN_GAMES_FOR_BAN:
                print(f"[AutoBan] {tg_id}: Новый игрок ({player_history['total_games']} партий). Анализ без бана.")
                # Можем накапливать очки, но не банить
                max_score_for_new = 15  # Ограничение для новичков
            else:
                max_score_for_new = 999  # Нет ограничения

            # 5. Получаем ВСЕ ходы игрока (CPL + Время)
            moves = await conn.fetch(
                "SELECT cpl, duration_ms, move_number FROM game_moves WHERE match_id = $1 AND tg_id = $2 AND cpl IS NOT NULL ORDER BY move_id ASC",
                match_id, tg_id
            )

            if len(moves) < MIN_MOVES_FOR_ANALYSIS:
                print(f"[AutoBan] {tg_id}: Недостаточно ходов ({len(moves)}) для анализа.")
                continue

            score_change = 0
            cheating_moves_found = 0
            move_color = data['color']

            # 6. Умный анализ каждого хода с учетом сложности позиции
            fast_complex_moves = 0  # Счетчик слишком быстрых ходов в сложных позициях

            for i, move in enumerate(moves):
                cpl = move['cpl']
                duration_ms = move['duration_ms']
                move_num = move['move_number']

                # Получаем сложность позиции (если есть данные)
                complexity_index = (move_num - 1) * 2 + (0 if move_color == 'white' else 1)
                position_complexity = position_complexities[complexity_index] if complexity_index < len(position_complexities) else 20

                # НОВАЯ ЛОГИКА: Учитываем сложность позиции
                is_simple_position = position_complexity < POSITION_COMPLEXITY_THRESHOLD
                is_very_complex = position_complexity >= FAST_MOVE_COMPLEX_POSITION

                # 🔥 НОВОЕ: Детекция слишком быстрых ходов в очень сложных позициях
                if is_very_complex and duration_ms < FAST_MOVE_THRESHOLD_MS and cpl < 30:
                    # Используем константы с учетом рейтинга
                    if rating_level == "high":
                        score_change += FAST_COMPLEX_SUSPICION_HIGH
                    else:
                        score_change += FAST_COMPLEX_SUSPICION_BASE
                    fast_complex_moves += 1
                    print(f"[AntiCheat] {tg_id}: Ход #{move_num} слишком быстрый ({duration_ms}ms) для сложности {position_complexity}")

                # ✅ УЛУЧШЕНО: CPL анализ с учетом рейтинга игрока (используем константы)

                # Определяем множитель на основе рейтинга
                if rating_level == "high":
                    rating_multiplier = HIGH_RATING_CPL_MULTIPLIER
                elif rating_level == "medium":
                    rating_multiplier = MEDIUM_RATING_CPL_MULTIPLIER
                else:  # low
                    rating_multiplier = LOW_RATING_CPL_MULTIPLIER

                # Экстремально низкий CPL < 10
                if cpl < 10:
                    if is_simple_position:
                        score_change += 0  # Простая позиция - норма
                    else:
                        base_score = SUSPICION_SCORE_CPL_LT_10_BASE
                        if duration_ms < 3000:
                            score_change += int(base_score * rating_multiplier * 1.5)
                            if score_change > 1:  # Только если достаточно подозрительно
                                cheating_moves_found += 1
                        else:
                            score_change += int(base_score * rating_multiplier)

                # Очень низкий CPL < 20
                elif cpl < 20:
                    if is_simple_position:
                        score_change += 0  # Простая позиция
                    else:
                        base_score = SUSPICION_SCORE_CPL_LT_20_BASE
                        if duration_ms < 5000:
                            score_change += int(base_score * rating_multiplier)
                            if score_change > 1:  # Только если достаточно подозрительно
                                cheating_moves_found += 1
                        else:
                            # Медленный ход с низким CPL менее подозрителен
                            score_change += int(base_score * rating_multiplier * 0.5)

                # Низкий CPL < 30
                elif cpl < 30:
                    if not is_simple_position and rating_level == "low":
                        if duration_ms < 2000:
                            score_change += SUSPICION_SCORE_CPL_LT_30_BASE

                # Грубые ошибки (снижают подозрения) - используем константу
                elif cpl > 100:
                    score_change += SUSPICION_SCORE_CPL_GT_100  # Это отрицательное значение

            # 7. УМНАЯ КОРРЕКТИРОВКА ОЦЕНКИ
            move_count = len(moves)
            avg_blur_per_move = player_blur_sec / move_count if move_count > 0 else 0.0
            cpl_base_score = score_change

            # Добавляем анализ временных паттернов
            time_pattern_score = await _analyze_time_patterns(tg_id)
            cpl_base_score += time_pattern_score

            # ✅ НОВОЕ: Добавляем анализ движения мыши
            mouse_pattern_score = await _analyze_mouse_patterns(tg_id)
            cpl_base_score += mouse_pattern_score

            # Учитываем историю игрока
            avg_cpl_history = player_history['avg_cpl']
            current_avg_cpl = sum(m['cpl'] for m in moves) / len(moves)

            # Если текущий CPL сильно ниже обычного - это подозрительно
            if current_avg_cpl < avg_cpl_history * 0.5 and avg_cpl_history > 30:
                print(f"[AntiCheat] {tg_id}: Аномально низкий CPL! Обычно {avg_cpl_history:.1f}, сейчас {current_avg_cpl:.1f}")
                cpl_base_score += 3

            final_change = cpl_base_score

            # ✅ УЛУЧШЕНО: Blur-корректировка более мягкая и учитывает рейтинг
            if cpl_base_score > 8:  # Было 5 - теперь только для очень подозрительных
                if player_blur_sec < BLUR_EXTREME_THRESHOLD: 
                    # Сильные игроки могут играть быстро с малым blur
                    if rating_level == "high":
                        final_change = cpl_base_score * 1.3  # Минимальное усиление
                    else:
                        final_change = cpl_base_score * 1.8  # Было 2.5
                    print(f"[AutoBan] Усиление очков: {int(final_change)} (Причина: Почти нет 'blur' < {BLUR_EXTREME_THRESHOLD} сек)")
                elif player_blur_sec < BLUR_SUSPICIOUS_THRESHOLD: 
                    if rating_level == "high":
                        final_change = cpl_base_score * 1.1  # Минимальное усиление
                    else:
                        final_change = cpl_base_score * 1.3  # Было 1.5
                    print(f"[AutoBan] Усиление очков: {int(final_change)} (Причина: Мало 'blur' < {BLUR_SUSPICIOUS_THRESHOLD} сек)")
                elif player_blur_sec > 30 and avg_blur_per_move < 1.0:
                    final_change = cpl_base_score * 0.8  # Было 0.7
                    print(f"[AutoBan] Снижение очков: {int(final_change)} (Причина: 'Человеческий' паттерн blur)")
            else:
                # Если нет других подозрений, blur не важен
                final_change = cpl_base_score

            # ✅ НОВОЕ: Детектор аномалий (сравнение с историческим профилем)
            anomaly_points = await detect_anomalies(tg_id, recent_games_count=5)
            if anomaly_points > 0:
                print(f"[Anomaly] {tg_id}: Обнаружено {anomaly_points} очков аномалий")
                final_change += anomaly_points

            # 8. Обновление счета
            new_score = current_score + int(final_change)
            if new_score < 0: new_score = 0

            # ML-античит: обученная модель добавляет очки; без модели вероятность только сохраняется для админа
            try:
                from app.core.ml_anticheat import detector as ml_detector
                ml_points, ml_prob = await ml_detector.score_bonus(tg_id, new_score)
                if ml_points:
                    new_score += ml_points
                    print(f"[ML AntiCheat] {tg_id}: вероятность {ml_prob:.0%}, +{ml_points} очков (итого {new_score})")
                if ml_prob is not None:
                    await conn.execute("UPDATE users SET ml_cheat_probability = $1 WHERE tg_id = $2", ml_prob, tg_id)
            except Exception as e:
                print(f"[ML AntiCheat] Ошибка для {tg_id}: {e}")

            # Ограничиваем счет для новых игроков
            if new_score > max_score_for_new:
                new_score = max_score_for_new
                print(f"[AutoBan] {tg_id}: Счет ограничен до {max_score_for_new} (новый игрок)")

            new_ban_status = user_row['is_banned']

            print(f"[AutoBan] ID {tg_id}: История: {player_history['total_games']} игр, avg CPL={avg_cpl_history:.1f}. Текущий CPL={current_avg_cpl:.1f}")
            print(f"[AutoBan] ID {tg_id}: Blur={player_blur_sec:.1f}s (Avg: {avg_blur_per_move:.2f}s/ход). Найдено {cheating_moves_found} подозрительных ходов.")
            print(f"[AutoBan] ID {tg_id}: Слишком быстрых ходов в сложных позициях: {fast_complex_moves}")
            print(f"[AutoBan] ID {tg_id}: Изм. очков: {int(final_change):+}. Новый счет: {new_score} / {SUSPICION_SCORE_BAN_THRESHOLD}")

            # 9. Логика бана (ТОЛЬКО для опытных игроков)
            if user_row['is_banned'] == 0 and new_score >= SUSPICION_SCORE_BAN_THRESHOLD and player_history['total_games'] >= MIN_GAMES_FOR_BAN:
                new_ban_status = 1
                print(f"🚨 [AutoBan] ИГРОК АВТОМАТИЧЕСКИ ЗАБАНЕН! 🚨")
                if ADMIN_TG_ID and bot_instance:
                    try:
                        admin_text = (
                            f"🚨 **Игрок автоматически забанен! (Smart Anti-Cheat v3)**\n\n"
                            f"**ID:** <code>{tg_id}</code>\n"
                            f"**Имя:** {user_row['name']}\n"
                            f"**Матч:** <code>{match_id}</code>\n\n"
                            f"📊 **Статистика:**\n"
                            f"• Всего партий: {player_history['total_games']}\n"
                            f"• Средний CPL (история): {avg_cpl_history:.1f}\n"
                            f"• CPL в этой игре: {current_avg_cpl:.1f}\n"
                            f"• Подозрительных ходов: {cheating_moves_found}\n"
                            f"• Быстрых ходов в сложных позициях: {fast_complex_moves}\n"
                            f"• Blur-время: {player_blur_sec:.1f}с (avg: {avg_blur_per_move:.2f}с/ход)\n"
                            f"• Счетчик подозрений: **{new_score}** / {SUSPICION_SCORE_BAN_THRESHOLD}\n"
                        )
                        await bot_instance.send_message(int(ADMIN_TG_ID), admin_text, parse_mode="Markdown")
                    except Exception as e:
                        print(f"[AutoBan] Не смог отправить уведомление админу: {e}")

            # 8. Обновляем БД
            # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1, $2, $3'
            await conn.execute(
                "UPDATE users SET suspicion_score = $1, is_banned = $2 WHERE tg_id = $3",
                new_score, new_ban_status, tg_id
            )

            # ✅ НОВОЕ: Периодически обновляем профиль игрока (каждые 10 игр)
            if player_history['total_games'] % 10 == 0:
                try:
                    profile = await build_player_profile(tg_id)
                    if profile:
                        await save_player_profile(profile)
                        print(f"[Profile] Профиль {tg_id} обновлен (игр: {player_history['total_games']})")
                except Exception as e:
                    print(f"[Profile] Ошибка обновления профиля {tg_id}: {e}")

        # ❗️ ИЗМЕНЕНИЕ: Убираем conn.commit() 
    except Exception as e:
        print(f"[AutoBan] !!! КРИТИЧЕСКАЯ ОШИБКА в _update_suspicion_score: {e}")
    finally:
        if conn: # ❗️ ИЗМЕНЕНИЕ: Закрываем (возвращаем в пул) соединение
            await db_release(conn)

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
                        # ❗️ ИЗМЕНЕНИЕ: executemany ожидает список кортежей (tuples)
                        (move['cpl'], match_id, move['num'], move['color'])
                        for move in move_cpl_data
                    ]
                    # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1, $2, $3, $4'
                    # ❗️ ИЗМЕНЕНИЕ: .executemany()
                    await conn_cpl.executemany(
                        "UPDATE game_moves SET cpl = $1 WHERE match_id = $2 AND move_number = $3 AND color = $4",
                        update_data
                    )
                    print(f"[Analyzer] Обновлено {len(update_data)} CPL-записей в 'game_moves' для {match_id}.")
                finally:
                    await db_release(conn_cpl)
            except Exception as e:
                print(f"!!! Ошибка обновления CPL в 'game_moves': {e}")

            await _update_suspicion_score(match_id, bot_instance)
        else:
            print(f"[Analyzer] Ошибка анализа матча {match_id}.")
            status = 'error'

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
                await conn_err.execute("UPDATE analysis_queue SET status='error' WHERE match_id=$1", match_id)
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


async def analysis_worker_pool(bot_instance):
    """Асинхронный воркер."""
    print(f"[Analyzer] Пул воркеров ({ANALYSIS_WORKER_COUNT}) запущен.")
    while True:
        try:
            conn = await db_connect()
            jobs = []
            try:
                # ❗️ SQL ИЗМЕНЕНИЕ: '?' -> '$1', .fetchall() -> .fetch()
                jobs = await conn.fetch("SELECT match_id, pgn FROM analysis_queue WHERE status='pending' LIMIT $1", ANALYSIS_WORKER_COUNT)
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
                await asyncio.sleep(5) 
        except Exception as e:
            print(f"[Analyzer] Ошибка в цикле пула воркеров: {e}")
            await asyncio.sleep(20)