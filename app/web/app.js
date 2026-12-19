const urlParams = new URLSearchParams(location.search);
const matchId = urlParams.get('mid');
const authToken = urlParams.get('token') || '';

// Данные для переподключения хранятся отдельно для каждой партии:
// {uid, rt}, где rt — подпись сервера. Без неё сервер не пустит игрока по uid.
const RECONNECT_KEY = `chess_rt_${matchId}`;
function loadReconnectData() {
  try {
    const data = JSON.parse(localStorage.getItem(RECONNECT_KEY) || 'null');
    if (data && data.uid && data.rt) return data;
  } catch (e) {}
  return null;
}
localStorage.removeItem('chess_uid'); // старый небезопасный ключ

// Генерация fingerprint браузера
function generateFingerprint() {
  const canvas = document.createElement('canvas');
  const ctx = canvas.getContext('2d');
  ctx.textBaseline = 'top';
  ctx.font = '14px Arial';
  ctx.fillText('fingerprint', 2, 2);
  const canvasData = canvas.toDataURL();

  const fp = {
    userAgent: navigator.userAgent,
    language: navigator.language,
    colorDepth: screen.colorDepth,
    pixelRatio: window.devicePixelRatio,
    timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
    canvas: canvasData.substring(0, 50),
    platform: navigator.platform,
    hardwareConcurrency: navigator.hardwareConcurrency
  };

  return btoa(JSON.stringify(fp)).substring(0, 64);
}

const browserFingerprint = generateFingerprint(); 

// --- 🖱️ БЛОК (ОТСЛЕЖИВАНИЕ ДВИЖЕНИЯ МЫШИ) 🖱️ ---
const mouseMovements = [];
let lastMouseX = 0;
let lastMouseY = 0;
let lastMouseTime = 0;
let mouseTrackingActive = false;

function startMouseTracking() {
  if (mouseTrackingActive) return;
  mouseTrackingActive = true;
  console.log('[Mouse Tracking] Started');
}

function stopMouseTracking() {
  mouseTrackingActive = false;
  console.log('[Mouse Tracking] Stopped');
}

document.addEventListener('mousemove', (e) => {
  if (!mouseTrackingActive || !amPlayer || isEnded) return;

  const now = Date.now();
  const deltaX = e.clientX - lastMouseX;
  const deltaY = e.clientY - lastMouseY;
  const deltaTime = now - lastMouseTime;

  // Игнорируем первое движение или слишком частые обновления (<16ms)
  if (lastMouseTime > 0 && deltaTime > 16) {
    const distance = Math.sqrt(deltaX * deltaX + deltaY * deltaY);
    const speed = distance / (deltaTime / 1000); // пикселей/сек

    mouseMovements.push({
      x: e.clientX,
      y: e.clientY,
      time: now,
      speed: speed,
      distance: distance,
      deltaTime: deltaTime
    });

    // Ограничиваем размер массива (храним последние 500 движений)
    if (mouseMovements.length > 500) {
      mouseMovements.shift();
    }
  }

  lastMouseX = e.clientX;
  lastMouseY = e.clientY;
  lastMouseTime = now;
});

function analyzeMouseMovements() {
  if (mouseMovements.length < 10) {
    return null; // Недостаточно данных
  }

  let totalSpeed = 0;
  let totalDistance = 0;
  let teleportCount = 0;
  let totalAngleDeviation = 0;
  let totalPauseTime = 0;
  let microMovements = 0;

  for (let i = 0; i < mouseMovements.length; i++) {
    const move = mouseMovements[i];
    totalSpeed += move.speed;
    totalDistance += move.distance;

    // Детекция телепортации (мгновенный прыжок >200px)
    if (move.distance > 200 && move.deltaTime < 50) {
      teleportCount++;
    }

    // Детекция пауз (>500ms между движениями)
    if (move.deltaTime > 500) {
      totalPauseTime += move.deltaTime;
    }

    // Детекция микродрожания (маленькие движения <5px)
    if (move.distance < 5 && move.distance > 0.5) {
      microMovements++;
    }

    // Анализ прямолинейности (сравнение с предыдущим направлением)
    if (i > 0) {
      const prev = mouseMovements[i - 1];
      const dx1 = move.x - prev.x;
      const dy1 = move.y - prev.y;

      if (i > 1) {
        const prev2 = mouseMovements[i - 2];
        const dx2 = prev.x - prev2.x;
        const dy2 = prev.y - prev2.y;

        // Угол между векторами
        const dot = dx1 * dx2 + dy1 * dy2;
        const len1 = Math.sqrt(dx1 * dx1 + dy1 * dy1);
        const len2 = Math.sqrt(dx2 * dx2 + dy2 * dy2);

        if (len1 > 0 && len2 > 0) {
          const angle = Math.acos(Math.max(-1, Math.min(1, dot / (len1 * len2))));
          totalAngleDeviation += angle;
        }
      }
    }
  }

  const avgSpeed = totalSpeed / mouseMovements.length;
  const avgAngleDeviation = totalAngleDeviation / Math.max(1, mouseMovements.length - 2);
  const linearityScore = 1 - Math.min(1, avgAngleDeviation / Math.PI); // 0-1, где 1 = очень прямо
  const microJitterScore = microMovements / mouseMovements.length; // 0-1
  const avgPauseDuration = totalPauseTime / Math.max(1, mouseMovements.length);

  return {
    total_movements: mouseMovements.length,
    avg_speed: Math.round(avgSpeed * 10) / 10,
    linearity_score: Math.round(linearityScore * 1000) / 1000,
    teleport_count: teleportCount,
    micro_jitter_score: Math.round(microJitterScore * 1000) / 1000,
    avg_pause_duration: Math.round(avgPauseDuration)
  };
}

