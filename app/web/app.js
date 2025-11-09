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

// ===========================
// CLOUDFLARE TURNSTILE
// ===========================
let captchaToken = null;
let turnstileSiteKey = null;
let turnstileWidgetId = null;
let captchaPassed = false;

// Вызывается когда Turnstile script загружен
window.onTurnstileLoad = function() {
  console.log('Turnstile library loaded');
  if (turnstileSiteKey) {
    initTurnstileWidget();
  }
};

function initTurnstileWidget() {
  if (!window.turnstile || !turnstileSiteKey) {
    console.error('Turnstile not ready');
    return;
  }

  try {
    turnstileWidgetId = window.turnstile.render('#turnstile-widget', {
      sitekey: turnstileSiteKey,
      callback: onTurnstileSuccess,
      'error-callback': onTurnstileError,
      'timeout-callback': onTurnstileTimeout,
      theme: 'light',
      size: 'normal',
      retry: 'auto',
      'retry-interval': 8000,
      appearance: 'always'
    });

    document.getElementById('captchaSubmitBtn').disabled = false;
    document.getElementById('captchaSubmitBtn').textContent = '⏳ Ожидание проверки...';
    console.log('Turnstile widget initialized:', turnstileWidgetId);
  } catch (err) {
    console.error('Turnstile render error:', err);
    document.getElementById('captchaError').textContent = 'Ошибка загрузки. Попробуйте обновить страницу или отключить блокировщики рекламы.';
    document.getElementById('captchaError').style.display = 'block';
  }
}

function onTurnstileSuccess(token) {
  console.log('Turnstile success, verifying...');
  captchaToken = token;
  document.getElementById('captchaSubmitBtn').disabled = false;
  document.getElementById('captchaSubmitBtn').textContent = '✅ Подключиться';
  document.getElementById('captchaSubmitBtn').onclick = () => verifyCaptcha(token);
  document.getElementById('captchaError').style.display = 'none';
}

function onTurnstileError(error) {
  console.error('Turnstile error:', error);
  let message = 'Ошибка проверки безопасности. ';

  if (String(error).includes('400020')) {
    message += 'Проблема с конфигурацией домена. Обновите страницу.';
  } else if (String(error).includes('600')) {
    message += 'Попробуйте: 1) Отключить VPN 2) Отключить блокировщики рекламы 3) Использовать другой браузер';
  } else {
    message += 'Обновите страницу или попробуйте позже.';
  }

  document.getElementById('captchaError').textContent = message;
  document.getElementById('captchaError').style.display = 'block';

  setTimeout(() => {
    if (window.turnstile && turnstileWidgetId !== null) {
      window.turnstile.reset(turnstileWidgetId);
    }
  }, 5000);
}

function onTurnstileTimeout() {
  console.warn('Turnstile timeout');
  document.getElementById('captchaError').textContent = 'Время вышло. Обновите страницу и попробуйте снова.';
  document.getElementById('captchaError').style.display = 'block';
}

async function verifyCaptcha(turnstileToken) {
  try {
    console.log('Verifying captcha...');
    document.getElementById('captchaSubmitBtn').disabled = true;
    document.getElementById('captchaSubmitBtn').textContent = '⏳ Проверка...';

    const response = await fetch('/api/verify_turnstile', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        token: turnstileToken,
        mid: matchId,
        authToken: authToken
      })
    });

    const result = await response.json();
    console.log('Captcha verification result:', result);

    if (result.success) {
      captchaPassed = true;
      document.getElementById('captchaModal').style.display = 'none';
      initWebSocket();
    } else {
      document.getElementById('captchaError').textContent = 'Ошибка проверки: ' + (result.error || 'Unknown error');
      document.getElementById('captchaError').style.display = 'block';
      document.getElementById('captchaSubmitBtn').disabled = false;
      document.getElementById('captchaSubmitBtn').textContent = '🔄 Попробовать снова';
    }
  } catch (err) {
    console.error('Captcha verification error:', err);
    document.getElementById('captchaError').textContent = 'Ошибка сети. Проверьте подключение.';
    document.getElementById('captchaError').style.display = 'block';
    document.getElementById('captchaSubmitBtn').disabled = false;
    document.getElementById('captchaSubmitBtn').textContent = '🔄 Попробовать снова';
  }
}

// Инициализация: проверяем нужна ли капча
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

    // ✅ ВРЕМЕННО: Пропускаем капчу на Replit dev-доменах
    const isReplitDev = location.hostname.includes('replit.dev');

    if (data.is_bot_game || isReplitDev) {
      // BOT игра ИЛИ Replit dev - сразу подключаемся
      console.log(isReplitDev ? 'Replit dev domain, skipping captcha' : 'Bot game detected, skipping captcha');
      captchaPassed = true;
      initWebSocket();
    } else {
      // Обычная игра - показываем капчу
      console.log('Human game, showing captcha');
      turnstileSiteKey = data.sitekey;
      document.getElementById('captchaModal').style.display = 'flex';

      // Если Turnstile уже загружен, инициализируем сразу
      if (window.turnstile) {
        initTurnstileWidget();
      }
      // Иначе дожидаемся onTurnstileLoad callback
    }
  } catch (err) {
    console.error('Init error:', err);
    alert('Ошибка загрузки игры. Попробуйте обновить страницу.');
  }
}

