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

const urlParams = new URLSearchParams(location.search);
const matchId = urlParams.get('mid');
const authToken = urlParams.get('token') || '';

// ❗️ ИСПРАВЛЕНО: Читаем сохраненный UID для переподключения
const storedUserId = localStorage.getItem('chess_uid') || '';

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
  console.error('[Init] No match ID provided');
  document.getElementById('status').textContent = 'Ошибка: не указан ID партии';
} else {
  console.log('[Init] Match ID:', matchId);
  console.log('[Init] Auth token:', authToken ? 'present' : 'missing');
  console.log('[Init] Stored UID:', storedUserId ? 'present' : 'missing');
}
const isPlayerSession = !!(authToken || storedUserId);

// --- CLOUDFLARE TURNSTILE КАПЧА ---
const TURNSTILE_SITE_KEY = '0x4AAAAAAB_eJ7jk8gnqGJFM';
let captchaPassed = false;
let turnstileToken = null;
let turnstileWidgetId = null;
let turnstileRenderAttempts = 0;

function waitForTurnstile(callback, maxAttempts = 20) {
  if (window.turnstile && typeof window.turnstile.render === 'function') {
    console.log('[Turnstile] ✅ Library loaded successfully');
    callback();
  } else if (turnstileRenderAttempts < maxAttempts) {
    turnstileRenderAttempts++;
    console.log(`[Turnstile] ⏳ Waiting for library... (attempt ${turnstileRenderAttempts}/${maxAttempts})`);
    
    const script = document.querySelector('script[src*="turnstile"]');
    if (script) {
      console.log('[Turnstile] 📄 Script tag found, waiting for load...');
    } else {
      console.warn('[Turnstile] ⚠️ Script tag not found in DOM!');
    }
    
    setTimeout(() => waitForTurnstile(callback, maxAttempts), 500);
  } else {
    console.error('[Turnstile] ❌ Library failed to load after', maxAttempts, 'attempts');
    showCaptchaFallback();
  }
}

function showCaptchaFallback() {
  const errorEl = document.getElementById('captchaError');
  const submitBtn = document.getElementById('captchaSubmitBtn');
  const container = document.getElementById('turnstile-widget');
  
  container.innerHTML = '<p style="color: #ff9800; font-size: 14px;">⚠️ Cloudflare Turnstile не загрузилась.<br>Возможно, проблемы с сетью или она заблокирована.</p>';
  
  errorEl.innerHTML = '<b>Варианты:</b><br>1. Обновите страницу<br>2. Пропустите проверку (игра начнётся без капчи)';
  errorEl.style.display = 'block';
  errorEl.style.color = '#ffa726';
  
  submitBtn.textContent = '⏩ Пропустить и подключиться';
  submitBtn.disabled = false;
  submitBtn.onclick = () => {
    console.log('[Turnstile] User chose to skip captcha');
    captchaPassed = true;
    document.getElementById('captchaModal').style.display = 'none';
    connect();
  };
  
  // Добавляем кнопку обновления
  const refreshBtn = document.createElement('button');
  refreshBtn.className = 'btn-danger';
  refreshBtn.style.marginLeft = '10px';
  refreshBtn.textContent = '🔄 Обновить страницу';
  refreshBtn.onclick = () => window.location.reload();
  document.querySelector('.modal-buttons').appendChild(refreshBtn);
}