function sendMouseTelemetry() {
  if (!ws || ws.readyState !== WebSocket.OPEN || !amPlayer) return;

  const stats = analyzeMouseMovements();
  if (stats) {
    console.log('[Mouse Telemetry] Sending stats:', stats);
    ws.send(JSON.stringify({
      type: 'telemetry',
      event: 'mouse_stats',
      data: stats
    }));
  }
}
// --- 🖱️ КОНЕЦ БЛОКА 🖱️ ---

if (!matchId) {
  document.getElementById('status').textContent = 'Ошибка: не указан ID партии';
}
const isPlayerSession = !!(authToken || loadReconnectData());

// --- CLOUDFLARE TURNSTILE КАПЧА ---
const TURNSTILE_SITE_KEY = '0x4AAAAAAB_eJ7jk8gnqGJFM';
let captchaPassed = false;
let turnstileToken = null;
let turnstileWidgetId = null;

function showCaptcha() {
  document.getElementById('captchaModal').style.display = 'flex';

  // Рендерим Turnstile виджет (если ещё не отрендерен)
  if (!turnstileWidgetId && window.turnstile) {
    turnstileWidgetId = turnstile.render('#turnstile-widget', {
      sitekey: TURNSTILE_SITE_KEY,
      theme: 'auto',
      callback: function(token) {
        turnstileToken = token;
        document.getElementById('captchaSubmitBtn').disabled = false;
        console.log('[Turnstile] Token received');
      },
      'error-callback': function() {
        console.error('[Turnstile] Error occurred');
        document.getElementById('captchaError').textContent = 'Ошибка загрузки капчи. Обновите страницу.';
        document.getElementById('captchaError').style.display = 'block';
      },
      'expired-callback': function() {
        console.warn('[Turnstile] Token expired');
        turnstileToken = null;
        document.getElementById('captchaSubmitBtn').disabled = true;
      }
    });
  }
}

async function verifyCaptcha() {
  if (!turnstileToken) {
    document.getElementById('captchaError').textContent = 'Пожалуйста, пройдите проверку';
    document.getElementById('captchaError').style.display = 'block';
    return;
  }

  try {
    document.getElementById('captchaSubmitBtn').disabled = true;
    document.getElementById('captchaSubmitBtn').textContent = '⏳ Проверка...';

    const response = await fetch('/api/verify_turnstile', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json'
      },
      body: JSON.stringify({
        token: turnstileToken,
        mid: matchId,
        authToken: authToken
      })
    });

    const result = await response.json();

    if (result.success) {
      captchaPassed = true;
      document.getElementById('captchaModal').style.display = 'none';
      connect();
    } else {
      throw new Error(result.error || 'Verification failed');
    }
  } catch (e) {
    console.error('[Turnstile] Verification error:', e);
    document.getElementById('captchaError').textContent = 'Ошибка проверки. Попробуйте снова.';
    document.getElementById('captchaError').style.display = 'block';
    document.getElementById('captchaSubmitBtn').disabled = false;
    document.getElementById('captchaSubmitBtn').textContent = '✅ Подключиться';

    // Сбрасываем виджет для новой попытки
    if (window.turnstile && turnstileWidgetId !== null) {
      turnstile.reset(turnstileWidgetId);
      turnstileToken = null;
    }
  }
}

document.getElementById('captchaSubmitBtn').addEventListener('click', verifyCaptcha);


const game = new Chess();
let board = null;
let ws = null;
let isEnded = false;
let myColor = null;
let amPlayer = false;
let gameToken = null;
let isGameLive = false;
let turnStartTime = 0;
let clockWhiteEl = null;
let clockBlackEl = null;
let opponentId = null;
let myUserId = null;
let disconnectStatusEl = null;
let disconnectInterval = null;
let lowTimeWarned = false;   // сигнал «осталось 10 секунд» уже прозвучал

/* Подгон размера доски. На телефоне доска идёт от края до края без рамки; если не хватает высоты,
   сначала ужимаем панели (класс compact) и только потом саму доску. */
