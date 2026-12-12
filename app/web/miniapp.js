/* Telegram Mini App «Полночь»: лобби, поиск, рейтинг, кошелёк, профиль, оформление. */
(() => {
  'use strict';
  const tg = window.Telegram && window.Telegram.WebApp;
  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const usd = (c) => '$' + (Math.abs(c) / 100).toFixed(2);
  const initials = (name) => (name || '?').trim().split(/\s+/).slice(0, 2).map((w) => w[0]).join('').toUpperCase();

  // ---------------------------------------------------------------- настройки (общие со страницей партии)
  const PREFS_KEY = 'chess_prefs';
  const prefs = Object.assign({ haptics: true, autoQueen: true, pieceSet: 'classic' }, safeJson(localStorage.getItem(PREFS_KEY)));
  function safeJson(s) { try { return JSON.parse(s) || {}; } catch (e) { return {}; } }
  function savePrefs() {
    localStorage.setItem(PREFS_KEY, JSON.stringify(prefs));
    try { tg && tg.CloudStorage && tg.CloudStorage.setItem(PREFS_KEY, JSON.stringify(prefs)); } catch (e) { /* старый клиент */ }
  }
  function haptic(kind) {
    if (!prefs.haptics || !tg || !tg.HapticFeedback) return;
    try {
      if (kind === 'select') tg.HapticFeedback.selectionChanged();
      else if (kind === 'ok' || kind === 'error' || kind === 'warning') tg.HapticFeedback.notificationOccurred(kind === 'ok' ? 'success' : kind);
      else tg.HapticFeedback.impactOccurred(kind || 'light');
    } catch (e) { /* нет поддержки */ }
  }

  // ---------------------------------------------------------------- API
  async function api(path, body) {
    try {
      const r = await fetch(path, {
        method: body === undefined ? 'GET' : 'POST',
        headers: { 'X-Telegram-Init-Data': tg ? tg.initData : '', 'Content-Type': 'application/json' },
        body: body === undefined ? undefined : JSON.stringify(body),
      });
      const j = await r.json().catch(() => ({}));
      if (!r.ok || j.ok === false) return Object.assign({ ok: false, error: j.error || j.detail || 'http_' + r.status }, j, { ok: false });
      return j;
    } catch (e) {
      return { ok: false, error: 'network' };
    }
  }
  const ERRORS = {
    network: 'Нет связи с сервером', insufficient_funds: 'Не хватает средств на балансе', bad_stake: 'Ставка от $0.50',
    bad_time: 'Такой контроль времени недоступен', banned: 'Доступ к играм ограничен', min_deposit: 'Минимальное пополнение — $5',
    min_withdraw: 'Минимальный вывод — $10', bot_chat_unavailable: 'Сначала напишите боту /start — туда придут уведомления о партии',
    expired: 'Время на подтверждение вышло', not_yours: 'Это не ваш матч', lock_failed: 'Не удалось заморозить сумму',
  };
  const errText = (res) => ERRORS[res.error] || (String(res.error).startsWith('auth') ? 'Сессия устарела — откройте приложение заново' : 'Что-то пошло не так');

  let toastTimer = null;
  function toast(text) {
    const t = $('toast');
    t.textContent = text; t.hidden = false;
    clearTimeout(toastTimer); toastTimer = setTimeout(() => { t.hidden = true; }, 2800);
  }

  // ---------------------------------------------------------------- состояние
  const state = { me: null, screen: 'lobby', mode: 0, opt: [1, 1, 1], stake: [0, 0, 0], customStake: [0, 0, 0] };

  // ---------------------------------------------------------------- навигация
  const TITLES = { lobby: '', search: '', top: 'Рейтинг игроков', wallet: 'Кошелёк', profile: 'Профиль', style: 'Оформление фигур', outside: 'Шахматы' };
  const LOADERS = {};
  function go(screen) {
    if (screen !== 'search') stopPolling();
    state.screen = screen;
    document.querySelectorAll('.screen').forEach((s) => { s.hidden = s.dataset.screen !== screen; });
    $('topTitle').textContent = screen === 'lobby' ? MODES[state.mode].title : (TITLES[screen] || '');
    closeDrawer();
    if (tg && tg.BackButton) { screen === 'lobby' || screen === 'outside' ? tg.BackButton.hide() : tg.BackButton.show(); }
    if (LOADERS[screen]) LOADERS[screen]();
  }
  document.addEventListener('click', (e) => {
    const g = e.target.closest('[data-go]');
    if (g) { haptic('select'); go(g.dataset.go); }
  });

  function openDrawer() { $('scrim').hidden = false; $('drawer').hidden = false; haptic('light'); }
  function closeDrawer() { $('scrim').hidden = true; $('drawer').hidden = true; }
  $('menuBtn').addEventListener('click', openDrawer);
  $('scrim').addEventListener('click', closeDrawer);
  document.querySelectorAll('.d-item[data-mode]').forEach((b) => b.addEventListener('click', () => { setMode(+b.dataset.mode); go('lobby'); }));

  // ---------------------------------------------------------------- лист снизу
  function sheet(html, onMount) {
    $('sheet').innerHTML = '<div class="grab"></div>' + html;
    $('sheetWrap').hidden = false;
    if (onMount) onMount($('sheet'));
  }
  function closeSheet() { $('sheetWrap').hidden = true; $('sheet').innerHTML = ''; }
  $('sheetWrap').addEventListener('click', (e) => { if (e.target === $('sheetWrap')) closeSheet(); });

  // ---------------------------------------------------------------- профиль пользователя
  async function loadMe() {
    const me = await api('/api/app/me');
    if (!me.ok) { toast(errText(me)); return null; }
    state.me = me;
    const bal = usd(me.balance_cents);
    $('balanceChip').textContent = bal; $('drawBal').textContent = bal; $('drawBal2').textContent = bal;
    $('drawName').textContent = me.name; $('drawSub').textContent = `${me.elo} · лига ${me.rating_pool}`;
    $('drawAv').textContent = initials(me.name);
    if (state.screen === 'lobby') renderLobby();
    return me;
  }

  // ---------------------------------------------------------------- 01 лобби
  const RANKED = [['bullet_1_0', '1+0', 'Пуля'], ['blitz_5_0', '5+0', 'Блиц'], ['rapid_10_0', '10+0', 'Рапид'], ['classical_30_0', '30+0', 'Классика']];
  const FRIEND = [['blitz_3_0', '3+0', 'Блиц'], ['blitz_5_0', '5+0', 'Блиц'], ['rapid_10_0', '10+0', 'Рапид'], ['rapid_15_10', '15+10', 'Рапид'], ['classical_30_0', '30+0', 'Классика']];
  const MODES = [
    { title: 'Рейтинговая партия', glyph: '♛', caption: 'Соперник вашего уровня, ставки и ELO', opts: RANKED, stakes: true, cta: 'Найти соперника' },
    { title: 'Игра с ботом', glyph: '♞', caption: 'Stockfish — тренировка без ставок', opts: RANKED, stakes: false, cta: 'Играть с ботом' },
    { title: 'Вызов другу', glyph: '♟︎', caption: 'Приглашение прямо в чат Telegram', opts: FRIEND, stakes: true, cta: 'Отправить вызов в чат' },
  ];
  const STAKES = [0, 100, 500, 1000, -1]; // -1 = своя

  function setMode(m) {
    state.mode = (m + MODES.length) % MODES.length;
    const card = document.querySelector('[data-screen="lobby"] .hero-card');
    card.classList.remove('swap'); void card.offsetWidth; card.classList.add('swap');
    haptic('select');
    renderLobby();
  }
  function stakeCents(m) { const s = STAKES[state.stake[m]]; return s === -1 ? state.customStake[m] : s; }

  function renderLobby() {
    const m = state.mode, mode = MODES[m], bal = state.me ? state.me.balance_cents : 0;
    $('topTitle').textContent = mode.title;
    $('modeGlyph').textContent = mode.glyph;
    $('modeCaption').textContent = mode.caption;
    $('modeDots').innerHTML = MODES.map((_, i) => `<span class="${i === m ? 'on' : ''}"></span>`).join('');
    $('optTiles').style.setProperty('--n', mode.opts.length);
    $('optTiles').innerHTML = mode.opts.map((o, i) =>
      `<button class="tile" data-i="${i}" aria-pressed="${i === state.opt[m]}"><span class="sq">${o[1]}</span><small>${o[2]}</small></button>`).join('');
    $('stakeBlock').hidden = !mode.stakes;
    $('modeNote').hidden = mode.stakes;
    $('modeNote').textContent = 'Тренировка с компьютером: вы играете белыми, ставки не участвуют.';
    if (mode.stakes) {
      $('stakeChips').innerHTML = STAKES.map((s, i) => {
        const label = s === 0 ? '0' : s === -1 ? (state.stake[m] === i && state.customStake[m] ? usd(state.customStake[m]) : '…') : '$' + s / 100;
        const locked = s > 0 && s > bal;
        return `<button class="chip${locked ? ' locked' : ''}" data-i="${i}" aria-pressed="${state.stake[m] === i}">${label}</button>`;
      }).join('');
    }
    $('modeCta').textContent = mode.cta;
  }

  $('modePrev').addEventListener('click', () => setMode(state.mode - 1));
  $('modeNext').addEventListener('click', () => setMode(state.mode + 1));
  swipe($('modeCarousel'), (dir) => setMode(state.mode + dir));
  $('optTiles').addEventListener('click', (e) => {
    const t = e.target.closest('.tile'); if (!t) return;
    state.opt[state.mode] = +t.dataset.i; haptic('select'); renderLobby();
  });
  $('stakeChips').addEventListener('click', (e) => {
    const c = e.target.closest('.chip'); if (!c) return;
    const i = +c.dataset.i, s = STAKES[i], bal = state.me ? state.me.balance_cents : 0;
    if (s === -1) return askCustomStake();
    if (s > bal) {
      haptic('warning');
      return sheet(`<h3>Не хватает ${usd(s - bal)}</h3><p>Ставка ${usd(s)}, на балансе ${usd(bal)}.</p>
        <div class="btns"><button class="cta ghost" data-close>Отмена</button><button class="cta" data-go="wallet">Пополнить</button></div>`,
        (el) => { el.querySelector('[data-close]').onclick = closeSheet; el.querySelector('[data-go]').addEventListener('click', closeSheet); });
    }
    state.stake[state.mode] = i; haptic('select'); renderLobby();
  });

  function askCustomStake() {
    const bal = state.me ? state.me.balance_cents : 0;
    sheet(`<h3>Своя ставка</h3><p>От $0.50 до ${usd(bal)}</p>
      <label class="amount" id="csBox"><span>$</span><input id="csInput" inputmode="decimal" autocomplete="off" aria-label="Ставка"></label>
      <div class="hint" id="csHint"></div>
      <div class="btns"><button class="cta ghost" data-close>Отмена</button><button class="cta" id="csOk">Готово</button></div>`, (el) => {
      el.querySelector('[data-close]').onclick = closeSheet;
      const inp = $('csInput'); inp.focus();
      $('csOk').onclick = () => {
        const c = Math.round(parseFloat(inp.value.replace(',', '.')) * 100);
        let err = '';
        if (!(c >= 50)) err = 'Минимум $0.50';
        else if (c > bal) err = 'Больше, чем на балансе';
        if (err) { $('csHint').textContent = err; $('csHint').className = 'hint err'; $('csBox').classList.add('err'); haptic('error'); return; }
        state.customStake[state.mode] = c; state.stake[state.mode] = STAKES.length - 1;
        closeSheet(); renderLobby();
      };
    });
  }

  $('modeCta').addEventListener('click', async () => {
    const m = state.mode, mode = MODES[m], tc = mode.opts[state.opt[m]][0];
    const btn = $('modeCta'); btn.disabled = true; haptic('medium');
    try {
      if (m === 1) {
        const r = await api('/api/app/bot', { tc });
        if (!r.ok) return toast(errText(r));
        location.href = r.url;
      } else if (m === 0) {
        const r = await api('/api/app/search', { tc, stake_cents: stakeCents(0) });
        if (!r.ok) return toast(errText(r));
        state.searchStarted = Date.now();
        go('search'); applyStatus(r);
      } else {
        await createInvite(tc, stakeCents(2));
      }
    } finally { btn.disabled = false; }
  });

  async function createInvite(tc, stake) {
    let r = await api('/api/app/invite', { tc, stake_cents: stake });
    if (!r.ok && r.error === 'invite_exists') {
      return sheet(`<h3>У вас уже есть вызов</h3><p>Друг ещё не принял прошлый вызов. Отменить его и создать новый?</p>
        <div class="btns"><button class="cta ghost" data-close>Оставить</button><button class="cta" id="reinv">Создать новый</button></div>`, (el) => {
        el.querySelector('[data-close]').onclick = closeSheet;
        $('reinv').onclick = async () => { closeSheet(); await api('/api/app/invite/cancel', {}); createInvite(tc, stake); };
      });
    }
    if (!r.ok) return toast(errText(r));
    haptic('ok');
    const opt = FRIEND.find((o) => o[0] === tc);
    const line = `${opt ? opt[1] : r.time_name} · ${stake ? 'ставка ' + usd(stake) : 'без ставки'} · вы играете чёрными`;
    const text = `Вызываю на партию в шахматы: ${opt ? opt[1] : r.time_name}${stake ? ', ставка ' + usd(stake) : ''}`;
    sheet(`<h3>Вызов другу</h3><p>Так сообщение увидят в чате</p>
      <div class="preview"><span class="tile-ic red">&#9823;&#xFE0E;</span><div><b>Вызов на партию</b><span>${esc(line)}</span><em>Принять вызов</em></div></div>
      <div class="btns"><button class="cta ghost" id="invCopy">Скопировать</button><button class="cta" id="invShare">Выбрать чат</button></div>
      <div class="btns one"><button class="cta ghost" id="invEnter">Перейти к доске и ждать</button></div>`, () => {
      $('invShare').onclick = () => {
        const url = `https://t.me/share/url?url=${encodeURIComponent(r.link)}&text=${encodeURIComponent(text)}`;
        if (tg && tg.openTelegramLink) tg.openTelegramLink(url); else window.open(url, '_blank');
      };
      $('invCopy').onclick = async () => {
        try { await navigator.clipboard.writeText(r.link); toast('Ссылка скопирована'); haptic('ok'); } catch (e) { toast(r.link); }
      };
      $('invEnter').onclick = () => { location.href = r.creator_url; };
    });
  }

  // ---------------------------------------------------------------- 03 поиск
  let pollTimer = null, tickTimer = null, lastStatus = null;
  function stopPolling() { clearInterval(pollTimer); clearInterval(tickTimer); pollTimer = tickTimer = null; }
  function startPolling() {
    stopPolling();
    pollTimer = setInterval(async () => { const r = await api('/api/app/search/status'); if (r.ok) applyStatus(r); }, 2000);
    tickTimer = setInterval(tick, 1000);
    tick();
  }
  function tick() {
    const s = Math.floor((Date.now() - (state.searchStarted || Date.now())) / 1000);
    $('searchElapsed').textContent = `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
    if (lastStatus && lastStatus.state === 'found') {
      lastStatus.expires_in = Math.max(0, (lastStatus.expires_in || 0) - 1);
      if (!lastStatus.confirmed) $('foundAccept').textContent = `Принять · ${lastStatus.expires_in} с`;
    }
  }
  LOADERS.search = () => { if (!pollTimer) startPolling(); };

  function applyStatus(r) {
    const prev = lastStatus; lastStatus = r;
    if (r.state === 'queued') {
      $('searchQueued').hidden = false; $('searchFound').hidden = true;
      const tc = (RANKED.find((o) => o[0] === r.tc) || [, r.tc])[1];
      $('searchSub').textContent = `${tc} · ${r.stake_cents ? 'ставка ' + usd(r.stake_cents) : 'без ставки'} · лига ${state.me ? state.me.rating_pool : ''}`;
      $('searchPool').textContent = `В поиске: ${r.waiting_total || 1}`;
      $('searchNote').textContent = r.stake_cents
        ? `Ставка ${usd(r.stake_cents)} спишется только после того, как оба игрока подтвердят партию.`
        : 'Когда соперник найдётся, бот тоже пришлёт уведомление — можно свернуть приложение.';
      return;
    }
    if (r.state === 'found') {
      if (!prev || prev.state !== 'found') haptic('ok');
      $('searchQueued').hidden = true; $('searchFound').hidden = false;
      const me = state.me || {};
      $('vsMeAv').textContent = initials(me.name);
      $('vsMeSub').textContent = `${me.elo || ''} · ${r.color === 'white' ? 'белые' : 'чёрные'}`;
      $('vsOppAv').textContent = initials(r.opponent.name);
      $('vsOppName').textContent = r.opponent.name;
      $('vsOppSub').textContent = `${r.opponent.elo || ''} · ${r.color === 'white' ? 'чёрные' : 'белые'}`;
      const fee = (state.me && state.me.limits.commission_bps) || 1000;
      const net = Math.round(r.stake_cents * 2 * (1 - fee / 10000)) - r.stake_cents;
      const inc = r.inc_sec ? `+${r.inc_sec}` : '';
      $('foundRows').innerHTML =
        `<div><span>Контроль</span><b>${Math.round(r.base_sec / 60)} мин${inc ? ' ' + inc + ' с' : ''}</b></div>` +
        `<div><span>Ставка каждого</span><b>${r.stake_cents ? usd(r.stake_cents) : 'без ставки'}</b></div>` +
        (r.stake_cents ? `<div><span>Выигрыш</span><b class="win">+${usd(net)}</b></div>` +
          `<div><span>Комиссия</span><b>${fee / 100}% банка</b></div>` : '');
      $('foundAccept').disabled = !!r.confirmed;
      $('foundAccept').textContent = r.confirmed ? 'Ждём соперника…' : `Принять · ${r.expires_in} с`;
      $('foundNote').hidden = !r.confirmed;
      $('foundNote').textContent = r.opponent_confirmed ? 'Соперник согласен, запускаем партию…' : 'Вы согласились. Ждём ответа соперника.';
      return;
    }
    if (r.state === 'ready') { stopPolling(); haptic('ok'); location.href = r.url; return; }
    // idle
    stopPolling();
    if (prev && prev.state === 'found') toast('Матч отменён — ставки не списаны');
    go('lobby');
  }

  $('searchCancel').addEventListener('click', async () => { await api('/api/app/search/cancel', {}); haptic('light'); go('lobby'); });
  $('foundAccept').addEventListener('click', async () => {
    if (!lastStatus || !lastStatus.match_id) return;
    $('foundAccept').disabled = true;
    const r = await api('/api/app/confirm', { match_id: lastStatus.match_id, accept: true });
    if (!r.ok) { toast(errText(r)); go('lobby'); return; }
    if (r.status === 'started' && r.link) { location.href = r.link; return; }
    lastStatus.confirmed = true; applyStatus(lastStatus);
  });
  $('foundDecline').addEventListener('click', async () => {
    if (!lastStatus || !lastStatus.match_id) return;
    await api('/api/app/confirm', { match_id: lastStatus.match_id, accept: false });
    lastStatus = null; haptic('light'); go('lobby');
  });

  // ---------------------------------------------------------------- 07 рейтинг
  let topScope = 'all';
  LOADERS.top = async () => {
    document.querySelectorAll('#topTabs button').forEach((b) => b.setAttribute('aria-selected', b.dataset.scope === topScope));
    const r = await api('/api/app/top?scope=' + topScope);
    if (!r.ok) return toast(errText(r));
    const p = r.players;
    const grads = ['linear-gradient(160deg,#FFF3C4 0%,#F2C35A 45%,#9C6A12 100%)', 'var(--piece)', 'linear-gradient(160deg,#FFD8C2 0%,#D98A5B 45%,#7A3F1E 100%)'];
    const glyph = ['♚', '♛', '♜'], h = [176, 150, 136], size = [64, 52, 46];
    $('podium').innerHTML = [1, 0, 2].filter((i) => p[i]).map((i, k) =>
      `<div class="pod" style="height:${h[i]}px;animation-delay:${k * 0.08}s"><div class="g" style="font-size:${size[i]}px;background-image:${grads[i]}">${glyph[i]}</div>` +
      `<b>${esc(p[i].name)}</b><span>${p[i].elo}</span><i>${i + 1}</i></div>`).join('');
    $('topList').dataset.empty = p.length ? '' : 'Пока никто не сыграл';
    $('topList').innerHTML = p.slice(3).map((x, i) =>
      `<div class="li"><span class="place">${i + 4}</span><span class="avatar${x.me ? ' me' : ''}">${esc(initials(x.name))}</span>` +
      `<span class="grow">${esc(x.name)}</span><span class="val">${x.elo}</span></div>`).join('');
    $('topMe').innerHTML = `<span>#${r.me.position}</span><span class="avatar me">${esc(initials(state.me && state.me.name))}</span><span class="grow">Вы</span><span>${r.me.elo}</span>`;
  };
  $('topTabs').addEventListener('click', (e) => { const b = e.target.closest('button'); if (!b) return; topScope = b.dataset.scope; haptic('select'); LOADERS.top(); });

  // ---------------------------------------------------------------- 08 кошелёк
  let walMode = 'deposit', walMsg = null;
  const TX_KIND = { deposit: ['Пополнение', '♜'], withdraw: ['Вывод', '♝'], stake_lock: ['Ставка в партии', '♟︎'],
    stake_release: ['Возврат ставки', '♝'], stake_loss: ['Проигрыш ставки', '♞'], game_win: ['Выигрыш', '♚'] };
  const TX_STATUS = { pending: 'ждёт подтверждения', completed: '', rejected: 'отклонено', failed: 'ошибка', cancelled: 'отменено' };
  LOADERS.wallet = async () => {
    renderWallet();
    const [me, tx] = await Promise.all([loadMe(), api('/api/app/tx')]);
    if (me) renderWallet();
    if (!tx.ok) return;
    $('walHistory').dataset.empty = 'Операций пока нет';
    $('walHistory').innerHTML = tx.items.map((t) => {
      const k = TX_KIND[t.kind] || [t.kind, '♙'];
      const plus = ['deposit', 'stake_release', 'game_win'].includes(t.kind);
      const when = t.at ? new Date(t.at).toLocaleString('ru-RU', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }) : '';
      const st = TX_STATUS[t.status] !== undefined ? TX_STATUS[t.status] : t.status;
      return `<div class="li"><span class="glyph">${k[1]}</span><span class="grow">${esc(k[0])}<small>${esc(when)}${st ? ' · ' + esc(st) : ''}</small></span>` +
        `<span class="val ${plus && t.status === 'completed' ? 'pos' : ''}">${plus ? '+' : '−'}${usd(t.amount_cents)}</span></div>`;
    }).join('');
  };
  function walletLimits() {
    const l = (state.me && state.me.limits) || { min_deposit_cents: 500, min_withdraw_cents: 1000 };
    return walMode === 'deposit' ? l.min_deposit_cents : l.min_withdraw_cents;
  }
  function renderWallet() {
    const me = state.me;
    $('walBalance').textContent = me ? usd(me.balance_cents) : '—';
    $('walLocked').textContent = me && me.locked_cents ? `Заморожено: ${usd(me.locked_cents)} (ставки и вывод)` : 'В ставках сейчас ничего';
    document.querySelectorAll('#walTabs button').forEach((b) => b.setAttribute('aria-selected', b.dataset.mode === walMode));
    const presets = walMode === 'deposit' ? [5, 10, 20, 50] : [10, 25, 50, 'all'];
    $('walPresets').innerHTML = presets.map((p) => `<button class="chip" data-v="${p}">${p === 'all' ? 'Всё' : '$' + p}</button>`).join('');
    validateWallet();
  }
  function validateWallet() {
    const cents = Math.round(parseFloat(($('walAmount').value || '').replace(',', '.')) * 100) || 0;
    const min = walletLimits(), bal = state.me ? state.me.balance_cents : 0;
    let err = '';
    if ($('walAmount').value && cents < min) err = `Минимум — ${usd(min)}`;
    if (walMode === 'withdraw' && cents > bal) err = 'Больше, чем доступно';
    const ok = !err && cents >= min;
    const hint = walMsg || err || (walMode === 'deposit' ? 'Бот пришлёт счёт к оплате в чат' : 'Сумма замораживается, администратор свяжется для выплаты');
    $('walHint').textContent = hint;
    $('walHint').className = 'hint' + (walMsg ? ' ok' : err ? ' err' : '');
    $('walAmountBox').classList.toggle('err', !!err);
    $('walSubmit').disabled = !ok;
    $('walSubmit').textContent = (walMode === 'deposit' ? 'Пополнить' : 'Вывести') + (ok ? ' ' + usd(cents) : '');
    return ok ? cents : 0;
  }
  $('walTabs').addEventListener('click', (e) => {
    const b = e.target.closest('button'); if (!b) return;
    walMode = b.dataset.mode; walMsg = null; $('walAmount').value = ''; haptic('select'); renderWallet();
  });
  $('walAmount').addEventListener('input', () => { walMsg = null; validateWallet(); });
  $('walPresets').addEventListener('click', (e) => {
    const c = e.target.closest('.chip'); if (!c) return;
    $('walAmount').value = c.dataset.v === 'all' ? ((state.me ? state.me.balance_cents : 0) / 100).toFixed(2) : c.dataset.v;
    walMsg = null; haptic('select'); validateWallet();
  });
  $('walSubmit').addEventListener('click', async () => {
    const cents = validateWallet(); if (!cents) return;
    $('walSubmit').disabled = true;
    const r = await api('/api/app/' + walMode, { cents });
    if (!r.ok) { toast(errText(r)); haptic('error'); validateWallet(); return; }
    haptic('ok');
    walMsg = walMode === 'deposit' ? 'Заявка создана — счёт придёт в чат с ботом' : 'Заявка на вывод принята, сумма заморожена';
    $('walAmount').value = '';
    LOADERS.wallet();
  });

  // ---------------------------------------------------------------- 09 профиль
  const TOGGLES = [['haptics', 'Вибрация', 'отклик Telegram на ход и выбор'], ['autoQueen', 'Автоферзь', 'превращение пешки без выбора фигуры']];
  LOADERS.profile = async () => {
    renderProfile();
    if (await loadMe()) renderProfile();
  };
  function renderProfile() {
    const me = state.me;
    $('profAv').textContent = initials(me && me.name);
    $('profName').textContent = me ? me.name : '';
    $('profSub').textContent = me ? `Лига ${me.rating_pool}` : '';
    $('profElo').textContent = me ? me.elo : '—';
    $('profPos').textContent = me ? `#${me.position} из ${me.players}` : '';
    const wr = me && me.games ? Math.round((me.wins / me.games) * 100) + '%' : '—';
    $('profStats').innerHTML = `<div><b>${me ? me.games : '—'}</b><span>партий</span></div><div><b>${wr}</b><span>побед</span></div>` +
      `<div><b>${me ? me.win_streak : '—'}</b><span>серия побед</span></div>`;
    $('profToggles').innerHTML = TOGGLES.map((t) =>
      `<button class="switch-row" role="switch" data-k="${t[0]}" aria-checked="${!!prefs[t[0]]}"><span><b>${t[1]}</b><small>${t[2]}</small></span><span class="sw"></span></button>`).join('');
    $('profSet').textContent = SETS.find((s) => s.id === prefs.pieceSet).name;
    const bot = me && me.bot_username;
    $('profLinks').innerHTML = bot ? ['support', 'tos', 'community'].map((c, i) =>
      `<button data-cmd="${c}">${['Поддержка', 'Правила и ставки', 'Сообщество'][i]}</button>`).join('') : '';
  }
  $('profToggles').addEventListener('click', (e) => {
    const r = e.target.closest('.switch-row'); if (!r) return;
    prefs[r.dataset.k] = !prefs[r.dataset.k]; savePrefs(); haptic('select'); renderProfile();
  });
  $('profLinks').addEventListener('click', (e) => {
    const b = e.target.closest('button'); if (!b || !state.me) return;
    // Команды бота открываются в чате: /support, /tos, /community
    const url = `https://t.me/${state.me.bot_username}`;
    toast(`Откроется чат с ботом — отправьте /${b.dataset.cmd}`);
    if (tg && tg.openTelegramLink) tg.openTelegramLink(url);
  });

  // ---------------------------------------------------------------- 06 оформление
  const SETS = [
    { id: 'classic', name: 'Классика', note: 'как на доске по умолчанию', filter: 'none' },
    { id: 'moon', name: 'Лунный фарфор', note: 'холодный серебристый', filter: 'grayscale(1) brightness(1.08) contrast(1.05)' },
    { id: 'amethyst', name: 'Аметист', note: 'лиловый под тему', filter: 'sepia(1) hue-rotate(205deg) saturate(1.8) brightness(.95)' },
  ];
  const PIECES = [['P', 'Пешки'], ['R', 'Ладьи'], ['N', 'Кони'], ['B', 'Слоны'], ['Q', 'Ферзь'], ['K', 'Король']];
  const styleState = { set: Math.max(0, SETS.findIndex((s) => s.id === prefs.pieceSet)), piece: 2 };
  LOADERS.style = renderStyle;
  function renderStyle() {
    const s = SETS[styleState.set], p = PIECES[styleState.piece];
    $('setImg').src = `/web/static/img/w${p[0]}.svg`;
    $('setImg').style.filter = s.filter === 'none' ? '' : s.filter;
    $('setName').textContent = s.name; $('setNote').textContent = '· ' + s.note;
    $('setDots').innerHTML = SETS.map((_, i) => `<span class="${i === styleState.set ? 'on' : ''}"></span>`).join('');
    $('pieceTiles').innerHTML = PIECES.map((x, i) =>
      `<button class="tile" data-i="${i}" aria-pressed="${i === styleState.piece}"><span class="sq"><img src="/web/static/img/w${x[0]}.svg" alt="" style="filter:${s.filter}"></span><small>${x[1]}</small></button>`).join('');
    const active = prefs.pieceSet === s.id;
    $('setApply').disabled = active;
    $('setApply').textContent = active ? 'Набор используется' : 'Поставить на доску';
  }
  function setSet(d) {
    styleState.set = (styleState.set + d + SETS.length) % SETS.length;
    const card = document.querySelector('[data-screen="style"] .hero-card');
    card.classList.remove('swap'); void card.offsetWidth; card.classList.add('swap');
    haptic('select'); renderStyle();
  }
  $('setPrev').addEventListener('click', () => setSet(-1));
  $('setNext').addEventListener('click', () => setSet(1));
  swipe(document.querySelector('[data-screen="style"] .carousel'), setSet);
  $('pieceTiles').addEventListener('click', (e) => { const t = e.target.closest('.tile'); if (!t) return; styleState.piece = +t.dataset.i; haptic('select'); renderStyle(); });
  $('setApply').addEventListener('click', () => { prefs.pieceSet = SETS[styleState.set].id; savePrefs(); haptic('ok'); toast('Набор поставлен на доску'); renderStyle(); });

  // ---------------------------------------------------------------- свайп
  function swipe(el, cb) {
    let x0 = null;
    el.addEventListener('touchstart', (e) => { x0 = e.touches[0].clientX; }, { passive: true });
    el.addEventListener('touchend', (e) => {
      if (x0 === null) return;
      const dx = e.changedTouches[0].clientX - x0; x0 = null;
      if (Math.abs(dx) > 40) cb(dx < 0 ? 1 : -1);
    });
  }

  // ---------------------------------------------------------------- старт
  async function boot() {
    if (tg) {
      tg.ready();
      tg.expand();
      try { tg.setHeaderColor('#211F2F'); tg.setBackgroundColor('#211F2F'); tg.setBottomBarColor && tg.setBottomBarColor('#211F2F'); } catch (e) { /* старый клиент */ }
      try { tg.disableVerticalSwipes && tg.disableVerticalSwipes(); } catch (e) { /* нет */ }
      tg.BackButton.onClick(() => { if (!$('sheetWrap').hidden) closeSheet(); else if (state.screen === 'search') $('searchCancel').click(); else go('lobby'); });
      if (tg.CloudStorage) {
        tg.CloudStorage.getItem(PREFS_KEY, (err, val) => {
          if (!err && val) { Object.assign(prefs, safeJson(val)); localStorage.setItem(PREFS_KEY, JSON.stringify(prefs)); }
        });
      }
    }
    if (!tg || !tg.initData) { go('outside'); $('menuBtn').hidden = true; $('balanceChip').hidden = true; return; }
    renderLobby();
    go('lobby');
    const me = await loadMe();
    if (!me) return;
    if (me.ban) toast('Доступ к играм ограничен');
    // Вернулись в приложение во время поиска — продолжаем с того же места
    const st = await api('/api/app/search/status');
    if (st.ok && (st.state === 'queued' || st.state === 'found')) { state.searchStarted = Date.now(); go('search'); applyStatus(st); }
    const startParam = tg.initDataUnsafe && tg.initDataUnsafe.start_param;
    const deep = { top: 'top', wallet: 'wallet', profile: 'profile', style: 'style', bot: 'lobby:1', invite: 'lobby:2' }[startParam];
    if (deep && state.screen === 'lobby') { const [sc, m] = deep.split(':'); if (m) setMode(+m); go(sc); }
  }
  boot();
})();