function showCaptcha() {
  console.log('[Turnstile] Opening captcha modal');
  const modal = document.getElementById('captchaModal');
  const errorEl = document.getElementById('captchaError');
  const submitBtn = document.getElementById('captchaSubmitBtn');
  
  modal.style.display = 'flex';
  errorEl.style.display = 'none';
  errorEl.textContent = '';
  submitBtn.disabled = true;
  submitBtn.textContent = '⏳ Загрузка...';

  // Если скрипт не загрузился, сразу показываем fallback
  if (window.turnstileFailed) {
    console.error('[Turnstile] Script failed to load, showing fallback');
    showCaptchaFallback();
    return;
  }

  // Ждём загрузки библиотеки Turnstile
  waitForTurnstile(() => {
    const container = document.getElementById('turnstile-widget');
    
    if (!container) {
      console.error('[Turnstile] ❌ Container not found!');
      errorEl.textContent = 'Ошибка: контейнер не найден. Обновите страницу.';
      errorEl.style.display = 'block';
      submitBtn.textContent = '🔄 Обновить';
      submitBtn.disabled = false;
      submitBtn.onclick = () => window.location.reload();
      return;
    }

    console.log('[Turnstile] 📦 Container found, preparing to render...');
    
    // Очищаем контейнер перед рендерингом
    container.innerHTML = '';
    
    // Сбрасываем предыдущий виджет если есть
    if (turnstileWidgetId !== null) {
      console.log('[Turnstile] 🔄 Resetting existing widget...');
      try {
        window.turnstile.remove(turnstileWidgetId);
      } catch (e) {
        console.warn('[Turnstile] ⚠️ Could not remove old widget:', e);
      }
      turnstileWidgetId = null;
    }
    
    // Рендерим виджет
    try {
      console.log('[Turnstile] 🎨 Rendering widget with sitekey:', TURNSTILE_SITE_KEY);
      
      turnstileWidgetId = window.turnstile.render(container, {
          sitekey: TURNSTILE_SITE_KEY,
          theme: 'dark',
          size: 'normal',
          callback: function(token) {
            console.log('[Turnstile] ✅ Token received, length:', token.length);
            turnstileToken = token;
            submitBtn.disabled = false;
            submitBtn.textContent = '✅ Подключиться';
            errorEl.style.display = 'none';
          },
          'error-callback': function(errorCode) {
            console.error('[Turnstile] ❌ Error occurred:', errorCode);
            errorEl.innerHTML = 'Ошибка проверки.<br><small>Можете пропустить и подключиться без капчи.</small>';
            errorEl.style.display = 'block';
            submitBtn.disabled = false;
            submitBtn.textContent = '⏩ Пропустить проверку';
            submitBtn.onclick = () => {
              captchaPassed = true;
              document.getElementById('captchaModal').style.display = 'none';
              connect();
            };
          },
          'expired-callback': function() {
            console.warn('[Turnstile] ⏱️ Token expired');
            turnstileToken = null;
            submitBtn.disabled = true;
            submitBtn.textContent = '⏳ Обновление...';
            errorEl.textContent = 'Токен истёк. Проверка обновляется...';
            errorEl.style.display = 'block';
            
            setTimeout(() => {
              if (window.turnstile && turnstileWidgetId !== null) {
                try {
                  window.turnstile.reset(turnstileWidgetId);
                  errorEl.style.display = 'none';
                  submitBtn.textContent = '⏳ Подтвердите проверку';
                } catch (e) {
                  console.error('[Turnstile] Reset failed:', e);
                  showCaptchaFallback();
                }
              }
            }, 1000);
          },
          'timeout-callback': function() {
            console.warn('[Turnstile] ⏱️ Timeout occurred');
            errorEl.innerHTML = 'Превышено время ожидания.<br><small>Можете пропустить проверку.</small>';
            errorEl.style.display = 'block';
            submitBtn.disabled = false;
            submitBtn.textContent = '⏩ Пропустить проверку';
            submitBtn.onclick = () => {
              captchaPassed = true;
              document.getElementById('captchaModal').style.display = 'none';
              connect();
            };
          }
        });
        
        if (turnstileWidgetId) {
          console.log('[Turnstile] ✅ Widget rendered successfully, ID:', turnstileWidgetId);
          submitBtn.textContent = '⏳ Подтвердите проверку';
        } else {
          throw new Error('Widget ID is null after render');
        }
        
      } catch (e) {
        console.error('[Turnstile] ❌ Render error:', e);
        showCaptchaFallback();
      }
    }
  });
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