function fitBoard() {
  const app = document.querySelector('.app');
  const el = document.getElementById('board');
  const phone = window.matchMedia('(max-width: 600px)').matches;
  const frame = phone ? 0 : 16;   // рамка вокруг доски (padding в style.css)
  const maxW = phone ? window.innerWidth : Math.min(Math.floor(window.innerWidth * 0.92), 880);

  const freeHeight = () => {
    const st = getComputedStyle(app);
    let used = (parseFloat(st.paddingTop) || 0) + (parseFloat(st.paddingBottom) || 0) + (parseFloat(st.rowGap) || 0) * 5;
    ['.g-top', '#panel_top', '.status-card', '#panel_bottom', '.controls'].forEach((q) => {
      used += document.querySelector(q)?.offsetHeight || 0;
    });
    return Math.floor(window.innerHeight - used - frame - (phone ? 0 : 6));
  };
  app.classList.remove('compact');
  let freeH = freeHeight();
  if (phone && freeH < maxW) { app.classList.add('compact'); freeH = freeHeight(); }

  // Клетка — целое число пикселей; chessboard.js отнимает 1px от ширины, поэтому добавляем его
  const size = Math.floor(Math.max(120, Math.min(freeH, maxW)) / 8) * 8;
  // На широком экране панели игроков и кнопки тянутся по ширине доски
  app.style.maxWidth = Math.max(560, size + 40) + 'px';
  el.style.width = (size + 1) + 'px';
  if (board) board.resize();
}

async function sha256(message) {
  const msgBuffer = new TextEncoder().encode(message);
  const hashBuffer = await crypto.subtle.digest('SHA-256', msgBuffer);
  const hashArray = Array.from(new Uint8Array(hashBuffer));
  const hashHex = hashArray.map(b => b.toString(16).padStart(2, '0')).join('');
  return hashHex;
}

function formatTime(ms) {
  if (ms < 0) ms = 0;
  const totalSeconds = Math.floor(ms / 1000);
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  return `${String(minutes).padStart(2, '0')}:${String(seconds).padStart(2, '0')}`;
}

function updatePlayerNames(whitePlayer, blackPlayer) {
  const elWhite = document.getElementById('player_w');
  const elBlack = document.getElementById('player_b');
  const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const mark = (p) => p.badge === 'verified' ? '<span class="vb blue" title="Подтверждён">✔</span>'
    : p.badge === 'admin' ? '<span class="vb gold" title="Золотая галочка">✔</span>' : '';
  // уровень 1–10 как на FACEIT: кольцо цвета уровня; во время калибровки — «?» и без рейтинга
  const LV_MAX = [500, 750, 900, 1050, 1200, 1350, 1530, 1750, 2000, Infinity];
  const ring = (p) => {
    const r = 7.2, c = 2 * Math.PI * r;
    if (p.cal != null) return `<span class="lv" title="Калибровка ${p.cal}/10"><svg viewBox="0 0 18 18" width="18" height="18"><circle cx="9" cy="9" r="${r}" class="trk"/><text x="9" y="12.2">?</text></svg></span>`;
    const l = p.level || (p.rating != null && String(p.name).indexOf('🤖') < 0 ? LV_MAX.findIndex((m) => p.rating <= m) + 1 : 0);
    if (!l) return '';
    const col = l === 1 ? '#EEEEEE' : l <= 3 ? '#1CE400' : l <= 7 ? '#FFC800' : l <= 9 ? '#FF6309' : '#FE1F00';
    return `<span class="lv" title="${l} уровень"><svg viewBox="0 0 18 18" width="18" height="18"><circle cx="9" cy="9" r="${r}" class="trk"/>` +
      `<circle cx="9" cy="9" r="${r}" fill="none" stroke="${col}" stroke-width="2.2" stroke-dasharray="${(c * (0.12 + (l - 1) * 0.085)).toFixed(2)} ${c.toFixed(2)}" transform="rotate(130 9 9)" stroke-linecap="round"/>` +
      `<text x="9" y="12.2" style="fill:${col}">${l}</text></svg></span>`;
  };
  const line = (p) => `${esc(p.name)}${mark(p)}${ring(p)} <span class="elo">${p.cal != null ? 'калибровка' : p.rating}</span>`;
  if (elWhite && whitePlayer) elWhite.innerHTML = line(whitePlayer);
  if (elBlack && blackPlayer) elBlack.innerHTML = line(blackPlayer);
  setTimeout(fitBoard, 0);
}

function clearDisconnectTimer() {
  if (disconnectInterval) {
    clearInterval(disconnectInterval);
    disconnectInterval = null;
  }
  if (disconnectStatusEl) {
    disconnectStatusEl.style.display = 'none';
    disconnectStatusEl.textContent = '';
  }
}

function onDragStart (src, piece) {
  if (!isGameLive || isEnded) return false;
  if (!amPlayer) return false;
  if (game.game_over()) return false;
  if (game.turn() !== myColor) return false;
  if ((myColor === 'w' && /^b/.test(piece)) || (myColor === 'b' && /^w/.test(piece))) return false;
  return true;
}

