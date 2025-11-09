// ===========================
// ГЛОБАЛЬНЫЕ ПЕРЕМЕННЫЕ И СОСТОЯНИЕ
// ===========================
let ws = null;
let board = null;
let game = null;
let myColor = null;
let amPlayer = false;
let isEnded = false;
let whiteTime = 1800;
let blackTime = 1800;
let timerInterval = null;
let lastServerTime = { white: 1800, black: 1800 };
let uid = null;
let matchId = null;
let authToken = null;
let captchaPassed = false;

// --- ⚠️ БЛОК (ДЕТЕКЦИЯ СМЕНЫ ВКЛАДКИ) ⚠️ ---
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'hidden' && ws && ws.readyState === WebSocket.OPEN && amPlayer && !isEnded) {
    console.log('Sending blur telemetry...');
    ws.send(JSON.stringify({ type: 'telemetry', event: 'blur' }));
  }
  if (document.visibilityState === 'visible' && ws && ws.readyState === WebSocket.OPEN && amPlayer && !isEnded) {
    console.log('Sending focus telemetry...');
    ws.send(JSON.stringify({ type: 'telemetry', event: 'focus' }));
  }
});
// --- ⚠️ КОНЕЦ БЛОКА ⚠️ ---

// ===========================
// ИНИЦИАЛИЗАЦИЯ
// ===========================
const urlParams = new URLSearchParams(location.search);
matchId = urlParams.get('mid');
authToken = urlParams.get('token') || '';

// Читаем сохраненный UID для переподключения
uid = localStorage.getItem('chess_uid');
if (!uid) {
  uid = 'u_' + Math.random().toString(36).substr(2, 9);
  localStorage.setItem('chess_uid', uid);
}

console.log('Match ID:', matchId, 'UID:', uid);

// Инициализация: проверяем капчу
async function initApp() {
  try {
    console.log('Checking match info...');
    const response = await fetch(`/api/match_info/${matchId}`);
    const data = await response.json();

    if (!data.success) {
      alert('Ошибка загрузки игры: ' + (data.error || 'Unknown'));
      return;
    }

    console.log('Match info:', data);

    const isReplitDev = location.hostname.includes('replit.dev');

    if (data.is_bot_game || isReplitDev) {
      console.log(isReplitDev ? '[SECURITY] Captcha skipped for Replit dev domain' : '[SECURITY] Bot game detected, skipping captcha');
      captchaPassed = true;
      initWebSocket();
    } else {
      console.log('Human game detected - captcha required but not implemented');
      alert('Извините, игры против людей временно недоступны. Попробуйте игру с ботом через команду /bot');
    }
  } catch (err) {
    console.error('Init error:', err);
    alert('Ошибка загрузки игры. Попробуйте обновить страницу.');
  }
}

// Глобальный обработчик ошибок
window.addEventListener('error', (e) => {
  console.error('❌ Global error:', e.message, e.filename, e.lineno, e.colno);
  console.error('Stack:', e.error?.stack);
});

window.addEventListener('unhandledrejection', (e) => {
  console.error('❌ Unhandled promise rejection:', e.reason);
});

// Проверяем загрузку библиотек перед инициализацией
function checkLibrariesLoaded() {
  console.log('🔍 Checking libraries...', {
    Chess: typeof Chess,
    Chessboard: typeof Chessboard,
    jQuery: typeof $,
    readyState: document.readyState
  });

  const maxAttempts = 150; // 15 секунд
  let attempts = 0;

  const checkInterval = setInterval(() => {
    attempts++;

    const chessLoaded = typeof Chess !== 'undefined';
    const chessboardLoaded = typeof Chessboard !== 'undefined';
    const jqueryLoaded = typeof $ !== 'undefined';

    if (chessLoaded && chessboardLoaded && jqueryLoaded) {
      clearInterval(checkInterval);
      console.log('✅ All libraries loaded successfully');

      // Дополнительная проверка что DOM готов
      if (document.readyState === 'loading') {
        console.log('⏳ Waiting for DOM...');
        document.addEventListener('DOMContentLoaded', () => {
          console.log('✅ DOM ready');
          setTimeout(initApp, 100); // Небольшая задержка для надежности
        });
      } else {
        console.log('✅ DOM already ready');
        setTimeout(initApp, 100);
      }
    } else {
      if (attempts % 20 === 0) {
        console.log(`⏳ Still waiting... (${attempts}/150)`, {
          Chess: chessLoaded,
          Chessboard: chessboardLoaded,
          jQuery: jqueryLoaded
        });
      }

      if (attempts >= maxAttempts) {
        clearInterval(checkInterval);
        console.error('❌ Failed to load libraries after 15 seconds');

        // Детальная диагностика
        const missing = [];
        if (!chessLoaded) missing.push('Chess.js');
        if (!chessboardLoaded) missing.push('Chessboard.js');
        if (!jqueryLoaded) missing.push('jQuery');

        const errorMsg = `Не удалось загрузить: ${missing.join(', ')}\n\n` +
          `Проверьте:\n` +
          `1. Интернет-соединение\n` +
          `2. Доступность CDN (unpkg.com, cdnjs.com)\n` +
          `3. Попробуйте обновить страницу (Ctrl+F5)`;

        alert(errorMsg);

        // Показываем ошибку на странице
        const statusEl = document.getElementById('status');
        if (statusEl) {
          statusEl.textContent = `Ошибка загрузки библиотек: ${missing.join(', ')}`;
          statusEl.style.color = 'red';
        }
      }
    }
  }, 100);
}