/* Подгон размера доски */
function fitBoard() {
  const app = document.querySelector('.app');
  const hTop = document.getElementById('panel_top')?.offsetHeight || 0;
  const hStatus = document.querySelector('.status-card')?.offsetHeight || 0;
  const hBottom = document.getElementById('panel_bottom')?.offsetHeight || 0;
  const hControls = document.querySelector('.controls')?.offsetHeight || 0;
  const styles = getComputedStyle(app);
  const pad = (parseFloat(styles.paddingTop) || 0) + (parseFloat(styles.paddingBottom) || 0);
  const gap = 8 * 4;

  const freeH = Math.max(120, Math.floor(window.innerHeight - (hTop + hStatus + hBottom + hControls + pad + gap + 2)));
  const maxW = Math.floor(window.innerWidth * 0.92);
  const size = Math.min(freeH, maxW);

  const el = document.getElementById('board');
  el.style.width = size + 'px';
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
  if (elWhite && whitePlayer) elWhite.innerText = `${whitePlayer.name} (${whitePlayer.rating})`;
  if (elBlack && blackPlayer) elBlack.innerText = `${blackPlayer.name} (${blackPlayer.rating})`;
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
  const move = game.move({from: src, to: dst, promotion: 'q'});
  if (move === null) return 'snapback';
  sendMove(src, dst);
  updateStatus();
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
  pieceTheme: '/static/img/{piece}.png',
  onDragStart, onDrop, onSnapEnd
};