function onDrop (src, dst) {
  if (isEnded) return 'snapback';
  const fenBefore = game.fen();
  const move = game.move({from: src, to: dst, promotion: 'q'});
  if (move === null) return 'snapback';
  // Превращение пешки: при выключенном «Автоферзе» спрашиваем фигуру (game-shell.js)
  if (move.promotion && window.GameShell && !window.GameShell.prefs.autoQueen) {
    game.undo();
    window.GameShell.askPromotion(myColor, (piece) => {
      const m = game.move({from: src, to: dst, promotion: piece});
      if (!m) { board.position(game.fen()); return; }
      board.position(game.fen());
      sendMove(src, dst, m.promotion || '');
      updateStatus();
      if (window.ChessSound) window.ChessSound.forMove(fenBefore, game.fen(), game.in_check());
      window.GameShell.haptic('light');
    }, () => board.position(game.fen()));
    return 'snapback';
  }
  // move.promotion есть только при превращении пешки
  sendMove(src, dst, move.promotion || '');
  updateStatus();
  if (window.ChessSound) window.ChessSound.forMove(fenBefore, game.fen(), game.in_check());
  if (window.GameShell) window.GameShell.haptic('light');
}

function onSnapEnd () { board.position(game.fen()); }

function updateStatus () {
  if (!isGameLive) {
    document.getElementById('status').textContent = '⌛️ Ожидаем соперника...';
    return;
  }
  let s = game.turn() === 'w' ? 'Белые ходят' : 'Чёрные ходят';
  if (game.in_checkmate()) s = 'Мат!';
  else if (game.in_draw()) s = 'Ничья';
  else if (game.in_check()) s += ', шах!';
  if (!amPlayer) s += ' • режим наблюдателя';
  document.getElementById('status').textContent = s;

  if (amPlayer && ((game.turn() === 'w' && myColor === 'w') || (game.turn() === 'b' && myColor === 'b'))) {
    turnStartTime = Date.now();
  }
}

const config = {
  draggable: true,
  position: 'start',
  pieceTheme: '/web/static/img/{piece}.svg',
  onDragStart, onDrop, onSnapEnd
};