// Запускаем проверку сразу
console.log('🚀 Starting library check...');
checkLibrariesLoaded();

// ===========================
// WEBSOCKET
// ===========================
function initWebSocket() {
  const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';

  // ✅ RECONNECT: Используем stored_uid если есть, иначе token
  const storedUid = localStorage.getItem(`reconnect_uid_${matchId}`);
  let wsUrl;

  if (storedUid) {
    // Reconnect с сохранённым UID
    wsUrl = `${protocol}//${location.host}/ws/${matchId}?uid=${uid}&stored_uid=${storedUid}`;
    console.log('Reconnecting with stored_uid:', storedUid);
  } else {
    // Первое подключение с token
    wsUrl = `${protocol}//${location.host}/ws/${matchId}?uid=${uid}&token=${authToken}`;
    console.log('First connection with token');
  }

  console.log('Connecting to WebSocket:', wsUrl);
  ws = new WebSocket(wsUrl);

  ws.onopen = () => {
    console.log('WebSocket connected');
  };

  ws.onmessage = (event) => {
    try {
      const data = JSON.parse(event.data);
      console.log('WS message:', data);
      handleServerMessage(data);
    } catch (e) {
      console.error('Error handling WebSocket message:', e, 'data:', data);
    }
  };

  ws.onerror = (err) => {
    console.error('WebSocket error:', err);
  };

  ws.onclose = (event) => {
    console.log('WebSocket closed', event.code, event.reason);

    // Переподключаемся только если игра не завершена
    if (!isEnded) {
      console.log('Reconnecting in 2 seconds...');
      setTimeout(initWebSocket, 2000);
    }
  };
}

// ===========================
// ОБРАБОТКА СООБЩЕНИЙ ОТ СЕРВЕРА
// ===========================
function handleServerMessage(data) {
  switch (data.type) {
    case 'snapshot':
      handleSnapshot(data);
      break;
    case 'init':
      handleInit(data);
      break;
    case 'move':
      handleMove(data);
      break;
    case 'time':
      handleTime(data);
      break;
    case 'time_update':
      handleTimeUpdate(data);
      break;
    case 'end':
    case 'ended':
      handleGameEnd(data);
      break;
    case 'game_resume':
      handleGameResume(data);
      break;
    case 'connection':
      handleConnection(data);
      break;
    case 'opponent_disconnected':
      handleOpponentDisconnected(data);
      break;
    case 'draw_offer':
      handleDrawOffer(data);
      break;
    case 'draw_declined':
      handleDrawDeclined(data);
      break;
    case 'error':
      handleError(data);
      break;
    default:
      console.log('Unknown message type:', data.type, data);
  }
}

