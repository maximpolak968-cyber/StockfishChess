/* Обвязка страницы партии в стиле «Полночь»: Telegram, настройки из Mini App,
   выбор фигуры при превращении и лист итога партии. app.js вызывает window.GameShell. */
(() => {
  'use strict';
  const tg = window.Telegram && window.Telegram.WebApp;
  const inTelegram = !!(tg && tg.initData);
  let prefs = { haptics: true, autoQueen: true, pieceSet: 'classic' };
  try { Object.assign(prefs, JSON.parse(localStorage.getItem('chess_prefs')) || {}); } catch (e) { /* пусто */ }

  const FILTERS = {
    classic: 'none',
    moon: 'grayscale(1) brightness(1.08) contrast(1.05)',
    amethyst: 'sepia(1) hue-rotate(205deg) saturate(1.8) brightness(.95)',
  };
  document.documentElement.style.setProperty('--piece-filter', FILTERS[prefs.pieceSet] || 'none');

  function haptic(kind) {
    if (!prefs.haptics || !tg || !tg.HapticFeedback) return;
    try {
      if (kind === 'ok' || kind === 'error' || kind === 'warning') tg.HapticFeedback.notificationOccurred(kind === 'ok' ? 'success' : kind);
      else tg.HapticFeedback.impactOccurred(kind || 'light');
    } catch (e) { /* старый клиент */ }
  }

  if (tg) {
    tg.ready();
    tg.expand();
    // Полный экран на компьютере (настройка «Полный экран» в профиле, по умолчанию включена)
    try {
      const p = JSON.parse(localStorage.getItem('chess_prefs') || '{}');
      if (p.fullscreen !== false && ['tdesktop', 'macos', 'unigram'].includes(tg.platform) && tg.requestFullscreen &&
          tg.isVersionAtLeast && tg.isVersionAtLeast('8.0') && !tg.isFullscreen) tg.requestFullscreen();
    } catch (e) { /* клиент отказал */ }
    try { ['fullscreenChanged', 'viewportChanged', 'safeAreaChanged', 'contentSafeAreaChanged'].forEach((ev) =>
      tg.onEvent(ev, () => window.dispatchEvent(new Event('resize')))); } catch (e) { /* старый клиент */ }
    try { tg.setHeaderColor('#13111F'); tg.setBackgroundColor('#13111F'); } catch (e) { /* старый клиент */ }
    try { tg.disableVerticalSwipes && tg.disableVerticalSwipes(); } catch (e) { /* нет */ }
    if (inTelegram) {
      tg.BackButton.show();
      tg.BackButton.onClick(() => { location.href = '/app'; });
    }
  }

  // Заголовок: контроль времени из /api/match_info
  const mid = new URLSearchParams(location.search).get('mid');
  const TC_NAME = (base) => (base <= 60 ? 'Пуля' : base <= 300 ? 'Блиц' : base <= 900 ? 'Рапид' : 'Классика');
  // Пока партия идёт, заставка в приложении не показывается (splash.js)
  const inGame = (v) => { try { v ? localStorage.setItem('in_game', v) : localStorage.removeItem('in_game'); } catch (e) { /* нет хранилища */ } };
  if (mid) {
    inGame(Date.now());
    fetch(`/api/match_info/${encodeURIComponent(mid)}`).then((r) => r.json()).then((info) => {
      if (!info || !info.success) return;
      const tc = `${Math.round(info.base_sec / 60)}+${info.inc_sec || 0}`;
      const el = document.getElementById('gameTitle');
      if (el) el.textContent = info.is_bot_game ? `С ботом · ${tc}` : `${TC_NAME(info.base_sec)} ${tc}`;
    }).catch(() => {});
  }

  // ---------------------------------------------------------------- лист снизу
  function sheet(html) {
    let wrap = document.getElementById('shellSheet');
    if (!wrap) {
      wrap = document.createElement('div');
      wrap.id = 'shellSheet';
      wrap.className = 'shell-sheet';
      document.body.appendChild(wrap);
    }
    wrap.innerHTML = `<div class="shell-sheet-in" role="dialog" aria-modal="true"><div class="grab"></div>${html}</div>`;
    wrap.hidden = false;
    return wrap;
  }
  function closeSheet() { const w = document.getElementById('shellSheet'); if (w) w.hidden = true; }

  function askPromotion(color, onPick, onCancel) {
    const c = color === 'b' ? 'b' : 'w';
    const opts = [['q', 'Ферзь'], ['r', 'Ладья'], ['b', 'Слон'], ['n', 'Конь']];
    const w = sheet(`<h3>Превращение пешки</h3><div class="promo promo-${c}">${opts.map((o) =>
      `<button data-p="${o[0]}"><img src="/web/static/img/${c}${o[0].toUpperCase()}.svg" alt=""><span>${o[1]}</span></button>`).join('')}</div>
      <button class="sheet-cancel" data-cancel>Отмена</button>`);
    w.onclick = (e) => {
      const b = e.target.closest('[data-p]');
      if (b) { closeSheet(); onPick(b.dataset.p); return; }
      if (e.target.closest('[data-cancel]') || e.target === w) { closeSheet(); onCancel && onCancel(); }
    };
  }

  // ---------------------------------------------------------------- итог партии
  const REASON = {
    resign: 'Сдача', draw: 'Ничья по согласию', timeout: 'Время вышло', abandoned: 'Соперник покинул партию',
    game_over: 'Партия окончена', manual: 'Партия завершена', already: 'Партия уже завершена',
    aborted: 'Партия отменена, ставки возвращены', checkmate: 'Мат', stalemate: 'Пат',
    insufficient: 'Ничья: недостаточно материала', repetition: 'Ничья: повторение или 50 ходов',
  };
  const toMs = (t) => { const m = /^(\d+):(\d+)$/.exec(t || ''); return m ? (+m[1] * 60 + +m[2]) * 1000 : null; };

  function outcome(msg, ctx) {
    if (msg.reason === 'aborted') return 'aborted';
    if (!ctx.amPlayer || !ctx.myColor) return 'neutral';
    if (typeof msg.payout === 'number' && msg.payout !== 0) return msg.payout > 0 ? 'win' : 'loss';
    const g = ctx.game;
    if (msg.reason === 'draw' || (g && g.in_draw && g.in_draw())) return 'draw';
    if (g && g.in_checkmate && g.in_checkmate()) return g.turn() === ctx.myColor ? 'loss' : 'win';
    if (msg.reason === 'resign') return window.iResigned ? 'loss' : 'win';
    if (msg.reason === 'abandoned' || /покинул|не подключился/.test(msg.reason || '')) return 'win';
    if (msg.reason === 'timeout') {
      const w = toMs(ctx.whiteMs), b = toMs(ctx.blackMs);
      if (w !== null && b !== null && w !== b) {
        const loser = w < b ? 'w' : 'b';
        return loser === ctx.myColor ? 'loss' : 'win';
      }
    }
    return 'neutral';
  }

  let endSounded = false;   // «ended» приходит дважды, звук — один раз
  function onEnded(msg, ctx) {
    inGame(0);
    const o = outcome(msg, ctx);
    const T = { win: ['Победа', '♚', 'win'], loss: ['Поражение', '♚', 'loss'], draw: ['Ничья', '♝', 'draw'],
      aborted: ['Отменена', '♟︎', 'draw'], neutral: ['Партия окончена', '♛', 'draw'] }[o];
    if (!endSounded && window.ChessSound) { endSounded = true; window.ChessSound.play(o === 'win' || o === 'loss' ? o : 'draw'); }
    haptic(o === 'win' ? 'ok' : o === 'loss' ? 'error' : 'warning');
    let reason = REASON[msg.reason] || (msg.reason ? msg.reason.replace(/[()]/g, '') : 'Партия окончена');
    if (ctx.game && ctx.game.in_checkmate && ctx.game.in_checkmate()) reason = 'Мат';
    const money = typeof msg.payout === 'number' && msg.payout !== 0
      ? `<div class="res-cell"><span>Деньги</span><b class="${msg.payout > 0 ? 'pos' : 'neg'}">${msg.payout > 0 ? '+' : '−'}$${(Math.abs(msg.payout) / 100).toFixed(2)}</b></div>` : '';
    const bal = typeof msg.new_balance === 'number'
      ? `<div class="res-cell"><span>Баланс</span><b>$${(msg.new_balance / 100).toFixed(2)}</b></div>` : '';
    const rematch = document.getElementById('rematchBtn');
    const canRematch = rematch && rematch.style.display !== 'none' && !rematch.disabled;
    // После партии — разбор ошибок в приложении (только игрокам и только внутри Telegram)
    const review = inTelegram && ctx.amPlayer && mid && o !== 'aborted'
      ? `<a class="sheet-cancel" href="/app#game-${encodeURIComponent(mid)}">Разобрать ошибки</a>` : '';
    const help = inTelegram && ctx.amPlayer && mid && o !== 'aborted'
      ? `<a class="sheet-cancel" href="/app#complain-${encodeURIComponent(mid)}">Пожаловаться · партия ${encodeURIComponent(mid)}</a>` : '';
    // Сообщение «ended» может прийти дважды (второе — с деньгами): перерисовываем лист целиком
    const w = sheet(`<div class="res-piece ${T[2]}">${T[1]}</div><h3>${T[0]}</h3><p>${reason}</p>
      ${money || bal ? `<div class="res-grid">${money}${bal}</div>` : ''}
      <div class="sheet-btns">${canRematch ? '<button class="ghost" data-rematch>Реванш</button>' : '<button class="ghost" data-board>К доске</button>'}
      <a class="primary" href="/app">Новая партия</a></div>${review}${help}
      ${canRematch ? '<button class="sheet-cancel" data-board>Посмотреть доску</button>' : ''}`);
    w.onclick = (e) => {
      if (e.target.closest('[data-board]') || e.target === w) closeSheet();
      if (e.target.closest('[data-rematch]')) { closeSheet(); rematch.click(); }
    };
  }

  window.GameShell = { prefs, haptic, askPromotion, onEnded, closeSheet };
})();