function connect() {
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  let wsUrl = `${proto}//${location.host}/ws/${matchId}`;

  const queryParams = [];

  const reconnectData = loadReconnectData();

  // 1. Есть подписанные данные переподключения для этой партии
  if (reconnectData && !authToken) {
      queryParams.push(`stored_uid=${encodeURIComponent(reconnectData.uid)}`);
      queryParams.push(`rt=${encodeURIComponent(reconnectData.rt)}`);
      console.log('[Connect] Reconnecting with signed reconnect token');
  }
  // 2. Если есть новый токен - используем токен (первый вход)
  else if (authToken) {
      queryParams.push(`token=${authToken}`);
      console.log('[Connect] First connection with token');

      // ✅ Очищаем токен из URL после первого использования
      const url = new URL(window.location);
      url.searchParams.delete('token');
      window.history.replaceState({}, '', url);
  }
  // 3. Отправляем fingerprint браузера
  if (browserFingerprint) {
      queryParams.push(`fp=${encodeURIComponent(browserFingerprint)}`);
  }

  if (queryParams.length > 0) {
      wsUrl += `?${queryParams.join('&')}`;
  }

  ws = new WebSocket(wsUrl);

  ws.onopen = () => { console.log("WebSocket connected."); };

  ws.onmessage = e => {
    let msg = JSON.parse(e.data);
    // Сервер шлёт «ended» дважды: сначала с выигрышем и балансом, затем короткое.
    // Короткое не должно затирать первое — иначе игрок не видит, сколько выиграл.
    if (msg.type === 'ended') {
      if (isEnded && window.__endMsg && msg.payout === undefined && msg.new_balance === undefined) {
        msg = Object.assign({}, window.__endMsg);
      }
      window.__endMsg = msg;
    }

    if (msg.type === 'game_start' || msg.type === 'game_resume') {
      console.log('[WS] Получен game_start/resume, игра начинается!');
      if (msg.type === 'game_start' && !isGameLive && !isEnded && window.ChessSound) window.ChessSound.play('start');
      isGameLive = true;
      startMouseTracking();
      clearDisconnectTimer();

      if (msg.white_player && msg.black_player) {
        updatePlayerNames(msg.white_player, msg.black_player);
      }

      if (msg.white_time != null && msg.black_time != null) {
        if (!clockWhiteEl) {
          clockWhiteEl = document.getElementById('clock_w');
          clockBlackEl = document.getElementById('clock_b');
        }
        clockWhiteEl.textContent = formatTime(msg.white_time);
        clockBlackEl.textContent = formatTime(msg.black_time);
      }

      // ✅ ВКЛЮЧАЕМ КНОПКИ для активных игроков
      if (amPlayer && !isEnded) {
        document.getElementById('resignBtn').disabled = false;
        document.getElementById('drawBtn').disabled = false;
      }

      updateStatus();
      setTimeout(fitBoard, 0);
      return;
    }

    if (msg.type === 'snapshot') {
      gameToken = msg.token;
      const m = msg.match;
      isEnded = !!m.ended;
      const isBotGame = msg.match.is_bot_game || false;
      document.getElementById('match-info').textContent = `ID: ${m.id}`;

      myColor = (msg.my_color === 'b' || msg.my_color === 'w') ? msg.my_color : null;
      amPlayer = !!myColor;

      // Сохраняем ID игроков для реванша
      myUserId = msg.uid_for_storage;
      if (msg.white_player && msg.black_player) {
        opponentId = (myColor === 'w') ? msg.black_player.id : msg.white_player.id;
      }

      // ❗️ ИСПРАВЛЕНИЕ: Активируем кнопки (для бота скрываем ничью и реванш)
      const resignBtn = document.getElementById('resignBtn');
      const drawBtn = document.getElementById('drawBtn');
      const rematchBtn = document.getElementById('rematchBtn');

      resignBtn.disabled = !amPlayer || isEnded;

      // Для игры с ботом ВСЕГДА скрываем кнопку ничьи и реванша
      if (isBotGame) {
        drawBtn.style.display = 'none';
        rematchBtn.style.display = 'none';
        rematchBtn.disabled = true;
      } else {
        drawBtn.style.display = 'inline-block';
        drawBtn.disabled = !amPlayer || isEnded;
        // Кнопка реванша будет показана только после завершения игры (и только для игр НЕ с ботом)
        rematchBtn.style.display = 'none';
        if (isEnded) {
          rematchBtn.style.display = 'inline-block';
          rematchBtn.disabled = false;
        }
      }

      console.log('[Snapshot] Bot game:', isBotGame, 'Draw button visible:', drawBtn.style.display, 'Rematch button visible:', rematchBtn.style.display);

      // ❗️ ИСПРАВЛЕНИЕ: Сохранение UID для переподключения (НЕ удаляем при isEnded)
      if (msg.uid_for_storage && msg.reconnect_token) {
          localStorage.setItem(RECONNECT_KEY, JSON.stringify({
            uid: msg.uid_for_storage, rt: msg.reconnect_token
          }));
          console.log('[Auth] Saved reconnect data for match', matchId);
      }

      if (myColor === 'b') { board.orientation('black'); }
      else { board.orientation('white'); }

      document.getElementById('top_side_note').textContent = '';
      document.getElementById('bottom_side_note').textContent = '';

      if (m.white_time !== undefined && m.black_time !== undefined) {
        if (!clockWhiteEl) {
          clockWhiteEl = document.getElementById('clock_w');
          clockBlackEl = document.getElementById('clock_b');
        }

        // Устанавливаем время из сервера
        clockWhiteEl.textContent = formatTime(m.white_time);
        clockBlackEl.textContent = formatTime(m.black_time);
      }

      if (m.fen && m.fen !== 'startpos') game.load(m.fen);
      if (msg.white_player && msg.black_player) updatePlayerNames(msg.white_player, msg.black_player);

      board.position(game.fen());
      updateStatus();

      if (isEnded) {
        document.querySelectorAll('.controls button').forEach(b => b.disabled = true);
        document.getElementById('status').textContent = 'Игра завершена';
        document.getElementById('match-info').textContent = 'Игра завершена';
        // Кнопка реванша для бота уже скрыта выше, здесь дополнительно проверяем
        const rematchBtn = document.getElementById('rematchBtn');
        if (rematchBtn && !isBotGame) {
          rematchBtn.style.display = 'inline-block';
          rematchBtn.disabled = false;
        }
      }
      setTimeout(fitBoard, 0);
      return;
    }

    if (msg.type === 'move') {
      const before = game.fen();
      if (msg.fen && msg.fen !== 'startpos') game.load(msg.fen);
      board.position(game.fen());
      updateStatus();
      // Звук и вибрация на ход соперника (свой ход уже отработал в onDrop — позиция та же)
      if (window.ChessSound && before !== game.fen()) window.ChessSound.forMove(before, game.fen(), game.in_check());
      if (window.GameShell && before !== game.fen() && amPlayer && game.turn() === myColor) {
        window.GameShell.haptic(game.in_check() ? 'warning' : 'soft');
      }
      return;
    }

    if (msg.type === 'time_update') {
      if (!clockWhiteEl) {
        clockWhiteEl = document.getElementById('clock_w');
        clockBlackEl = document.getElementById('clock_b');
      }
      clockWhiteEl.textContent = formatTime(msg.white_time);
      clockBlackEl.textContent = formatTime(msg.black_time);

      // Мало времени: один сигнал, когда на своих часах осталось 10 секунд
      const mine = myColor === 'w' ? msg.white_time : msg.black_time;
      if (amPlayer && !isEnded && mine != null) {
        if (mine > 15000) lowTimeWarned = false;
        else if (mine <= 10000 && mine > 0 && msg.turn === myColor && !lowTimeWarned) {
          lowTimeWarned = true;
          if (window.ChessSound) window.ChessSound.play('low');
          if (window.GameShell) window.GameShell.haptic('warning');
        }
      }

      clockWhiteEl.classList.toggle('active', msg.turn === 'w');
      clockBlackEl.classList.toggle('active', msg.turn === 'b');
      return;
    }

    // Честная игра: вышел из игры во время своего хода в партии на деньги — предупреждаем один раз
    if (msg.type === 'fairplay_notice') {
      if (!document.getElementById('fpNotice')) {
        const n = document.createElement('div');
        n.id = 'fpNotice'; n.className = 'fp-notice'; n.setAttribute('role', 'alert');
        n.innerHTML = '<b>👁 Честная игра</b><span></span><button type="button" aria-label="Закрыть">Понятно</button>';
        n.querySelector('span').textContent = msg.text || '';
        n.querySelector('button').onclick = () => n.remove();
        document.body.appendChild(n);
        try { window.Telegram && Telegram.WebApp && Telegram.WebApp.HapticFeedback.notificationOccurred('warning'); } catch (e) {}
      }
      return;
    }

    if (msg.type === 'waiting_for_opponent') {
      isGameLive = false;
      document.getElementById('status').textContent = '⌛️ Ожидаем присоединения соперника...';
      return;
    }

    if (msg.type === 'opponent_disconnected') {
      isGameLive = false;
      clearDisconnectTimer();

      if (!disconnectStatusEl) disconnectStatusEl = document.getElementById('disconnect-status');
      disconnectStatusEl.style.display = 'block';

      let timeLeft = msg.timeout || 60;
      disconnectStatusEl.textContent = `Противник отключился. Ожидаем ${timeLeft} сек...`;
      disconnectInterval = setInterval(() => {
        timeLeft--;
        if (timeLeft <= 0) {
          clearInterval(disconnectInterval);
          disconnectInterval = null;
          if (disconnectStatusEl) disconnectStatusEl.textContent = 'Противник не вернулся.';
        } else {
          if (disconnectStatusEl) disconnectStatusEl.textContent = `Противник отключился. Ожидаем ${timeLeft} сек...`;
        }
      }, 1000);
      return;
    }

    if (msg.type === 'ended') {
      isEnded = true;
      isGameLive = false;
      stopMouseTracking();
      sendMouseTelemetry();
      clearDisconnectTimer();
      // ✅ НЕ удаляем UID при окончании игры - он нужен для переподключения 
      const reasonMap = {
        resign:'сдался', draw:'ничья', manual:'завершена', already:'уже завершена',
        timeout:'время вышло', abandoned:'покинул игру', game_over:'игра окончена',
        aborted:'отменена, ставки возвращены'
      };
      let pretty = reasonMap[msg.reason] || 'завершена';
      if (msg.detail === 'stake_calibration') pretty = 'отменена: на деньги можно играть после 10 калибровочных партий';
      if (msg.detail === 'stake_level_gap') pretty = 'отменена: на деньги — только с соперником близкого рейтинга';

      // Формируем текст результата с выигрышем/проигрышем
      let resultText = `Игра окончена: ${pretty}`;
      if (msg.payout !== undefined && msg.payout !== 0) {
        if (msg.payout > 0) {
          resultText += `\n💰 Выигрыш: +$${(msg.payout / 100).toFixed(2)}`;
          if (msg.payout_held) resultText += ' — на проверке, придёт на баланс через пару минут';
        } else {
          resultText += `\n💸 Проигрыш: $${(Math.abs(msg.payout) / 100).toFixed(2)}`;
        }
      }
      if (msg.new_balance !== undefined) {
        resultText += `\n💼 Баланс: $${(msg.new_balance / 100).toFixed(2)}`;
      }
      if (msg.elo_delta !== undefined && msg.elo_delta !== null && !msg.is_bot_game) {
        resultText += `\n📈 Рейтинг: ${msg.elo_delta > 0 ? '+' : ''}${msg.elo_delta} ELO`;
        if (msg.elo_note) resultText += ` (${msg.elo_note})`;
      }

      document.getElementById('status').textContent = resultText;
      document.querySelectorAll('.controls button').forEach(b => b.disabled = true);
      if (clockWhiteEl && clockBlackEl) {
        clockWhiteEl.classList.remove('active');
        clockBlackEl.classList.remove('active');
      }
      document.getElementById('match-info').textContent = 'Игра завершена';

      // Показываем кнопку "Сыграть ещё" ТОЛЬКО для игр с людьми (не с ботом)
      const rematchBtn = document.getElementById('rematchBtn');
      if (rematchBtn) {
        if (msg.is_bot_game === true) {
          rematchBtn.style.display = 'none';
          rematchBtn.disabled = true;
        } else {
          rematchBtn.style.display = 'inline-block';
          rematchBtn.disabled = false;
        }
      }
      
      console.log('[Game Ended] Bot game:', msg.is_bot_game, 'Rematch button visible:', rematchBtn ? rematchBtn.style.display : 'N/A');
      if (window.GameShell) {
        window.GameShell.onEnded(msg, {
          myColor, amPlayer, game,
          whiteMs: clockWhiteEl ? clockWhiteEl.textContent : '', blackMs: clockBlackEl ? clockBlackEl.textContent : ''
        });
      }
      return;
    }

    if (msg.type === 'draw_offer') {
      if (!isEnded && amPlayer) {
        // Показываем красивое модальное окно
        const modal = document.getElementById('drawModal');
        modal.style.display = 'flex';
      }
      return;
    }

    if (msg.type === 'draw_offer_sent') {
      // Визуальное подтверждение что предложение отправлено
      const statusEl = document.getElementById('status');
      statusEl.textContent = '🤝 Предложение ничьей отправлено сопернику...';
      return;
    }

    // Helper function to show status messages with temporary display
    const showStatus = (text, duration) => {
      const statusEl = document.getElementById('status');
      const originalText = statusEl.textContent;
      statusEl.textContent = text;
      setTimeout(() => {
        if (statusEl.textContent === text) { // Only reset if it hasn't changed
          statusEl.textContent = originalText;
        }
      }, duration);
    };

    if (msg.type === 'draw_declined') {
      console.log('[WS] Draw offer declined by opponent');
      showStatus('Соперник отклонил ничью', 3000);
      const drawBtn = document.getElementById('drawBtn');
      drawBtn.disabled = false;
      drawBtn.textContent = '🤝 Ничья';
      return;
    }

    if (msg.type === 'match_confirmed') {
      console.log('[Match Confirm] Игра подтверждена, переходим к новой игре');
      const redirectUrl = msg.redirect_url;
      if (redirectUrl) {
        showStatus('✅ Игра подтверждена! Переход к новой игре...', 2000);
        setTimeout(() => {
          window.location.href = redirectUrl;
        }, 2000);
      }
      return;
    }

    if (msg.type === 'bot_rematch_created') {
      console.log('[Bot Rematch] Новая игра с ботом создана');
      const gameLink = msg.game_link;
      if (gameLink) {
        document.getElementById('status').textContent = '✅ Новая игра создана! Переход...';
        setTimeout(() => {
          window.location.href = gameLink;
        }, 1000);
      }
    }

    // Реванш удален - игроки используют /new для новой игры
  };

  ws.onclose = () => {
    if (!isEnded) {
      if (!disconnectInterval && !isEnded) {
        document.getElementById('status').textContent = 'Соединение потеряно. Переподключение...';
      }
      // ❗️ ИСПРАВЛЕНИЕ: Вызываем connect() для переподключения
      setTimeout(connect, 1500); 
    }
  };
}