function handleSnapshot(data) {
  console.log('Received snapshot:', data);

  // ✅ RECONNECT: Сохраняем uid для будущих переподключений
  if (data.uid_for_storage) {
    localStorage.setItem(`reconnect_uid_${matchId}`, data.uid_for_storage);
    console.log('Saved reconnect_uid:', data.uid_for_storage);
  }

  // Сохраняем токен для подписи ходов
  if (data.token) {
    authToken = data.token;
  }

  // Инициализация игры на основе snapshot
  if (data.match && data.match.ended) {
    updateStatus('Игра завершена');
    isEnded = true;
    return;
  }

  myColor = data.my_color;
  amPlayer = (myColor === 'white' || myColor === 'black');

  const fen = data.match?.fen || 'rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1';

  // ✅ ИСПРАВЛЕНИЕ: Проверяем что Chess.js загружен
  if (typeof Chess === 'undefined') {
    console.error('Chess.js не загружен!');
    alert('Ошибка загрузки шахматной библиотеки. Обновите страницу.');
    return;
  }

  try {
    game = new Chess(fen === 'startpos' ? undefined : fen);
  } catch (e) {
    console.error('Error initializing Chess game:', e);
    game = new Chess(); // Fallback to default position
  }

  const config = {
    draggable: amPlayer,
    position: fen === 'startpos' ? 'start' : fen,
    orientation: myColor === 'black' ? 'black' : 'white',
    pieceTheme: '/web/static/img/{piece}.png',
    onDragStart: onDragStart,
    onDrop: onDrop,
    onSnapEnd: onSnapEnd,
    moveSpeed: 'fast',
    snapbackSpeed: 500,
    snapSpeed: 100
  };

  // ✅ ИСПРАВЛЕНИЕ: Проверяем что Chessboard.js загружен
  if (typeof Chessboard === 'undefined') {
    console.error('Chessboard.js не загружен!');
    alert('Ошибка загрузки доски. Обновите страницу.');
    return;
  }

  // Проверяем элемент доски до создания
  const boardEl = document.getElementById('board');
  if (!boardEl) {
    console.error('❌ Board element #board not found!');
    updateStatus('❌ Ошибка: элемент доски не найден');
    return;
  }

  console.log('✅ Board element found:', {
    width: boardEl.offsetWidth,
    height: boardEl.offsetHeight,
    display: window.getComputedStyle(boardEl).display
  });

  try {
    console.log('🎯 Creating board with config:', {
      draggable: config.draggable,
      orientation: config.orientation,
      posType: typeof config.position
    });

    board = Chessboard('board', config);

    // Проверка что доска создалась
    if (!board || typeof board.position !== 'function') {
      throw new Error('Invalid board object');
    }

    console.log('✅ Board created successfully');

    // Автоматическая адаптация размера доски при изменении окна
    window.addEventListener('resize', () => {
      if (board && typeof board.resize === 'function') {
        board.resize();
        console.log('♻️ Board resized to fit window');
      }
    });

  } catch (e) {
    console.error('❌ Chessboard creation failed:', e);
    updateStatus('❌ Ошибка создания доски');
    alert('Ошибка создания доски. Обновите страницу (Ctrl+F5)');
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.close(1000, 'Board creation failed');
    }
    return;
  }

  // Установка имён игроков
  if (data.white_player) {
    document.getElementById('player_w').textContent = `${data.white_player.name} (${data.white_player.rating})`;
  }
  if (data.black_player) {
    document.getElementById('player_b').textContent = `${data.black_player.name} (${data.black_player.rating})`;
  }

  // Установка времени ПОСЛЕ инициализации игроков
  if (data.match) {
    whiteTime = (data.match.white_time || 1800000) / 1000;
    blackTime = (data.match.black_time || 1800000) / 1000;
    lastServerTime = { white: whiteTime, black: blackTime };
  }

  // Включаем кнопки если мы игрок
  if (amPlayer) {
    const resignBtn = document.getElementById('resignBtn');
    const drawBtn = document.getElementById('drawBtn');
    if (resignBtn) resignBtn.removeAttribute('disabled');
    // Кнопка "Ничья" только для игр против людей
    if (drawBtn && !data.match?.is_bot_game) {
      drawBtn.removeAttribute('disabled');
    } else if (drawBtn) {
      drawBtn.setAttribute('disabled', 'true');
      drawBtn.title = 'Недоступно в игре с ботом';
    }
  }

  updateStatus();
  updateTimers();
  startTimerTick();

  console.log('Board initialized successfully. My color:', myColor, 'Am player:', amPlayer);
}

function handleOpponentDisconnected(data) {
  console.log('Opponent disconnected, timeout:', data.timeout);
  updateStatus(`⏳ Соперник отключился. Ожидание ${data.timeout || 60} сек...`);
}

