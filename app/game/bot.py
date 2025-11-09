"""
Модуль для управления ходами бота через Stockfish
"""
import asyncio
import subprocess
import chess
from typing import Optional

STOCKFISH_PATH = "./stockfish"
BOT_SKILL_LEVEL = 10  # Уровень бота (0-20, где 20 - максимальный)
BOT_DEPTH = 15  # Глубина поиска


async def get_bot_move(fen: str) -> Optional[str]:
    """
    Генерирует ход бота для позиции FEN через Stockfish.

    Args:
        fen: FEN-строка текущей позиции

    Returns:
        Ход в формате UCI (например, "e2e4") или None при ошибке
    """
    process = None
    start_time = time.time()
    
    try:
        # ✅ УЛУЧШЕНИЕ: Жесткий таймаут на весь процесс (20 сек максимум)
        async def _get_move_with_timeout():
            nonlocal process
            
            # Запускаем Stockfish с таймаутом
            process = await asyncio.wait_for(
                asyncio.create_subprocess_exec(
                    STOCKFISH_PATH,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE
                ),
                timeout=3.0
            )

        # Отправляем команды по очереди и читаем вывод
        commands = [
            b"uci\n",
            f"setoption name Skill Level value {BOT_SKILL_LEVEL}\n".encode(),
            f"position fen {fen}\n".encode(),
            f"go depth {BOT_DEPTH}\n".encode(),
        ]

        # Отправляем команды
        for cmd in commands:
            process.stdin.write(cmd)
            await process.stdin.drain()

        # Читаем вывод построчно с таймаутом
        move_uci = None
        try:
            # ✅ ИСПРАВЛЕНИЕ: Более надежная обработка вывода
            max_attempts = 50  # Максимум 50 строк (защита от зависания)
            attempt = 0
            
            while attempt < max_attempts:
                attempt += 1
                try:
                    line = await asyncio.wait_for(process.stdout.readline(), timeout=15.0)
                except asyncio.TimeoutError:
                    print(f"[Bot] Таймаут при чтении строки {attempt}")
                    break
                
                if not line:
                    break

                line_str = line.decode().strip()
                
                # Логируем важные строки для отладки
                if line_str.startswith(("info", "bestmove")):
                    print(f"[Bot Debug] {line_str[:100]}")
                
                if line_str.startswith("bestmove"):
                    parts = line_str.split()
                    if len(parts) >= 2:
                        move_uci = parts[1]
                        print(f"[Bot] Stockfish предлагает ход: {move_uci} для позиции {fen[:20]}...")
                        break
        except Exception as e:
            print(f"[Bot] Ошибка при чтении вывода Stockfish: {e}")

        # Завершаем процесс
        try:
            process.stdin.write(b"quit\n")
            await process.stdin.drain()
            await asyncio.wait_for(process.wait(), timeout=2.0)
        except:
            process.kill()
            await process.wait()

        if not move_uci:
            print(f"[Bot] Не удалось получить ход от Stockfish")
            return None

        return move_uci

    except Exception as e:
        print(f"[Bot] Ошибка при генерации хода бота: {e}")
        try:
            if process and process.returncode is None:
                process.kill()
                await process.wait()
        except:
            pass
        return None


async def make_bot_move_for_match(match_obj) -> Optional[str]:
    """
    Генерирует ход бота для текущей позиции в игре.

    Args:
        match_obj: Объект Match из game.state

    Returns:
        Ход в формате UCI или None при ошибке
    """
    try:
        # Создаем доску из текущего FEN
        board = chess.Board()
        if match_obj.fen == "startpos":
            board.set_fen(chess.STARTING_FEN)
        else:
            board.set_fen(match_obj.fen)

        fen = board.fen()

        # Получаем ход от Stockfish
        move_uci = await get_bot_move(fen)

        if not move_uci:
            return None

        # Проверяем легальность хода
        try:
            move = chess.Move.from_uci(move_uci)
            if move in board.legal_moves:
                return move_uci
            else:
                print(f"[Bot] Ход {move_uci} не легален для текущей позиции")
                return None
        except ValueError as e:
            print(f"[Bot] Неверный формат хода: {move_uci}, ошибка: {e}")
            return None

    except Exception as e:
        print(f"[Bot] Ошибка при генерации хода: {e}")
        return None