async function sendMove(src, dst, promotion = '') {
  if (!amPlayer) return;
  if (ws && ws.readyState === WebSocket.OPEN) {
    const moveDuration = Date.now() - turnStartTime;
    if (!gameToken) {
      console.error("Нет токена! Не могу отправить ход.");
      alert("Ошибка аутентификации. Перезагрузите страницу.");
      return;
    }
    const currentFen = game.fen();
    const payload = `${src}:${dst}:${currentFen}:${gameToken}`;
    const proof = await sha256(payload);

    ws.send(JSON.stringify({
      type: 'move',
      from: src, to: dst, promotion: promotion, fen: currentFen, proof: proof,
      pgn: game.pgn(), turn: game.turn(), duration_ms: moveDuration
    }));
  }
}

// Обработчик кнопки "Сдаться" - показываем красивое модальное окно
document.getElementById('resignBtn').addEventListener('click', () => {
  if (isEnded || !amPlayer) return;
  document.getElementById('resignModal').style.display = 'flex';
});

// Подтверждение сдачи
document.getElementById('resignConfirmBtn').addEventListener('click', () => {
  document.getElementById('resignModal').style.display = 'none';
  if (ws && ws.readyState === WebSocket.OPEN) {
    window.iResigned = true;
    ws.send(JSON.stringify({ type: 'resign' }));
  }
});