function handleGameResume(data) {
  console.log('🔄 Game resumed. Refreshing board...', {
    fen: data.fen?.substring(0, 30) + '...',
    myColor: myColor,
    amPlayer: amPlayer
  });

  const fen = data.fen || 'start';

  // ✅ ИСПРАВЛЕНИЕ: Пересоздаем доску с правильной конфигурацией
  if (board && typeof board.destroy === 'function') {
    console.log('Destroying old board...');
    board.destroy();
    board = null;
  }

  // Создаем новую доску с СОХРАНЕННЫМИ настройками
  const config = {
    draggable: amPlayer,
    position: fen === 'startpos' || fen === 'start' ? 'start' : fen,
    orientation: myColor === 'black' ? 'black' : 'white',
    pieceTheme: '/web/static/img/{piece}.png',
    onDragStart: onDragStart,
    onDrop: onDrop,
    onSnapEnd: onSnapEnd,
    moveSpeed: 'fast',
    snapbackSpeed: 500,
    snapSpeed: 100
  };

  console.log('Creating new board with config:', {
    draggable: config.draggable,
    orientation: config.orientation,
    position: typeof config.position === 'string' ? config.position.substring(0, 20) : 'start'
  });

  try {
    board = Chessboard('board', config);
    console.log('✅ Board recreated successfully on game_resume');
  } catch (e) {
    console.error('❌ Failed to recreate board:', e);
    alert('Ошибка восстановления доски. Обновите страницу.');
    return;
  }

  // ✅ Обновляем game.js движок
  if (fen !== 'start' && fen !== 'startpos') {
    try {
      game.load(fen);
    } catch (e) {
      console.error('Error loading FEN into game:', e);
      game.reset();
    }
  } else {
    game.reset();
  }

  // Обновляем имена игроков
  if (data.white_player) {
    document.getElementById('player_w').textContent = `${data.white_player.name} (${data.white_player.rating})`;
  }
  if (data.black_player) {
    document.getElementById('player_b').textContent = `${data.black_player.name} (${data.black_player.rating})`;
  }

  // Обновляем время
  if (data.white_time !== undefined) {
    whiteTime = data.white_time / 1000;
  }
  if (data.black_time !== undefined) {
    blackTime = data.black_time / 1000;
  }
  lastServerTime = { white: whiteTime, black: blackTime };

  // ✅ КРИТИЧНО: Включаем кнопки для игрока
  if (amPlayer) {
    enableButtons();
  }

  return;
}

function handleDrawDeclined(data) {
  alert('Соперник отклонил предложение ничьей');
}

function handleError(data) {
  console.error('Server error:', data.message);
  alert('Ошибка: ' + data.message);
}


function handleInit(data) {
  myColor = data.color;
  amPlayer = (data.color === 'white' || data.color === 'black');

  game = new Chess(data.fen || 'rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1');

  const config = {
    draggable: amPlayer,
    position: data.fen || 'start',
    orientation: myColor === 'black' ? 'black' : 'white',
    pieceTheme: '/web/static/img/{piece}.png',
    onDragStart: onDragStart,
    onDrop: onDrop,
    onSnapEnd: onSnapEnd
  };

  board = Chessboard('board', config);

  whiteTime = data.white_time || 1800;
  blackTime = data.black_time || 1800;
  lastServerTime = { white: whiteTime, black: blackTime };

  updateTimers();
  startTimerTick();

  updateStatus();
  updateMoveHistory(data.history || []);

  console.log('Game initialized:', { myColor, amPlayer, fen: data.fen });
}

function handleMove(data) {
  try {
    const move = game.move({
      from: data.from,
      to: data.to,
      promotion: data.promotion || 'q'
    });

    if (move) {
      board.position(game.fen());
      updateStatus();

      // ✅ Обновляем историю из полученных данных
      if (data.history && Array.isArray(data.history)) {
        updateMoveHistory(data.history);
      } else {
        // Резервный вариант: генерируем из game.history()
        updateMoveHistory(game.history());
      }
    }
  } catch (err) {
    console.error('Error applying move:', err);
    // Пытаемся синхронизировать состояние с сервером
    if (data.fen) {
      try {
        game.load(data.fen);
        board.position(data.fen);

        // Обновляем историю после синхронизации
        if (data.history) {
          updateMoveHistory(data.history);
        }
      } catch (loadErr) {
        console.error('Error loading FEN:', loadErr);
      }
    }
  }
}