// Запускаем инициализацию
initApp();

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
    } catch (err) {
      console.error('Error parsing WS message:', err);
    }
  };

  ws.onerror = (err) => {
    console.error('WebSocket error:', err);
  };

  ws.onclose = (event) => {
    console.log('WebSocket closed', event.code, event.reason);

    // Если капча не пройдена, не переподключаемся автоматически
    if (!captchaPassed) {
      console.error('WebSocket closed before captcha verification');
      updateStatus('🔐 Требуется проверка безопасности. Обновите страницу.');
      return;
    }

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

  game = new Chess(fen === 'startpos' ? undefined : fen);

  const config = {
    draggable: amPlayer,
    position: fen === 'startpos' ? 'start' : fen,
    orientation: myColor === 'black' ? 'black' : 'white',
    pieceTheme: '/web/static/img/{piece}.png',
    onDragStart: onDragStart,
    onDrop: onDrop,
    onSnapEnd: onSnapEnd
  };

  // ✅ ИСПРАВЛЕНИЕ: Проверяем что Chessboard.js загружен
  if (typeof Chessboard === 'undefined') {
    console.error('Chessboard.js не загружен!');
    alert('Ошибка загрузки доски. Обновите страницу.');
    return;
  }

  board = Chessboard('board', config);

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
  console.log('Game resumed:', data);

  // ✅ КРИТИЧНО: НЕ меняем myColor - он УЖЕ установлен из snapshot!
  // amPlayer тоже уже известен
  console.log('Reconnect detected: keeping myColor=', myColor, 'amPlayer=', amPlayer);

  // ✅ КРИТИЧНО: Пересоздаем доску для reconnect!
  const fen = data.fen || 'rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1';
  
  if (typeof Chess !== 'undefined') {
    game = new Chess(fen === 'startpos' ? undefined : fen);
  }
  
  if (typeof Chessboard !== 'undefined' && board) {
    // Уничтожаем старую доску если существует
    if (typeof board.destroy === 'function') {
      board.destroy();
    }
    
    // Создаем новую доску с СОХРАНЕННЫМИ настройками (myColor и amPlayer не меняются!)
    const config = {
      draggable: amPlayer,
      position: fen === 'startpos' ? 'start' : fen,
      orientation: myColor === 'black' ? 'black' : 'white',
      pieceTheme: '/web/static/img/{piece}.png',
      onDragStart: onDragStart,
      onDrop: onDrop,
      onSnapEnd: onSnapEnd
    };
    
    board = Chessboard('board', config);
    console.log('Board recreated with draggable:', amPlayer, 'orientation:', myColor);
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

  // ✅ КРИТИЧНО: Включаем кнопки для игрока (amPlayer уже установлен из snapshot)
  if (amPlayer) {
    const resignBtn = document.getElementById('resignBtn');
    const drawBtn = document.getElementById('drawBtn');
    if (resignBtn) resignBtn.removeAttribute('disabled');
    if (drawBtn) drawBtn.removeAttribute('disabled');
    console.log('Buttons enabled for player');
  }

  updateTimers();
  startTimerTick();
  updateStatus('Игра возобновлена');
}

function handleDrawOffer(data) {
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
  if (!historyEl) return;

  // ✅ ИСПРАВЛЕНИЕ: Очищаем только если история изменилась
  const currentHTML = historyEl.innerHTML;
  let newHTML = '';

  if (!Array.isArray(history)) {
    console.error('[Move History] Invalid history format:', history);
    return;
  }

  for (let i = 0; i < history.length; i += 2) {
    const moveNum = Math.floor(i / 2) + 1;
    const whiteMove = history[i] || '';
    const blackMove = history[i + 1] || '';

    newHTML += `<div class="move-row"><span>${moveNum}.</span> <span>${whiteMove}</span> <span>${blackMove}</span></div>`;
  }

  // Обновляем только если контент изменился
  if (currentHTML !== newHTML) {
    historyEl.innerHTML = newHTML;
    historyEl.scrollTop = historyEl.scrollHeight;
  }
}

// ===========================
// КНОПКИ УПРАВЛЕНИЯ
// ===========================
document.getElementById('resignBtn')?.addEventListener('click', () => {
  if (isEnded) return;
  // Только игроки могут сдаться
  if (!amPlayer) return;

  if (confirm('Вы уверены что хотите сдаться?')) {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: 'resign' }));
    }
  }
});

document.getElementById('drawBtn')?.addEventListener('click', () => {
  if (isEnded) return;
  // Только игроки могут предложить ничью
  if (!amPlayer) return;

  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify({ type: 'draw_offer' }));
  }
});

// ===========================
// ЗАПУСК
// ===========================
console.log('Chess app loaded');