// Отмена сдачи
document.getElementById('resignCancelBtn').addEventListener('click', () => {
  document.getElementById('resignModal').style.display = 'none';
});
document.getElementById('drawBtn').addEventListener('click', () => {
  if (isEnded || !amPlayer) return;
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify({ type: 'draw_offer' }));

    // Визуальная обратная связь
    const drawBtn = document.getElementById('drawBtn');
    const originalText = drawBtn.textContent;
    drawBtn.textContent = '✅ Отправлено';
    drawBtn.disabled = true;

    // Обновляем статус
    const statusEl = document.getElementById('status');
    const drawOfferMessage = '🤝 Предложение ничьей отправлено сопернику...';
    statusEl.textContent = drawOfferMessage;

    // Возвращаем кнопку через 3 секунды (если статус не изменился)
    setTimeout(() => {
      if (!isEnded && amPlayer) {
        drawBtn.textContent = originalText;
        drawBtn.disabled = false;
        // Обновляем статус только если он всё ещё показывает наше сообщение
        if (statusEl.textContent === drawOfferMessage) {
          updateStatus();
        }
      }
    }, 3000);
  }
});

// Переменные для управления ставкой
let selectedStakeCents = 0;
let pendingRematchOffer = null;

// Обработчик кнопки "Сыграть ещё" - показываем окно выбора ставки
document.getElementById('rematchBtn').addEventListener('click', () => {
  if (!isEnded || !amPlayer) return;
  if (!ws || ws.readyState !== WebSocket.OPEN) {
    alert('Соединение потеряно. Обновите страницу.');
    return;
  }

  // Показываем модальное окно выбора ставки
  document.getElementById('rematchStakeModal').style.display = 'flex';
  selectedStakeCents = 0; // Сброс выбора
  document.querySelectorAll('.stake-btn').forEach(btn => btn.classList.remove('selected'));
  document.getElementById('customStakeInput').value = '';
});