function handleTime(data) {
  whiteTime = data.white || whiteTime;
  blackTime = data.black || blackTime;
  lastServerTime = { white: whiteTime, black: blackTime };
  updateTimers();
}

function handleTimeUpdate(data) {
  // Обновление времени от сервера (каждую секунду)
  if (data.white_time !== undefined) {
    whiteTime = data.white_time / 1000; // конвертируем из миллисекунд
  }
  if (data.black_time !== undefined) {
    blackTime = data.black_time / 1000;
  }
  lastServerTime = { white: whiteTime, black: blackTime };
  updateTimers();
}

function handleGameEnd(data) {
  isEnded = true;
  stopTimerTick();

  const resultText = data.result || 'Game Over';
  const reasonText = data.reason || '';

  alert(`${resultText}\n${reasonText}`);
  updateStatus(resultText);
}

function handleConnection(data) {
  console.log('Connection status:', data);
}

// ===========================
// ЛОГИКА ДОСКИ
// ===========================
function onDragStart(source, piece, position, orientation) {
  if (!amPlayer || isEnded) return false;
  if (game.game_over()) return false;

  const turn = game.turn();
  if ((turn === 'w' && myColor !== 'white') || (turn === 'b' && myColor !== 'black')) {
    return false;
  }

  if ((turn === 'w' && piece.search(/^b/) !== -1) || (turn === 'b' && piece.search(/^w/) !== -1)) {
    return false;
  }

  return true;
}

function onDrop(source, target) {
  // Проверяем промоцию пешки
  const piece = game.get(source);
  const isPromotion = piece && piece.type === 'p' &&
    ((piece.color === 'w' && target[1] === '8') ||
     (piece.color === 'b' && target[1] === '1'));

  let promotion = 'q'; // По умолчанию ферзь

  if (isPromotion) {
    // ✅ Автоматически выбираем ферзя (самая сильная фигура)
    // В будущем можно добавить красивое модальное окно
    promotion = 'q';
    console.log('Pawn promotion to Queen (auto)');
  }

  const move = game.move({
    from: source,
    to: target,
    promotion: promotion
  });

  if (move === null) return 'snapback';

  sendMove(source, target, promotion);
  updateStatus();

  return true;
}

function onSnapEnd() {
  board.position(game.fen());
}

function sendMove(from, to, promotion) {
  if (ws && ws.readyState === WebSocket.OPEN) {
    const fen = game.fen();
    const secretToken = authToken; // Используем токен для подписи

    // Создаем криптографическую подпись хода
    const payload = `${from}:${to}:${fen}:${secretToken}`;

    // Простой хеш (в production лучше использовать crypto.subtle)
    const proof = Array.from(payload)
      .reduce((hash, char) => ((hash << 5) - hash) + char.charCodeAt(0), 0)
      .toString(16);

    ws.send(JSON.stringify({
      type: 'move',
      from: from,
      to: to,
      promotion: promotion || 'q',
      fen: fen,
      proof: proof
    }));
  }
}

// ===========================
// UI ОБНОВЛЕНИЯ
// ===========================
function updateStatus(customText) {
  const statusEl = document.getElementById('status');

  if (customText) {
    statusEl.textContent = customText;
    return;
  }

  if (game.in_checkmate()) {
    statusEl.textContent = 'Checkmate!';
  } else if (game.in_draw()) {
    statusEl.textContent = 'Draw!';
  } else if (game.in_stalemate()) {
    statusEl.textContent = 'Stalemate!';
  } else if (game.in_check()) {
    statusEl.textContent = 'Check!';
  } else {
    const turn = game.turn() === 'w' ? 'White' : 'Black';
    statusEl.textContent = `${turn} to move`;
  }

  // Подсвечиваем панель активного игрока
  const panelWhite = document.querySelector('.panel:first-of-type');
  const panelBlack = document.querySelector('.panel:nth-of-type(2)');

  if (panelWhite && panelBlack) {
    if (game.turn() === 'w') {
      panelWhite.classList.add('active-turn');
      panelBlack.classList.remove('active-turn');
    } else {
      panelBlack.classList.add('active-turn');
      panelWhite.classList.remove('active-turn');
    }
  }
}

function updateTimers() {
  const whiteEl = document.getElementById('clock_w');
  const blackEl = document.getElementById('clock_b');

  if (whiteEl) whiteEl.textContent = formatTime(whiteTime);
  if (blackEl) blackEl.textContent = formatTime(blackTime);
}