function connect() {
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  let wsUrl = `${proto}//${location.host}/ws/${matchId}`;

  const queryParams = [];

  // 1. Отправляем одноразовый токен (только если есть)
  if (authToken) {
      queryParams.push(`token=${authToken}`);
      // ⚠️ ВАЖНО: Если есть новый токен, очищаем старый stored_uid
      // чтобы не было конфликта между новой игрой и старым переподключением
      localStorage.removeItem('chess_uid');
  }
  // 2. Отправляем сохраненный UID только для переподключения (если НЕТ токена)
  else if (storedUserId) {
      queryParams.push(`stored_uid=${storedUserId}`);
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
    const msg = JSON.parse(e.data);

    if (msg.type === 'game_start' || msg.type === 'game_resume') {
      isGameLive = true;
      startMouseTracking();
      clearDisconnectTimer();
      if (msg.white_player && msg.black_player) updatePlayerNames(msg.white_player, msg.black_player);
      if (msg.white_time != null && msg.black_time != null) {
        if (!clockWhiteEl) {
          clockWhiteEl = document.getElementById('clock_w');
          clockBlackEl = document.getElementById('clock_b');
        }
        clockWhiteEl.textContent = formatTime(msg.white_time);
        clockBlackEl.textContent = formatTime(msg.black_time);
      }
      updateStatus();
      setTimeout(fitBoard, 0);
      return;
    }

    if (msg.type === 'snapshot') {
      gameToken = msg.token;
      const m = msg.match;
      isEnded = !!m.ended;
      document.getElementById('match-info').textContent = `ID: ${m.id}`;

      myColor = (msg.my_color === 'b' || msg.my_color === 'w') ? msg.my_color : null;
      amPlayer = !!myColor;

      // Сохраняем ID игроков для реванша
      myUserId = msg.uid_for_storage;
      if (msg.white_player && msg.black_player) {
        opponentId = (myColor === 'w') ? msg.black_player.id : msg.white_player.id;
      }

      // ❗️ ИСПРАВЛЕНИЕ: Активируем кнопки
      document.getElementById('resignBtn').disabled = !amPlayer || isEnded;
      document.getElementById('drawBtn').disabled = !amPlayer || isEnded;

      // ❗️ ИСПРАВЛЕНИЕ: Сохранение UID для переподключения
      if (amPlayer && msg.uid_for_storage && storedUserId !== msg.uid_for_storage) {
          localStorage.setItem('chess_uid', msg.uid_for_storage);
      } else if (isEnded) {
          localStorage.removeItem('chess_uid'); 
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
        document.getElementById('match-info').innerHTML =
          `Игра завершена. <a href="https://t.me/MyChessplay_bot" target="_blank">Вернуться в бота</a>`;
      }
      setTimeout(fitBoard, 0);
      return;
    }

    if (msg.type === 'move') {
      if (msg.fen && msg.fen !== 'startpos') game.load(msg.fen);
      board.position(game.fen());
      updateStatus();
      return;
    }

    if (msg.type === 'time_update') {
      if (!clockWhiteEl) {
        clockWhiteEl = document.getElementById('clock_w');
        clockBlackEl = document.getElementById('clock_b');
      }
      clockWhiteEl.textContent = formatTime(msg.white_time);
      clockBlackEl.textContent = formatTime(msg.black_time);

      clockWhiteEl.classList.toggle('active', msg.turn === 'w');
      clockBlackEl.classList.toggle('active', msg.turn === 'b');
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
      localStorage.removeItem('chess_uid'); 
      const reasonMap = {
        resign:'сдался', draw:'ничья', manual:'завершена', already:'уже завершена',
        timeout:'время вышло', abandoned:'покинул игру', game_over:'игра окончена'
      };
      const pretty = reasonMap[msg.reason] || 'завершена';
      document.getElementById('status').textContent = `Игра окончена: ${pretty}`;
      document.querySelectorAll('.controls button').forEach(b => b.disabled = true);
      if (clockWhiteEl && clockBlackEl) {
        clockWhiteEl.classList.remove('active');
        clockBlackEl.classList.remove('active');
      }
      const BOT_LINK = 'https://t.me/MyChessplay_bot';
      document.getElementById('match-info').innerHTML =
        `Игра завершена. <a href="${BOT_LINK}" target="_blank">Вернуться в бота</a>`;

      // Показываем кнопку "Сыграть ещё"
      const rematchBtn = document.getElementById('rematchBtn');
      if (rematchBtn && amPlayer) {
        rematchBtn.style.display = 'inline-block';
        rematchBtn.disabled = false;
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

    if (msg.type === 'draw_declined') {
      if (!isEnded && amPlayer) {
        // Обновляем статус
        const statusEl = document.getElementById('status');
        const declineMessage = '❌ Соперник отклонил предложение ничьей';
        statusEl.textContent = declineMessage;

        // Возвращаем статус через 3 секунды (только если он не изменился)
        setTimeout(() => {
          if (!isEnded && statusEl.textContent === declineMessage) {
            updateStatus();
          }
        }, 3000);
      }
      return;
    }

    if (msg.type === 'rematch_fsm_started' || msg.type === 'rematch_pending') {
    const rematchBtn = document.getElementById('rematchBtn');
    if (rematchBtn) {
    rematchBtn.textContent = 'Проверьте Telegram';
    rematchBtn.disabled = true;
    }
    document.getElementById('status').textContent = 'Запрос на реванш отправлен. Задайте ставку в Telegram-боте.';
    return;
    }

    if (msg.type === 'rematch_accepted') {
      document.getElementById('status').textContent = 'Реванш принят! Создаем новую игру...';
      if (msg.new_match_url) {
        setTimeout(() => {
          window.location.href = msg.new_match_url;
        }, 1500);
      }
      return;
    }

    if (msg.type === 'rematch_declined') {
      const rematchBtn = document.getElementById('rematchBtn');
      if (rematchBtn) {
        rematchBtn.textContent = 'Отклонено';
        rematchBtn.disabled = true;
      }
      document.getElementById('status').textContent = 'Соперник отклонил реванш.';
      return;
    }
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

async function sendMove(src, dst) {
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
      from: src, to: dst, fen: currentFen, proof: proof,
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
    const drawOfferMessage = '🤝 Предложение ничьей отправлено. Ожидаем ответ...';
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

document.getElementById('rematchBtn').addEventListener('click', () => {
if (!ws || ws.readyState !== WebSocket.OPEN) return;

const rematchBtn = document.getElementById('rematchBtn');
rematchBtn.disabled = true;
rematchBtn.textContent = 'Отправка в Telegram...';

// ✅ ИЗМЕНЕНО: Отправляем запрос на запуск FSM
ws.send(JSON.stringify({
type: 'rematch_start_fsm'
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

  // Показываем капчу только для игроков (тех, у кого есть токен или сохраненный UID)
  if (isPlayerSession) {
    showCaptcha();
  } else {
    // Наблюдатели подключаются сразу
    connect();
  }
}

window.addEventListener('resize', fitBoard);
window.addEventListener('orientationchange', fitBoard);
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