// Обработчики кнопок выбора ставки
document.querySelectorAll('.stake-btn').forEach(btn => {
  btn.addEventListener('click', () => {
    // Убираем выделение со всех кнопок
    document.querySelectorAll('.stake-btn').forEach(b => b.classList.remove('selected'));

    // Выделяем выбранную кнопку
    btn.classList.add('selected');

    // Сохраняем выбранную ставку
    selectedStakeCents = parseInt(btn.dataset.stake);

    // Очищаем custom input
    document.getElementById('customStakeInput').value = '';
  });
});

// Обработчик custom input
document.getElementById('customStakeInput').addEventListener('input', (e) => {
  // Убираем выделение с кнопок
  document.querySelectorAll('.stake-btn').forEach(btn => btn.classList.remove('selected'));

  const value = parseFloat(e.target.value) || 0;
  selectedStakeCents = Math.round(value * 100);
});

// Подтверждение выбранной ставки
document.getElementById('confirmStakeBtn').addEventListener('click', () => {
  if (!ws || ws.readyState !== WebSocket.OPEN) {
    alert('Соединение потеряно. Обновите страницу.');
    return;
  }

  // Скрываем модальное окно
  document.getElementById('rematchStakeModal').style.display = 'none';

  // Отправляем предложение реванша с выбранной ставкой
  ws.send(JSON.stringify({
    type: 'rematch_request',
    token: gameToken,
    stake_cents: selectedStakeCents
  }));

  document.getElementById('status').textContent = `Предложение реванша отправлено (ставка: $${(selectedStakeCents/100).toFixed(2)})...`;
  document.getElementById('rematchBtn').disabled = true;
  document.getElementById('rematchBtn').textContent = 'Ожидаем ответа...';
});

// Отмена реванша
document.getElementById('cancelRematchBtn').addEventListener('click', () => {
  document.getElementById('rematchStakeModal').style.display = 'none';
});

// Обработчики модального окна подтверждения ставки от соперника
document.getElementById('acceptOpponentStakeBtn').addEventListener('click', () => {
  if (!ws || ws.readyState !== WebSocket.OPEN) return;
  if (!pendingRematchOffer) return;

  document.getElementById('rematchStakeConfirmModal').style.display = 'none';
  document.getElementById('status').textContent = 'Создаём игру...';

  ws.send(JSON.stringify({
    type: 'rematch_accept',
    token: gameToken,
    offer_id: pendingRematchOffer.offer_id
  }));
});

document.getElementById('counterOfferBtn').addEventListener('click', () => {
  // Закрываем окно подтверждения и открываем окно выбора ставки
  document.getElementById('rematchStakeConfirmModal').style.display = 'none';
  document.getElementById('rematchStakeModal').style.display = 'flex';

  selectedStakeCents = 0;
  document.querySelectorAll('.stake-btn').forEach(btn => btn.classList.remove('selected'));
  document.getElementById('customStakeInput').value = '';
});

document.getElementById('declineRematchBtn').addEventListener('click', () => {
  if (!ws || ws.readyState !== WebSocket.OPEN) return;

  document.getElementById('rematchStakeConfirmModal').style.display = 'none';
  pendingRematchOffer = null;

  ws.send(JSON.stringify({
    type: 'rematch_decline',
    token: gameToken
  }));
});

// Обработчики для модального окна предложения ничьи
document.getElementById('drawAcceptBtn').addEventListener('click', () => {
  const modal = document.getElementById('drawModal');
  modal.style.display = 'none';

  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify({type: 'draw_accept'}));
  }
});

document.getElementById('drawDeclineBtn').addEventListener('click', () => {
  const modal = document.getElementById('drawModal');
  modal.style.display = 'none';

  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify({type: 'draw_decline'}));
  }
});

board = Chessboard('board', config);
clockWhiteEl = document.getElementById('clock_w');
clockBlackEl = document.getElementById('clock_b');
disconnectStatusEl = document.getElementById('disconnect-status');

if (matchId) {
  document.getElementById('status').textContent = '⌛️ Ожидаем соперника...';
  // Капча отключена - подключаемся сразу
  connect();
}

window.addEventListener('resize', fitBoard);
window.addEventListener('orientationchange', fitBoard);
// Строка статуса стала выше или ниже («Соперник отключился») — кнопки не должны уезжать за экран
if (window.ResizeObserver) new ResizeObserver(() => requestAnimationFrame(fitBoard)).observe(document.querySelector('.status-card'));
setTimeout(fitBoard, 0);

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