function formatTime(seconds) {
  const mins = Math.floor(seconds / 60);
  const secs = Math.floor(seconds % 60);
  return `${mins}:${secs.toString().padStart(2, '0')}`;
}

function startTimerTick() {
  if (timerInterval) clearInterval(timerInterval);

  timerInterval = setInterval(() => {
    if (isEnded) {
      stopTimerTick();
      return;
    }

    const turn = game.turn();
    if (turn === 'w') {
      whiteTime = Math.max(0, whiteTime - 0.1);
    } else {
      blackTime = Math.max(0, blackTime - 0.1);
    }

    updateTimers();

    if (whiteTime <= 0 || blackTime <= 0) {
      stopTimerTick();
    }
  }, 100);
}

function stopTimerTick() {
  if (timerInterval) {
    clearInterval(timerInterval);
    timerInterval = null;
  }
}

function updateMoveHistory(history) {
  const historyEl = document.getElementById('move-history');
  if (!historyEl) {
    console.warn('[Move History] Element not found, skipping update');
    return;
  }

  if (!Array.isArray(history)) {
    console.error('[Move History] Invalid history format:', history);
    return;
  }

  const currentHTML = historyEl.innerHTML;
  let newHTML = '';

  for (let i = 0; i < history.length; i += 2) {
    const moveNum = Math.floor(i / 2) + 1;
    const whiteMove = history[i] || '';
    const blackMove = history[i + 1] || '';

    newHTML += `<div class="move-row"><span>${moveNum}.</span> <span>${whiteMove}</span> <span>${blackMove}</span></div>`;
  }

  if (currentHTML !== newHTML) {
    historyEl.innerHTML = newHTML;
    historyEl.scrollTop = historyEl.scrollHeight;
  }
}

// ===========================
// КНОПКИ УПРАВЛЕНИЯ
// ===========================

// Кнопка Сдаться
document.getElementById('resignBtn')?.addEventListener('click', () => {
  if (isEnded) return;
  if (!amPlayer) return;

  const modal = document.getElementById('resignModal');
  if (modal) {
    modal.style.display = 'flex';
  } else {
    // Fallback если модалка не найдена
    if (confirm('Вы уверены что хотите сдаться?')) {
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: 'resign' }));
      }
    }
  }
});

// Подтверждение сдачи
document.getElementById('resignConfirmBtn')?.addEventListener('click', () => {
  const modal = document.getElementById('resignModal');
  if (modal) modal.style.display = 'none';
  
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify({ type: 'resign' }));
  }
});

// Отмена сдачи
document.getElementById('resignCancelBtn')?.addEventListener('click', () => {
  const modal = document.getElementById('resignModal');
  if (modal) modal.style.display = 'none';
});

// Кнопка Ничья
document.getElementById('drawBtn')?.addEventListener('click', () => {
  if (isEnded) return;
  if (!amPlayer) return;

  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify({ type: 'draw_offer' }));
  }
});

// Обработка предложения ничьей (показываем модалку)
function handleDrawOffer(data) {
  const modal = document.getElementById('drawModal');
  if (modal) {
    modal.style.display = 'flex';
  } else {
    // Fallback если модалка не найдена
    if (confirm('Соперник предлагает ничью. Принять?')) {
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: 'draw_accept' }));
      }
    } else {
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: 'draw_decline' }));
      }
    }
  }
}

// Принятие ничьей
document.getElementById('drawAcceptBtn')?.addEventListener('click', () => {
  const modal = document.getElementById('drawModal');
  if (modal) modal.style.display = 'none';
  
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.dumps({ type: 'draw_accept' }));
  }
});

// Отклонение ничьей
document.getElementById('drawDeclineBtn')?.addEventListener('click', () => {
  const modal = document.getElementById('drawModal');
  if (modal) modal.style.display = 'none';
  
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify({ type: 'draw_decline' }));
  }
});

// ===========================
// ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
// ===========================
function enableButtons() {
  const resignBtn = document.getElementById('resignBtn');
  const drawBtn = document.getElementById('drawBtn');
  if (resignBtn) resignBtn.removeAttribute('disabled');
  if (drawBtn) drawBtn.removeAttribute('disabled');
}

// ===========================
// ЗАПУСК
// ===========================
console.log('Chess app loaded');