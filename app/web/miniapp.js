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
  const prefs = Object.assign({ sound: true, haptics: true, autoQueen: true, pieceSet: 'classic', fullscreen: true }, safeJson(localStorage.getItem(PREFS_KEY)));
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
  // Галочки: ✔ «Подтверждён» (синяя), ⭐ «Проверен администрацией» (золотая)
  const vb = (b) => b === 'verified' ? '<span class="vb blue" title="Подтверждён">✔</span>'
    : b === 'admin' ? '<span class="vb gold" title="Золотая галочка">✔</span>' : '';
  // Уровни как на FACEIT: 1–10 по ELO, кольцо с цветом уровня рядом с ником
  const LV_MAX = [500, 750, 900, 1050, 1200, 1350, 1530, 1750, 2000, Infinity];
  const levelOf = (elo) => LV_MAX.findIndex((m) => elo <= m) + 1;
  const lvColor = (l) => l === 1 ? '#EEEEEE' : l <= 3 ? '#1CE400' : l <= 7 ? '#FFC800' : l <= 9 ? '#FF6309' : '#FE1F00';
  const lvIcon = (l, cal, big) => {
    const sz = big ? 64 : 18, r = 7.2, c = 2 * Math.PI * r;
    if (cal != null) return `<span class="lv cal${big ? ' big' : ''}" title="Калибровка ${cal}/10"><svg viewBox="0 0 18 18" width="${sz}" height="${sz}"><circle cx="9" cy="9" r="${r}" class="trk"/>` +
      `<circle cx="9" cy="9" r="${r}" fill="none" stroke="#8B8BA7" stroke-width="2.2" stroke-dasharray="${(c * cal / 10).toFixed(2)} ${c.toFixed(2)}" transform="rotate(-90 9 9)" stroke-linecap="round"/><text x="9" y="12.2">?</text></svg></span>`;
    if (!l) return '';
    const frac = 0.12 + (l - 1) * 0.085, col = lvColor(l);
    return `<span class="lv${big ? ' big' : ''}" title="${l} уровень"><svg viewBox="0 0 18 18" width="${sz}" height="${sz}"><circle cx="9" cy="9" r="${r}" class="trk"/>` +
      `<circle cx="9" cy="9" r="${r}" fill="none" stroke="${col}" stroke-width="2.2" stroke-dasharray="${(c * frac).toFixed(2)} ${c.toFixed(2)}" transform="rotate(130 9 9)" stroke-linecap="round"/>` +
      `<text x="9" y="12.2" style="fill:${col}">${l}</text></svg></span>`;
  };
  // для игрока из любого списка: уровень с сервера (null — калибровка) или по ELO
  const lv = (p) => !p ? '' : p.cal != null ? lvIcon(null, p.cal) : ('level' in p) ? lvIcon(p.level)
    : (p.elo != null || p.rating != null) ? lvIcon(levelOf(Number(p.elo != null ? p.elo : p.rating))) : '';
  const myBadge = () => state.me && state.me.trust ? state.me.trust.badge : null;
  const ERRORS = {
    not_admin: 'Нет доступа', adult_required: 'Играть на деньги можно только с 18 лет', terms_required: 'Нужно принять условия игры', game_too_short: 'Партия слишком короткая для разбора', review_limit: 'Сегодня уже 30 разборов — продолжим завтра', puzzle_expired: 'Появились новые задачи', puzzle_locked: 'Сначала пройдите предыдущую задачу', engine_busy: 'Тренер задумался — попробуйте ещё раз', backup_failed: 'Копия не удалась — подробности в логах Render', backup_running: 'Копия уже делается', no_backup_password: 'Не задан BACKUP_PASSWORD', short_backup_password: 'Пароль копии короче 12 символов', bad_league: 'Выберите лигу турнира', tour_min_games: 'Для платного турнира нужно сыграть хотя бы 20 партий с людьми',
    wrong_league: 'Турнир другой лиги — ваш уровень не подходит', calibration_required: 'На деньги — после 10 калибровочных партий без ставки', bad_level: 'Выберите уровень бота от 1 до 8', stake_limit: 'Ставка больше лимита вашего уровня', need_badge: 'Только для игроков с галочкой ✔',
    wager_required: 'Сначала отыграйте пополнение', withdraw_tx_limit: 'Больше лимита за один вывод', deposit_day_limit: 'Дневной лимит пополнений исчерпан',
    self_limit: 'Сработал ваш личный лимит пополнений', phone_taken: 'Номер уже привязан к другому аккаунту', payment_unavailable: 'Оплата сейчас недоступна, попробуйте позже', too_many_invoices: 'Слишком много неоплаченных счетов — подождите час',
    in_progress: 'Перевод по заявке уже уходит — подождите пару минут', max_deposit: 'Не больше $1000 за раз', daily_limit: 'Достигнут дневной лимит вывода', payout_failed: 'Перевод не прошёл — смотрите причину в заявке', already_paid: 'Перевод уже прошёл — заявка отмечена выплаченной', cannot_verify: 'Crypto Pay не ответил: нельзя проверить, ушёл ли перевод. Повторите позже', registration_closed: 'Регистрация закрыта', already_registered: 'Вы уже в турнире', tournament_full: 'Мест нет',
    not_registered: 'Вы не записаны', not_enough_players: 'Мало участников — турнир отменён', need_title: 'Нужно название', bad_entry: 'Взнос от $0.50 до $1000',
    bad_size: 'Размер 8, 16 или 32', bad_start: 'Старт — от 5 минут до недели', not_registration: 'Турнир уже начался', not_active: 'Турнир уже закрыт', rate_limited: 'Слишком часто, подождите немного', support_limit: 'Сегодня сообщений уже много. Продолжим завтра', need_text: 'Напишите, что случилось', empty_game: 'В этой партии нет ходов', already_reported: 'Вы уже жаловались на эту партию', too_many_reports: 'Не больше 5 жалоб в сутки',
    not_your_game: 'Можно выбрать только свою партию', bot_game: 'На партии с ботом жаловаться нельзя',
    need_details: 'Опишите, что произошло', bad_reason: 'Выберите причину', no_sklearn: 'На сервере нет scikit-learn', bad_elo: 'ELO от 100 до 3500', bad_amount: 'Неверная сумма', user_not_found: 'Игрок не найден',
    network: 'Нет связи с сервером', insufficient_funds: 'Не хватает средств на балансе', bad_stake: 'Ставка от $0.50',
    linked_banned: 'Этот телефон связан с аккаунтом, заблокированным за читы. Игра на деньги недоступна — если это ошибка, напишите в поддержку', same_device: 'Нельзя играть на деньги против аккаунта с того же телефона',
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
  const TITLES = { lobby: '', search: '', top: 'Рейтинг игроков', wallet: 'Кошелёк', profile: 'Профиль', style: 'Оформление фигур', admin: 'Админ', tournaments: 'Турниры', tournament: 'Турнир', games: 'Мои партии', game: 'Разбор партии', puzzles: 'Задачи дня', coach: 'Тренер', train: 'Тренировка', support: 'Поддержка', outside: 'Шахматы' };
  const LOADERS = {};
  function go(screen) {
    if (screen !== 'search') stopPolling();
    state.screen = screen;
    document.querySelectorAll('.screen').forEach((s) => { s.hidden = s.dataset.screen !== screen; });
    document.querySelectorAll('.d-item[data-go]').forEach((d) => d.toggleAttribute('aria-current', d.dataset.go === screen));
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
  let closeSheet = function () { $('sheetWrap').hidden = true; $('sheet').innerHTML = ''; };
  $('sheetWrap').addEventListener('click', (e) => { if (e.target === $('sheetWrap')) closeSheet(); });

  // ---------------------------------------------------------------- профиль пользователя
  // Номер устройства: случайный, создаётся один раз и хранится на телефоне. Сервер хранит только его хэш —
  // так видно, что два аккаунта Telegram играют с одного телефона (второй аккаунт, слив денег себе).
  let deviceSent = false;
  function sendDevice() {
    if (deviceSent) return; deviceSent = true;
    let id = null;
    try {
      id = localStorage.getItem('chess_did');
      if (!id) { id = (crypto.randomUUID ? crypto.randomUUID() : Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, '0')).join('')); localStorage.setItem('chess_did', id); }
    } catch (e) { id = null; }
    api('/api/app/device', { device_id: id || '' });
  }
  async function loadMe() {
    const me = await api('/api/app/me');
    if (!me.ok) { toast(errText(me)); return null; }
    state.me = me;
    sendDevice();
    const bal = usd(me.balance_cents);
    $('balanceChip').textContent = bal; $('drawBal').textContent = bal; $('drawBal2').textContent = bal;
    $('drawName').innerHTML = esc(me.name) + vb(me.trust && me.trust.badge); $('drawSub').textContent = `${me.elo} · лига ${me.rating_pool}`;
    $('drawAv').textContent = initials(me.name);
    $('drawAdminBlock').hidden = !me.is_admin;
    $('drawSupBadge').innerHTML = me.support_unread ? `<span class="badge">${me.support_unread}</span>` : 'помощь';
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
  const BOT_LEVELS = [null, ['Новичок', 800], ['Любитель', 1000], ['Разрядник', 1200], ['Кандидат', 1400],
    ['Мастер', 1700], ['Международный мастер', 2000], ['Гроссмейстер', 2400], ['Stockfish на полную', 3000]];
  document.addEventListener('click', (e) => {
    const b = e.target.closest('#botLevels .chip'); if (!b) return;
    prefs.botLevel = +b.dataset.l; savePrefs(); haptic('select'); renderLobby();
  });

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
    $('botBlock').hidden = m !== 1;
    if (m === 1) {
      const lv = prefs.botLevel || 3;
      $('botLevels').innerHTML = [1, 2, 3, 4, 5, 6, 7, 8].map((l) => `<button class="chip" data-l="${l}" aria-pressed="${l === lv}">${l}</button>`).join('');
      $('botLevelName').innerHTML = `<b>${BOT_LEVELS[lv][0]}</b> · примерно ${BOT_LEVELS[lv][1]} ELO`;
    }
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
    const me = state.me || {}, bal = me.balance_cents || 0;
    const min = (me.limits && me.limits.min_stake_cents) || 50;
    const cap = me.trust && me.trust.limits && me.trust.limits.stake_max != null ? me.trust.limits.stake_max : Infinity;
    const max = Math.min(bal, cap);
    const close = (el) => { el.querySelector('[data-close]').onclick = closeSheet; const g = el.querySelector('[data-go]'); if (g) g.addEventListener('click', closeSheet); };
    if (me.money_calibration) {   // на деньги — после первой калибровки (перекалибровка после сброса сезона не мешает)
      haptic('warning');
      return sheet(`<h3>Сначала калибровка</h3><p>На деньги можно играть после 10 партий без ставки. Сыграно ${me.money_calibration.played} из ${me.money_calibration.of}.</p>
        <div class="btns"><button class="cta" data-close>Понятно</button></div>`, close);
    }
    if (bal < min) {        // на балансе меньше минимальной ставки — сначала пополнить
      haptic('warning');
      return sheet(`<h3>Пополните баланс</h3><p>Минимальная ставка ${usd(min)}, на балансе ${usd(bal)}.</p>
        <div class="btns"><button class="cta ghost" data-close>Отмена</button><button class="cta" data-go="wallet">Пополнить</button></div>`, close);
    }
    const note = cap < bal ? `<br><small>лимит вашего уровня — ${usd(cap)}</small>` : '';
    sheet(`<h3>Своя ставка</h3><p>От ${usd(min)} до ${usd(max)}${note}</p>
      <label class="amount" id="csBox"><span>$</span><input id="csInput" inputmode="decimal" autocomplete="off" aria-label="Ставка"></label>
      <div class="hint" id="csHint"></div>
      <div class="btns"><button class="cta ghost" data-close>Отмена</button><button class="cta" id="csOk">Готово</button></div>`, (el) => {
      el.querySelector('[data-close]').onclick = closeSheet;
      const inp = $('csInput'); inp.focus();
      $('csOk').onclick = () => {
        const c = Math.round(parseFloat(inp.value.replace(',', '.')) * 100);
        let err = '';
        if (!(c >= min)) err = `Минимум ${usd(min)}`;
        else if (c > bal) err = 'Больше, чем на балансе';
        else if (c > cap) err = `Лимит вашего уровня — ${usd(cap)}`;
        if (err) { $('csHint').textContent = err; $('csHint').className = 'hint err'; $('csBox').classList.add('err'); haptic('error'); return; }
        state.customStake[state.mode] = c; state.stake[state.mode] = STAKES.length - 1;
        closeSheet(); renderLobby();
      };
    });
  }

  // Перед первой игрой на деньги — правила честной игры. Принять нужно один раз (сервер это помнит).
  function fairplayGate() {
    return new Promise((resolve) => {
      let done = false;
      const orig = closeSheet;   // закрыли шторку любым способом — значит «не сейчас»
      const finish = (v) => { if (!done) { done = true; closeSheet = orig; resolve(v); } };
      closeSheet = function () { orig(); finish(false); };
      const lim = state.me && state.me.limits, pct = lim && lim.commission_bps != null ? lim.commission_bps / 100 : 10;
      sheet(`<div class="fp-gate"><div class="fp-ic">🛡</div><h3>Перед игрой на деньги</h3>
        <p>Здесь играют на настоящие деньги, поэтому правила строгие.</p>
        <div class="fp-rules">
          <div><b>Играйте только сами.</b><span>Нельзя: шахматные движки и подсказки, помощь другого человека, второй аккаунт, договорные партии.</span></div>
          <div><b>Каждую партию проверяем.</b><span>Ходы сверяет движок и античит. Выигрыш может задержаться на проверку.</span></div>
          <div class="bad"><b>Если поймаем — бан навсегда.</b><span>Выигрыши вернутся соперникам, баланс изымается.</span></div>
          <div><b>Комиссия — ${pct}% банка.</b><span>Остальное получает победитель.</span></div>
        </div>
        <label class="fp-check"><input type="checkbox" id="fpAge"><span>Мне есть 18 лет</span></label>
        <label class="fp-check"><input type="checkbox" id="fpOk"><span>Буду играть честно и принимаю <a href="/terms" id="fpTerms">условия игры</a></span></label></div>
        <div class="btns"><button class="cta ghost" id="fpNo">Не сейчас</button><button class="cta" id="fpYes" disabled>Принимаю</button></div>`, (el) => {
        el.classList.add('tall');
        const yes = el.querySelector('#fpYes');
        const age = el.querySelector('#fpAge'), ok = el.querySelector('#fpOk');
        age.onchange = ok.onchange = () => { yes.disabled = !(age.checked && ok.checked); haptic('select'); };
        el.querySelector('#fpNo').onclick = () => closeSheet();
        yes.onclick = async () => {
          yes.disabled = true;
          const r = await api('/api/app/fairplay/ack', { adult: age.checked, terms: ok.checked });
          if (!r.ok) { yes.disabled = false; toast(errText(r)); return; }
          if (state.me) state.me.fairplay_ack = true;
          haptic('ok'); finish(true); orig();
        };
      });
    });
  }
  // Вызов API игры на деньги: если сервер просит принять правила — показываем экран и повторяем
  async function apiMoney(path, body) {
    const r = await api(path, body);
    if (r.ok || r.error !== 'fairplay_ack_required') return r;
    if (!(await fairplayGate())) return { ok: true, cancelled: true };
    return api(path, body);
  }

  $('modeCta').addEventListener('click', async () => {
    const m = state.mode, mode = MODES[m], tc = mode.opts[state.opt[m]][0];
    const btn = $('modeCta'); btn.disabled = true; haptic('medium');
    try {
      if (m === 1) {
        const r = await api('/api/app/bot', { tc, level: prefs.botLevel || 3 });
        if (!r.ok) return toast(errText(r));
        location.href = r.url;
      } else if (m === 0) {
        const r = await apiMoney('/api/app/search', { tc, stake_cents: stakeCents(0) });
        if (r.cancelled) return;
        if (!r.ok) return toast(errText(r));
        state.searchStarted = Date.now();
        go('search'); applyStatus(r);
      } else {
        await createInvite(tc, stakeCents(2));
      }
    } finally { btn.disabled = false; }
  });

  async function createInvite(tc, stake) {
    let r = await apiMoney('/api/app/invite', { tc, stake_cents: stake });
    if (r.cancelled) return;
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
      const sr = r.search;
      $('searchSub').innerHTML = `${esc(tc)} · ${r.stake_cents ? 'ставка ' + usd(r.stake_cents) : 'без ставки'}` +
        (sr ? (sr.money ? `<br>на деньги — только близкая сила: ELO ${sr.elo_from}–${sr.elo_to}`
          : `<br>${sr.any ? 'ищем соперника любого уровня' : `ищем уровень ${sr.from}–${sr.to}`} ${lvIcon(sr.level)}`) : '');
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
      $('vsOppName').innerHTML = esc(r.opponent.name) + vb(r.opponent.badge) + lv(r.opponent);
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
  let topScope = 'season';
  LOADERS.top = async () => {
    document.querySelectorAll('#topTabs button').forEach((b) => b.setAttribute('aria-selected', b.dataset.scope === topScope));
    const r = await api('/api/app/top?scope=' + topScope);
    if (!r.ok) return toast(errText(r));
    const p = r.players;
    $('topSeason').textContent = r.season ? `Сезон ${r.season.number} · до конца ${r.season.days_left} дн.` + (topScope === 'season' ? ' · в таблице — кто прошёл калибровку' : '') : '';
    const grads = ['linear-gradient(160deg,#FFF3C4 0%,#F2C35A 45%,#9C6A12 100%)', 'var(--piece)', 'linear-gradient(160deg,#FFD8C2 0%,#D98A5B 45%,#7A3F1E 100%)'];
    const glyph = ['♚', '♛', '♜'], h = [176, 150, 136], size = [64, 52, 46];
    $('podium').innerHTML = [1, 0, 2].filter((i) => p[i]).map((i, k) =>
      `<div class="pod" style="height:${h[i]}px;animation-delay:${k * 0.08}s"><div class="g" style="font-size:${size[i]}px;background-image:${grads[i]}">${glyph[i]}</div>` +
      `<b>${esc(p[i].name)}${vb(p[i].badge) + lv(p[i])}</b><span>${p[i].elo}</span><i>${i + 1}</i></div>`).join('');
    $('topList').dataset.empty = p.length ? '' : 'Пока никто не сыграл';
    $('topList').innerHTML = p.slice(3).map((x, i) =>
      `<div class="li"><span class="place">${i + 4}</span><span class="avatar${x.me ? ' me' : ''}">${esc(initials(x.name))}</span>` +
      `<span class="grow">${esc(x.name)}${vb(x.badge) + lv(x)}</span><span class="val">${x.elo}</span></div>`).join('');
    $('topMe').innerHTML = `<span>#${r.me.position}</span><span class="avatar me">${esc(initials(state.me && state.me.name))}</span><span class="grow">Вы${state.me ? lvIcon(state.me.calibration ? null : state.me.level.level, state.me.calibration ? state.me.calibration.played : null) : ''}</span><span>${r.me.elo}</span>`;
  };
  $('topTabs').addEventListener('click', (e) => { const b = e.target.closest('button'); if (!b) return; topScope = b.dataset.scope; haptic('select'); LOADERS.top(); });

  // ---------------------------------------------------------------- 08 кошелёк
  let walMode = 'deposit', walMsg = null;
  const TX_KIND = { deposit: ['Пополнение', '♜'], withdraw: ['Вывод', '♝'], stake_lock: ['Ставка в партии', '♟︎'],
    stake_release: ['Возврат ставки', '♝'], stake_loss: ['Проигрыш ставки', '♞'], game_win: ['Выигрыш', '♚'],
    tournament_lock: ['Взнос в турнир', '🏆'], tournament_refund: ['Возврат взноса', '🏆'], tournament_entry: ['Взнос списан (был заморожен)', '🏆'],
    tournament_prize: ['Приз турнира', '🏆'], stake_refund: ['Возврат ставки: соперник нарушил правила', '↩'] };
  const TX_STATUS = { pending: 'ждёт оплаты или проверки', processing: 'выплачивается', approved: '', completed: '', rejected: 'отклонено', failed: 'ошибка', cancelled: 'отменено' };
  LOADERS.wallet = async () => {
    renderWallet();
    const [me, tx] = await Promise.all([loadMe(), api('/api/app/tx')]);
    if (me) renderWallet();
    if (!tx.ok) return;
    $('walHistory').dataset.empty = 'Операций пока нет';
    $('walHistory').innerHTML = tx.items.map((t) => {
      const k = TX_KIND[t.kind] || [t.kind, '♙'];
      const plus = ['deposit', 'stake_release', 'game_win', 'tournament_refund', 'tournament_prize', 'admin_credit', 'stake_refund'].includes(t.kind);
      if (t.kind === 'tournament_entry') return `<div class="li"><span class="glyph">🏆</span><span class="grow">${esc(TX_KIND.tournament_entry[0])}<small>${esc(t.at ? new Date(t.at).toLocaleString('ru-RU', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }) : '')}</small></span><span class="val">${usd(t.amount_cents)}</span></div>`;
      const when = t.at ? new Date(t.at).toLocaleString('ru-RU', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }) : '';
      const st = t.kind === 'game_win' && t.status === 'pending' ? 'на проверке' : TX_STATUS[t.status] !== undefined ? TX_STATUS[t.status] : t.status;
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
    const tr = me && me.trust;
    $('walLocked').textContent = (me && me.held_cents ? `Выигрыш на проверке: ${usd(me.held_cents)} · ` : '') +
      (me && me.locked_cents ? `Заморожено: ${usd(me.locked_cents)} · ` : '') +
      (tr ? `Можно вывести: ${usd(tr.withdrawable_cents)}` + (tr.wager_left_cents ? ` · Осталось отыграть: ${usd(tr.wager_left_cents)}` : '') : 'В ставках сейчас ничего');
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
    const tr = state.me && state.me.trust;
    if (tr && walMode === 'withdraw' && !err && cents > tr.withdrawable_cents) err = `Сначала отыграйте ${usd(tr.wager_left_cents)} в партиях`;
    if (tr && walMode === 'withdraw' && !err && cents > tr.limits.withdraw_tx) err = `Не больше ${usd(tr.limits.withdraw_tx)} за раз`;
    if (tr && walMode === 'deposit' && !err && tr.deposit_left_cents != null && cents > tr.deposit_left_cents) err = `Сегодня можно пополнить ещё ${usd(tr.deposit_left_cents)}`;
    const ok = !err && cents >= min;
    const crypto = state.me && state.me.crypto;
    const hint = walMsg || err || (walMode === 'deposit'
      ? (crypto ? 'Оплата в @CryptoBot: USDT, TON или BTC. Баланс пополнится сам' : 'Бот пришлёт счёт к оплате в чат')
      : (crypto ? 'Выплата в USDT на ваш @CryptoBot. Небольшие суммы — сразу' : 'Сумма замораживается, администратор свяжется для выплаты'));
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
    const r = await (walMode === 'deposit' ? apiMoney : api)('/api/app/' + walMode, { cents });
    if (r.cancelled) { validateWallet(); return; }
    if (!r.ok) { toast(errText(r)); haptic('error'); validateWallet(); return; }
    haptic('ok');
    if (walMode === 'deposit' && r.pay_url) {
      walMsg = 'Счёт открыт в @CryptoBot. Оплатите — баланс пополнится сам';
      openPayLink(r.pay_url); watchDeposit(r.txid);
    } else if (walMode === 'deposit') walMsg = 'Заявка создана — счёт придёт в чат с ботом';
    else if (r.status === 'completed') walMsg = `Отправлено ${usd(cents)} на ваш @CryptoBot`;
    else if (r.status === 'review') walMsg = 'Вывод на проверке у администратора, сумма заморожена';
    else walMsg = 'Заявка на вывод принята, сумма заморожена';
    $('walAmount').value = '';
    loadMe(); LOADERS.wallet();
  });
  function openPayLink(url) {
    if (tg && url.startsWith('https://t.me/') && tg.openTelegramLink) tg.openTelegramLink(url);
    else if (tg && tg.openLink) tg.openLink(url); else window.open(url, '_blank');
  }
  // Ждём оплату счёта: вебхук или сверка зачислят баланс, приложение покажет это само
  let depWatch = null;
  function watchDeposit(txid) {
    clearInterval(depWatch);
    const until = Date.now() + 15 * 60 * 1000;
    depWatch = setInterval(async () => {
      if (Date.now() > until) { clearInterval(depWatch); return; }
      const s = await api(`/api/app/deposit/${txid}`);
      if (!s.ok || s.status === 'pending') return;
      clearInterval(depWatch);
      if (s.status === 'completed') { haptic('ok'); toast(`Баланс пополнен на ${usd(s.cents)}`); walMsg = null; await loadMe(); if (state.screen === 'wallet') LOADERS.wallet(); }
      else if (s.status === 'cancelled') { walMsg = 'Счёт истёк — создайте новый'; if (state.screen === 'wallet') validateWallet(); }
    }, 4000);
  }

  // ---------------------------------------------------------------- 09 профиль
  const TOGGLES = [['sound', 'Звуки', 'ход, взятие, шах, мало времени и конец партии'], ['haptics', 'Вибрация', 'отклик Telegram на ход и выбор'], ['autoQueen', 'Автоферзь', 'превращение пешки без выбора фигуры']];
  LOADERS.profile = async () => {
    renderProfile();
    if (await loadMe()) renderProfile();
  };
  function renderProfile() {
    const me = state.me;
    $('profAv').textContent = initials(me && me.name);
    $('profName').innerHTML = me ? esc(me.name) + vb(me.trust && me.trust.badge) + (me.level ? lvIcon(me.calibration ? null : me.level.level, me.calibration ? me.calibration.played : null) : '') : '';
    renderSeason(me);
    renderTrust(me);
    renderFair(me);
    $('profSub').textContent = me ? `Лига ${me.rating_pool}` : '';
    const L = me && me.level, cal = me && me.calibration;
    $('profLv').innerHTML = L ? lvIcon(cal ? null : L.level, cal ? cal.played : null, true) : '';
    $('profElo').textContent = !me ? '—' : cal ? 'Калибровка' : me.elo;
    $('profPos').textContent = !me ? '' : cal ? `сыграно ${cal.played} из ${cal.of} — рейтинг откроется после 10-й партии`
      : `${L.level} уровень · #${me.position} из ${me.players}`;
    $('profBar').innerHTML = L && !cal ? (L.next_at ? `<div class="lv-bar"><i style="width:${Math.round(L.progress * 100)}%;background:${lvColor(L.level)}"></i></div>` +
      `<div class="muted-s">до ${L.level + 1} уровня — ${L.to_next} ELO</div>` : '<div class="muted-s">Высший, 10 уровень</div>') : '';
    const wr = me && me.games ? Math.round((me.wins / me.games) * 100) + '%' : '—';
    $('profStats').innerHTML = `<div><b>${me ? me.games : '—'}</b><span>партий</span></div><div><b>${wr}</b><span>побед</span></div>` +
      `<div><b>${me ? me.win_streak : '—'}</b><span>серия побед</span></div>`;
    const toggles = canFullscreen() ? TOGGLES.concat([['fullscreen', 'Полный экран', 'на компьютере открывать игру на весь экран']]) : TOGGLES;
    $('profToggles').innerHTML = toggles.map((t) =>
      `<button class="switch-row" role="switch" data-k="${t[0]}" aria-checked="${!!prefs[t[0]]}"><span><b>${t[1]}</b><small>${t[2]}</small></span><span class="sw"></span></button>`).join('');
    $('profSet').textContent = SETS.find((s) => s.id === prefs.pieceSet).name;
    const bot = me && me.bot_username;
    $('profLinks').innerHTML = bot ? ['support', 'tos', 'community'].map((c, i) =>
      c === 'tos' ? '<a href="/terms">Условия игры</a>' : c === 'support' ? '<button data-go="support">Поддержка</button>' :
      `<button data-cmd="${c}">${['Поддержка', '', 'Сообщество'][i]}</button>`).join('') : '<a href="/terms">Условия игры</a>';
  }
  function renderSeason(me) {
    const s = me && me.season; if (!s) { $('profSeason').innerHTML = ''; return; }
    const aw = (me.awards || []).map((a) => `<span class="award ${esc(a.code)}">${esc(a.title)}</span>`).join('');
    const hist = (me.season_history || []).map((h) => `<div class="li"><span class="place">${h.place}</span><span class="grow">Сезон ${h.number}` +
      `<small>${h.games} партий · ${h.wins} побед · пик ${h.peak_elo}</small></span>${lvIcon(h.level_end)}<span class="val">${h.elo_end}</span></div>`).join('');
    $('profSeason').innerHTML = `<div class="label">СЕЗОН ${s.number}</div><div class="season-card">` +
      `<div class="season-row"><div><b>${s.days_left}</b><span>дней до конца</span></div><div><b>${s.games}</b><span>партий</span></div>` +
      `<div><b>${s.wins}</b><span>побед</span></div><div><b>${s.peak}</b><span>пик ELO</span></div></div>` +
      `<small>В конце сезона рейтинг мягко сбрасывается к 1000 (чем активнее и лучше играли — тем меньше), затем 10 калибровочных партий. Топ-3 и топ-10 получают значки.</small></div>` +
      (aw ? `<div class="label">НАГРАДЫ</div><div class="awards">${aw}</div>` : '') +
      (hist ? `<div class="label">ПРОШЛЫЕ СЕЗОНЫ</div><div class="list">${hist}</div>` : '');
  }
  // Честная игра: публичная статистика банов (без имён) и баннер, если аккаунт заблокирован за читы
  let fairCache = null;
  async function renderFair(me) {
    const banned = me && me.ban_kind === 'cheat';
    const draw = (f) => {
      const w = f && f.week, a = f && f.all;
      $('profFair').innerHTML = (banned ? `<div class="fair-ban">⛔️ <b>Аккаунт заблокирован за нечестную игру.</b>` +
          `<span>Выигрыши возвращены соперникам, баланс изъят. Если это ошибка — <button data-go="support">напишите в поддержку</button>.</span></div>` : '') +
        (f ? `<div class="label">ЧЕСТНАЯ ИГРА</div><div class="fair-card"><div class="fair-nums">` +
          `<div><b>${w.banned}</b><span>заблокировано<br>за неделю</span></div>` +
          `<div><b>${usd(w.refunded_cents)}</b><span>возвращено<br>игрокам</span></div>` +
          `<div><b>${f.money_games}</b><span>партий на деньги<br>проверено</span></div></div>` +
          `<p>Каждую партию на деньги проверяет движок. Читер теряет баланс и аккаунт навсегда, а его соперники получают ставки назад.` +
          (a.banned ? ` Всего с запуска заблокировано ${a.banned}, возвращено ${usd(a.refunded_cents)}.` : '') + `</p></div>` : '');
    };
    draw(fairCache);
    const f = await api('/api/app/fairplay');
    if (f && f.ok) { fairCache = f; draw(f); }
  }
  function renderTrust(me) {
    const t = me && me.trust; if (!t) { $('profTrust').innerHTML = ''; return; }
    const lim = t.limits, cap = (v) => v == null ? 'без лимита' : usd(v);
    const steps = t.checklist.map((c) => `<div class="li ${c.optional ? 'opt' : ''}"><span class="tick ${c.optional ? 'gold' : ''} ${c.done ? 'on' : ''}">${c.done ? '✓' : c.optional ? '★' : ''}</span>` +
      `<span class="grow">${esc(c.text)}${c.progress && !c.done ? ` <small>${esc(c.progress)}</small>` : ''}</span>` +
      (c.key === 'phone' && !c.done ? '<button class="mini-btn" id="trPhone">Подтвердить</button>' : '') + '</div>').join('');
    $('profTrust').innerHTML = `<div class="label">ВЕРИФИКАЦИЯ</div><div class="trust-card ${t.badge || ''}">` +
      `<div class="trust-head">${t.badge ? vb(t.badge) : '<span class="vb grey">✔</span>'}<b>${esc(t.tier_name)}</b>` +
      `<small>${t.badge ? 'повышенные лимиты, соперники — только с галочкой' : 'выполните шаги — галочка появится сама'}</small></div>` +
      (t.badge === 'admin' ? '' : `<div class="list">${steps}</div>`) +
      `<div class="rows"><div><span>Пополнение в сутки</span><b>${cap(lim.deposit_day_effective)}</b></div>` +
      `<div><span>Ставка в партии</span><b>до ${usd(lim.stake_max)}</b></div>` +
      `<div><span>Вывод за раз · в сутки</span><b>${usd(lim.withdraw_tx)} · ${usd(lim.withdraw_day)}</b></div></div>` +
      `<button class="row-link" id="trSelf"><span>Личный лимит пополнений</span><span class="muted-s">${t.self_limit_cents != null ? usd(t.self_limit_cents) + ' в сутки' : 'не задан'}</span></button></div>`;
    const ph = document.getElementById('trPhone');
    if (ph) ph.onclick = () => {
      if (!(tg && tg.requestContact)) { toast('Обновите Telegram, чтобы подтвердить номер'); return; }
      tg.requestContact((shared) => {
        if (!shared) return;
        toast('Номер отправлен — проверяем…'); setTimeout(async () => { await loadMe(); renderProfile(); }, 2500);
      });
    };
    document.getElementById('trSelf').onclick = () => selfLimitSheet(t);
  }
  function selfLimitSheet(t) {
    sheet(`<h3>Личный лимит пополнений</h3><p>Сколько вы можете пополнить за сутки. Уменьшить лимит можно сразу, увеличить или снять — через 24 часа.</p>` +
      (t.self_limit_next_at ? `<p class="muted-s">Изменение вступит в силу ${esc(new Date(t.self_limit_next_at).toLocaleString('ru-RU'))}</p>` : '') +
      `<label class="amount"><span>$</span><input id="slIn" inputmode="decimal" value="${t.self_limit_cents != null ? (t.self_limit_cents / 100) : ''}" placeholder="без лимита"></label>` +
      `<div class="btns"><button class="cta ghost" id="slOff">Снять лимит</button><button class="cta" id="slOk">Сохранить</button></div>`, (el) => {
      const save = async (cents) => {
        const r = await api('/api/app/limits/self', { cents });
        if (!r.ok) { toast(errText(r)); return; }
        haptic('ok'); closeSheet(); toast(r.applied === 'now' ? 'Лимит действует сразу' : 'Изменение вступит в силу через 24 часа');
        await loadMe(); renderProfile();
      };
      el.querySelector('#slOk').onclick = () => { const v = el.querySelector('#slIn').value.trim(); save(v ? Math.round(parseFloat(v.replace(',', '.')) * 100) : null); };
      el.querySelector('#slOff').onclick = () => save(null);
    });
  }
  $('profToggles').addEventListener('click', (e) => {
    const r = e.target.closest('.switch-row'); if (!r) return;
    prefs[r.dataset.k] = !prefs[r.dataset.k]; savePrefs(); haptic('select'); renderProfile();
    if (r.dataset.k === 'fullscreen') applyFullscreen();
    if (r.dataset.k === 'sound' && prefs.sound && window.ChessSound) { window.ChessSound.unlock(); setTimeout(() => window.ChessSound.play('move'), 60); }
  });
  $('profLinks').addEventListener('click', (e) => {
    const b = e.target.closest('button[data-cmd]'); if (!b || !state.me) return;
    // Команда бота открывается в чате: /community
    const url = `https://t.me/${state.me.bot_username}`;
    toast(`Откроется чат с ботом — отправьте /${b.dataset.cmd}`);
    if (tg && tg.openTelegramLink) tg.openTelegramLink(url);
  });

  // ---------------------------------------------------------------- жалоба на партию (игрок)
  async function reportSheet() {
    sheet('<p>Загружаем ваши партии…</p>');
    const r = await api('/api/app/report/games');
    if (!r.ok) { closeSheet(); toast(errText(r)); return; }
    if (!r.items.length) {
      sheet('<h3>Жалоба на партию</h3><p>Пожаловаться можно на партию с живым соперником. Таких партий у вас пока нет.</p>' +
        '<div class="btns one"><button class="cta ghost" id="rpClose">Понятно</button></div>', (el) => { el.querySelector('#rpClose').onclick = closeSheet; });
      return;
    }
    const rows = r.items.map((g, i) => {
      const o = OUTCOME[g.outcome] || [g.outcome, ''];
      const off = g.reported || g.opponent_cheat;
      return `<button class="li tap" data-i="${i}"${off ? ' disabled' : ''}><span class="grow"><span class="${o[1]}">${o[0]}</span> · ${esc(g.opponent)}` +
        `<small>${esc(g.tc)}${g.stake_cents ? ' · ' + usd(g.stake_cents) : ''} · ${esc(fmtWhen(g.at))}</small></span>` +
        (g.opponent_cheat ? '<span class="tag bad">наказан<br>за читы</span>' : g.reported ? '<span class="tag">отправлена</span>' : '') + '</button>';
    }).join('');
    sheet(`<h3>Жалоба на партию</h3><p>Выберите партию. Жалобу разберёт администратор, результат придёт в чат с ботом.</p>` +
      `<div class="list">${rows}</div>`, (el) => {
      el.classList.add('tall');
      el.querySelector('.list').onclick = (e) => {
        const b = e.target.closest('.li.tap'); if (!b || b.disabled) return;
        haptic('select'); reportFormSheet(r.items[+b.dataset.i], r.reasons);
      };
    });
  }
  function reportFormSheet(g, reasons) {
    let reason = '';
    const opts = Object.entries(reasons).map(([k, v]) => `<button class="li tap pick" data-r="${k}"><span class="grow">${esc(v)}</span><span class="tick"></span></button>`).join('');
    sheet(`<h3>Что случилось?</h3><p>Партия с ${esc(g.opponent)} · ${esc(fmtWhen(g.at))}<br><span class="muted-s">ID ${esc(g.match_id)}</span></p>` +
      `<div class="list" id="rpReasons">${opts}</div>` +
      `<textarea id="rpText" maxlength="500" placeholder="Подробности: на каком ходу, что заметили (необязательно)"></textarea>` +
      `<div class="btns"><button class="cta ghost" id="rpBack">Назад</button><button class="cta" id="rpSend" disabled>Отправить</button></div>`, (el) => {
      el.querySelector('#rpReasons').onclick = (e) => {
        const b = e.target.closest('.pick'); if (!b) return;
        reason = b.dataset.r; haptic('select'); el.querySelector('#rpText').classList.remove('err');
        el.querySelectorAll('.pick').forEach((x) => x.setAttribute('aria-selected', String(x === b)));
        el.querySelector('#rpText').placeholder = reason === 'other' ? 'Опишите, что произошло (обязательно)' : 'Подробности: на каком ходу, что заметили (необязательно)';
        el.querySelector('#rpSend').disabled = false;
      };
      el.querySelector('#rpText').oninput = (e) => e.target.classList.remove('err');
      el.querySelector('#rpBack').onclick = g.direct ? closeSheet : reportSheet;
      el.querySelector('#rpSend').onclick = async () => {
        const details = el.querySelector('#rpText').value.trim();
        if (reason === 'other' && !details) { el.querySelector('#rpText').classList.add('err'); haptic('error'); return; }
        el.querySelector('#rpSend').disabled = true;
        const r = await api('/api/app/report', { match_id: g.match_id, reason, details });
        if (!r.ok) { el.querySelector('#rpSend').disabled = false; toast(errText(r)); haptic('error'); return; }
        haptic('ok'); closeSheet(); toast('Жалоба отправлена. Ответ придёт в чат с ботом'); if (state.screen === 'support') LOADERS.support();
      };
    });
  }
  // Жалоба прямо с партии: ID и соперник подставляются сами
  async function reportGame(mid) {
    const [l, g] = await Promise.all([api('/api/app/report/games'), api('/api/app/games/' + encodeURIComponent(mid))]);
    if (!l.ok || !g.ok) { toast('Партия не найдена'); return; }
    if (g.is_bot) { ticketSheet(mid, 'game'); return; }
    const it = l.items.find((x) => x.match_id === mid);
    if (it && it.reported) { toast('Вы уже жаловались на эту партию'); go('support'); return; }
    reportFormSheet({ match_id: mid, opponent: g.opponent, at: g.at, direct: true }, l.reasons);
  }
  async function copyText(t, done) { try { await navigator.clipboard.writeText(t); toast(done); haptic('ok'); } catch (e) { toast(t); } }
  // Файл партии присылает бот: внутри Telegram скачать файл со страницы нельзя
  async function gameFile(mid, btn, admin) {
    btn.disabled = true;
    const r = await api(`/api/app/${admin ? 'admin/' : ''}games/${encodeURIComponent(mid)}/file`, {});
    btn.disabled = false;
    if (!r.ok) { toast(r.error === 'not_found' ? 'Партия не найдена' : errText(r)); return; }
    haptic('ok');
    sheet(`<h3>${r.sent ? 'Файл в чате с ботом' : 'Бот не смог прислать файл'}</h3><p>${r.sent ? `Бот прислал game-${esc(mid)}.pgn. Его открывает любая шахматная программа.` : 'Откройте чат с ботом и нажмите «Старт», потом повторите. Или скопируйте текст партии.'}</p>` +
      `<p class="quote pgn">${esc(r.pgn)}</p><div class="btns"><button class="cta ghost" id="pgNo">Закрыть</button><button class="cta" id="pgCopy">Скопировать текст</button></div>`, (el) => {
      el.querySelector('#pgNo').onclick = () => closeSheet();
      el.querySelector('#pgCopy').onclick = () => copyText(r.pgn, 'Партия скопирована');
    });
  }

  // ---------------------------------------------------------------- поддержка
  const SUP = { open: ['ждёт ответа', ''], answered: ['есть ответ', 'ok'], closed: ['закрыто', ''] };
  const REP = { open: 'на рассмотрении', confirmed: 'нарушение подтверждено', dismissed: 'нарушений не найдено' };
  const FAQ = [
    ['Выиграл, а денег нет на балансе', 'Каждую партию на деньги сначала проверяет движок. Обычно это несколько минут. Если за час проверка не закончилась, выигрыш смотрит администратор. Сумма видна в кошельке.'],
    ['Где взять ID партии', 'ID подставляется сам, когда вы выбираете партию. Посмотреть его можно внизу экрана партии: меню → «Мои партии» → нужная партия.'],
    ['Соперник играл с подсказками', 'Нажмите «Пожаловаться на соперника» и выберите партию. Если читы подтвердятся, проигранные этому игроку ставки вернутся вам.'],
  ];
  LOADERS.support = async () => {
    const r = await api('/api/app/support');
    if (!r.ok) { toast(errText(r)); return; }
    $('supList').innerHTML = r.tickets.map((t) => `<button class="li tap" data-tid="${t.id}"><span class="grow">${esc(t.topic)} · #${t.id}<small>${esc(t.last)}</small><small>${esc(fmtWhen(t.at))}</small></span>` +
      `<span class="tag ${t.unread ? 'new' : ''}">${t.unread ? 'новый ответ' : SUP[t.status][0]}</span></button>`).join('') +
      r.reports.map((x) => `<div class="li"><span class="grow">Жалоба на ${esc(x.opponent)}<small>${esc(x.reason)} · партия ${esc(x.match_id)}</small><small class="wrap">${REP[x.status] || ''}${x.resolution ? '. ' + esc(x.resolution) : ''}</small></span></div>`).join('');
    $('supFaq').innerHTML = FAQ.map((f) => `<details><summary>${f[0]}</summary><p>${f[1]}</p></details>`).join('');
    sup.topics = r.topics;
  };
  const sup = { topics: {} };
  $('supNew').addEventListener('click', () => { haptic('select'); ticketSheet(); });
  $('supReport').addEventListener('click', () => { haptic('select'); reportSheet(); });
  $('supList').addEventListener('click', (e) => { const b = e.target.closest('[data-tid]'); if (b) { haptic('select'); threadSheet(+b.dataset.tid); } });
  async function ticketSheet(mid, topic) {
    if (!Object.keys(sup.topics).length) { const r = await api('/api/app/support'); if (r.ok) sup.topics = r.topics; }
    const l = await api('/api/app/games?page=0'), items = l.ok ? l.items : [];
    if (mid && !items.some((g) => g.match_id === mid)) items.unshift({ match_id: mid, opponent: 'партия', at: null, tc: '' });
    let pick = topic || '';
    const opts = Object.entries(sup.topics).map(([k, v]) => `<button class="chip-t" data-t="${k}" aria-selected="${k === pick}">${esc(v)}</button>`).join('');
    sheet(`<h3>Написать в поддержку</h3><p>О чём вопрос?</p><div class="topics">${opts}</div>` +
      `<label class="pick-g">Партия<select id="tkGame"><option value="">Не про партию</option>${items.map((g) => `<option value="${esc(g.match_id)}"${g.match_id === mid ? ' selected' : ''}>${esc(g.at ? fmtWhen(g.at) + ' · ' + g.opponent : g.match_id)} · ${esc(g.match_id)}</option>`).join('')}</select></label>` +
      `<textarea id="tkText" maxlength="1500" rows="4" placeholder="Что случилось и чего вы ожидали"></textarea>` +
      `<div class="btns"><button class="cta ghost" id="tkNo">Отмена</button><button class="cta" id="tkOk">Отправить</button></div>`, (el) => {
      el.classList.add('tall');
      const tx = el.querySelector('#tkText');
      el.querySelector('.topics').onclick = (e) => {
        const b = e.target.closest('[data-t]'); if (!b) return;
        pick = b.dataset.t; haptic('select'); el.querySelectorAll('.chip-t').forEach((x) => x.setAttribute('aria-selected', String(x === b)));
      };
      tx.oninput = () => tx.classList.remove('err');
      el.querySelector('#tkNo').onclick = () => closeSheet();
      el.querySelector('#tkOk').onclick = async (e) => {
        const text = tx.value.trim(), ok = e.currentTarget;
        if (text.length < 3) { tx.classList.add('err'); haptic('error'); return; }
        ok.disabled = true;
        const r = await api('/api/app/support', { topic: pick || 'other', text, match_id: el.querySelector('#tkGame').value });
        if (!r.ok) { ok.disabled = false; toast(errText(r)); haptic('error'); return; }
        haptic('ok'); closeSheet(); toast(`Обращение #${r.id} отправлено`); go('support');
      };
    });
  }
  // Переписка: одна и та же для игрока и админа
  async function threadSheet(id, admin) {
    const url = `/api/app/${admin ? 'admin/' : ''}support/${id}`, t = await api(url);
    if (!t.ok) { toast('Обращение не найдено'); return; }
    if (!admin && t.unread) { loadMe(); if (state.screen === 'support') LOADERS.support(); }
    sheet(`<h3>${esc(t.topic)} · #${t.id}</h3>` + (admin ? `<p>${esc(t.user)} · ID ${esc(t.user_id)}</p>` : '') +
      (t.match_id ? `<button class="mini-btn" id="thGame">Партия ${esc(t.match_id)}</button> ` : '') + (admin ? '<button class="mini-btn" id="thUser">Досье игрока</button>' : '') +
      `<div class="thread">${t.messages.map((m) => `<div class="${m.admin === !!admin ? 'me' : ''}"><p>${esc(m.text)}</p><small>${m.admin ? 'поддержка' : admin ? 'игрок' : 'вы'} · ${esc(fmtWhen(m.at))}</small></div>`).join('')}</div>` +
      `<textarea id="thText" maxlength="1500" rows="3" placeholder="${admin ? 'Ответ игроку' : t.status === 'closed' ? 'Обращение закрыто. Напишите, чтобы открыть снова' : 'Дописать'}"></textarea>` +
      `<div class="btns"><button class="cta ghost" id="thNo">${admin && t.status !== 'closed' ? 'Закрыть вопрос' : 'Назад'}</button><button class="cta" id="thOk">${admin ? 'Ответить' : 'Отправить'}</button></div>`, (el) => {
      el.classList.add('tall');
      const tx = el.querySelector('#thText'), box = el.querySelector('.thread'); box.scrollTop = box.scrollHeight;
      const g = el.querySelector('#thGame'); if (g) g.onclick = () => { if (admin) gameAdminSheet(t.match_id); else { closeSheet(); state.gameAdmin = null; state.game = t.match_id; go('game'); } };
      if (admin) el.querySelector('#thUser').onclick = () => dossierSheet(t.user_id);
      const post = async (close) => {
        const text = tx.value.trim();
        if (!text && !close) { tx.classList.add('err'); haptic('error'); return; }
        el.querySelectorAll('.cta').forEach((b) => { b.disabled = true; });
        const r = await api(url, { text, close });
        if (!r.ok) { el.querySelectorAll('.cta').forEach((b) => { b.disabled = false; }); toast(errText(r)); return; }
        haptic('ok');
        if (admin) { closeSheet(); toast(close && !text ? 'Вопрос закрыт' : r.sent === false ? 'Ответ виден в приложении, но бот у игрока заблокирован' : 'Ответ отправлен'); loadAdmList(); loadAdmOverview(); }
        else { threadSheet(id); if (state.screen === 'support') LOADERS.support(); }
      };
      tx.oninput = () => tx.classList.remove('err');
      el.querySelector('#thOk').onclick = () => post(false);
      el.querySelector('#thNo').onclick = () => { if (admin && t.status !== 'closed') post(true); else closeSheet(); };
    });
  }
  $('profReport').addEventListener('click', () => { haptic('select'); reportSheet(); });

  // ---------------------------------------------------------------- турниры
  const TOUR_STATUS = { registration: ['Регистрация', ''], running: ['Идёт', 'live'], finished: ['Завершён', 'done'], cancelled: ['Отменён', 'done'] };
  const fmtStart = (iso) => {
    const d = new Date(iso), mins = Math.round((d - Date.now()) / 60000);
    if (mins > 0 && mins < 60) return `через ${mins} мин`;
    return d.toLocaleString('ru-RU', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
  };
  LOADERS.tournaments = async () => {
    const r = await api('/api/app/tournaments');
    if (!r.ok) { toast(errText(r)); return; }
    $('tourList').innerHTML = r.items.map((t) => {
      const st = TOUR_STATUS[t.status] || [t.status, ''];
      const sub = t.status === 'registration' ? `старт ${esc(fmtStart(t.start_at))}` :
        t.status === 'finished' && t.winner ? `победитель ${esc(t.winner)}` : st[0].toLowerCase();
      return `<button class="tour-card" data-tour="${t.id}"><div class="tour-top"><b>${esc(t.title)}</b><span class="tag ${st[1]}">${st[0]}</span></div>` +
        `<div class="tour-meta"><span>${esc(t.tc_name)}</span>${t.league ? `<span class="lg-${t.league.code}">${esc(t.league.name)} · ${t.league.from}–${t.league.to} ур.</span>` : ''}${t.verified_only ? '<span>✔ только подтверждённые</span>' : ''}<span>взнос ${usd(t.entry_cents)}</span><span>${t.players}/${t.max_players}</span></div>` +
        `<div class="tour-bottom">${t.status === 'cancelled' ? '<span class="muted-s">взносы возвращены</span>' : `<span>Фонд <b>${usd(t.prize_pool_cents)}</b></span>`}<span class="muted-s">${sub}${t.joined ? ' · вы участвуете' : ''}</span></div></button>`;
    }).join('');
  };
  document.addEventListener('click', (e) => {
    const c = e.target.closest('[data-tour]'); if (!c) return;
    haptic('select'); state.tour = +c.dataset.tour; go('tournament');
  });
  let tourTimer = null;
  LOADERS.tournament = async () => {
    clearTimeout(tourTimer);
    if (!state.tour) { go('tournaments'); return; }
    const r = await api(`/api/app/tournaments/${state.tour}`);
    if (state.screen !== 'tournament') return;
    if (!r.ok) { toast(errText(r)); go('tournaments'); return; }
    renderTour(r);
    if (r.tournament.status === 'registration' || r.tournament.status === 'running')
      tourTimer = setTimeout(() => { if (state.screen === 'tournament') LOADERS.tournament(); }, 10000);
  };
  function renderTour(d) {
    const t = d.tournament, st = TOUR_STATUS[t.status] || [t.status, ''];
    $('topTitle').textContent = t.title;
    const p = d.prizes || {};
    $('tourHead').innerHTML = `<div class="stats"><div><b>${usd(t.prize_pool_cents)}</b><span>призовой фонд</span></div>` +
      `<div><b>${t.players}/${t.max_players}</b><span>участников</span></div><div><b>${usd(t.entry_cents)}</b><span>взнос</span></div></div>` +
      `<div class="tour-info"><span class="tag ${st[1]}">${st[0]}</span> ${esc(t.tc_name)} · олимпийская система · ` +
      (t.status === 'registration' ? `старт ${esc(fmtStart(t.start_at))}` : t.status === 'running' ? `${d.rounds.length ? esc(d.rounds[d.rounds.length - 1].name.toLowerCase()) : ''}` : '') +
      `<br><span class="muted-s">Призы: 1-е ${usd(p[1] || 0)}, 2-е ${usd(p[2] || 0)}${p[3] ? `, 3–4-е по ${usd(p[3])}` : ''}. Ничья — переигровка, неявка 5 минут — поражение.</span></div>`;
    let act = '';
    if (d.my_game) act = `<a class="cta" id="tourPlay" href="${esc(d.my_game.url)}">♟ Ваша партия: ${esc(d.my_game.round)} · ${esc(d.my_game.opponent)}</a>`;
    else if (t.status === 'registration' && t.joined) act = `<button class="cta ghost" id="tourLeave">Выйти из турнира (взнос вернётся)</button>`;
    else if (t.status === 'registration') {
      const me = state.me, lv = me && me.level ? me.level.level : null;
      const lg = t.league, outLg = lg && lv != null && (lv < lg.from || lv > lg.to);
      const fewGames = t.entry_cents > 0 && me && me.games < 20;
      const why = t.players >= t.max_players ? 'Мест нет' : outLg ? `Только ${lg.from}–${lg.to} уровень — у вас ${lv}`
        : fewGames ? `Нужно 20 партий — у вас ${me.games}` : '';
      act = `<button class="cta" id="tourJoin"${why ? ' disabled' : ''}>${why || `Записаться за ${usd(t.entry_cents)}`}</button>`;
    }
    else if (t.status === 'running' && t.joined) {
      const me = d.players.find((x) => state.me && x.id === state.me.id);
      act = me && me.status === 'eliminated' ? '<p class="muted-s tour-note">Вы выбыли. Можно следить за сеткой.</p>' : '<p class="muted-s tour-note">Ждём окончания партий круга — ссылка на следующую партию появится здесь и придёт в бот.</p>';
    }
    if (state.me && state.me.is_admin && (t.status === 'registration' || t.status === 'running'))
      act += `<div class="btns row-admin">${t.status === 'registration' ? '<button class="cta ghost" id="tourStart">Начать сейчас</button>' : ''}<button class="cta ghost danger-text" id="tourCancel">Отменить турнир</button></div>`;
    $('tourAction').innerHTML = act;
    if (t.status === 'registration' || !d.rounds.length) {
      $('tourBody').innerHTML = `<div class="label">УЧАСТНИКИ</div><div class="list" data-empty="Пока никто не записался">` +
        d.players.map((x, i) => `<div class="li"><span class="place">${i + 1}</span><span class="grow">${esc(x.name)}${vb(x.badge) + lv(x)}</span><span class="muted-s">${x.elo}</span></div>`).join('') + '</div>';
    } else {
      $('tourBody').innerHTML = `<div class="bracket">` + d.rounds.map((r) => `<div class="b-round"><div class="label">${esc(r.name.toUpperCase())}</div><div class="b-col">` +
        r.matches.map((m) => {
          const side = (s) => s ? `<div class="b-side ${m.winner === s.id ? 'win' : m.winner ? 'lose' : ''}"><span class="seed">${s.seed || ''}</span>${esc(s.name)}${vb(s.badge) + lv(s)}</div>` : '<div class="b-side bye">—</div>';
          const info = m.status === 'playing' ? `идёт${m.games ? ' · партия ' + (m.games + 1) : ''}` : (m.note || '');
          return `<div class="b-match ${m.status}">${side(m.a)}${side(m.b)}${info ? `<small>${esc(info)}</small>` : ''}</div>`;
        }).join('') + '</div></div>').join('') + '</div>' +
        (t.status === 'finished' ? `<div class="label">ПРИЗЁРЫ</div><div class="list">` + d.players.filter((x) => x.place).sort((a, b) => a.place - b.place)
          .map((x) => `<div class="li"><span class="place">${x.place === 1 ? '🏆' : x.place}</span><span class="grow">${esc(x.name)}${vb(x.badge) + lv(x)}</span><b class="pos">${usd(x.prize_cents)}</b></div>`).join('') + '</div>' : '');
    }
    const on = (id, fn) => { const el = document.getElementById(id); if (el) el.onclick = fn; };
    on('tourJoin', () => tourAct('join', `Взнос ${usd(t.entry_cents)} заморожен. До старта можно выйти — деньги вернутся.`));
    on('tourLeave', () => tourAct('leave', 'Вы вышли из турнира, взнос вернулся на баланс'));
    on('tourStart', () => tourAct('admin/start', 'Турнир запущен'));
    on('tourCancel', () => sheet(`<h3>Отменить «${esc(t.title)}»?</h3><p>Всем участникам вернутся взносы. Отменить отмену нельзя.</p>` +
      `<div class="btns"><button class="cta ghost" id="tcNo">Назад</button><button class="cta danger" id="tcYes">Отменить турнир</button></div>`, (el) => {
      el.querySelector('#tcNo').onclick = closeSheet;
      el.querySelector('#tcYes').onclick = () => { closeSheet(); tourAct('admin/cancel', 'Турнир отменён, взносы возвращены'); };
    }));
    const play = document.getElementById('tourPlay');
    if (play) play.onclick = () => haptic('ok');
  }
  async function tourAct(kind, okText) {
    const path = kind.startsWith('admin/') ? `/api/app/admin/tournaments/${state.tour}/${kind.slice(6)}` : `/api/app/tournaments/${state.tour}/${kind}`;
    const r = await apiMoney(path, {});
    if (r.cancelled) return;
    if (!r.ok) { haptic('error'); toast(errText(r)); return; }
    haptic('ok'); toast(okText); loadMe(); LOADERS.tournament();
  }

  // создание турнира (админ)
  const TOUR_TC_LIST = [['bullet_1_0', '1+0'], ['blitz_3_0', '3+0'], ['blitz_3_2', '3+2'], ['blitz_5_0', '5+0'], ['rapid_10_0', '10+0']];
  function tourCreateSheet() {
    const f = { tc: 'blitz_3_0', size: 16, start: 30, league: 'amateur' };
    const seg = (name, opts, cur) => `<div class="seg" data-f="${name}">` + opts.map(([v, l]) => `<button data-v="${v}" aria-selected="${String(v) === String(cur)}">${l}</button>`).join('') + '</div>';
    sheet(`<h3>Новый турнир</h3>` +
      `<input class="field" id="tcTitle" maxlength="60" placeholder="Название, например «Вечерний блиц»">` +
      `<div class="label">ЛИГА</div>${seg('league', [['novice', 'Новички 1–4'], ['amateur', 'Любители 5–7'], ['pro', 'Профи 8–10']], f.league)}` +
      `<div class="label">КОНТРОЛЬ ВРЕМЕНИ</div>${seg('tc', TOUR_TC_LIST, f.tc)}` +
      `<div class="label">МЕСТ</div>${seg('size', [[8, '8'], [16, '16'], [32, '32']], f.size)}` +
      `<div class="label">СТАРТ ЧЕРЕЗ</div>${seg('start', [[10, '10 мин'], [30, '30 мин'], [60, '1 ч'], [180, '3 ч'], [1440, 'сутки']], f.start)}` +
      `<div class="label">ИЛИ ТОЧНАЯ ДАТА И ВРЕМЯ</div><input class="field" type="datetime-local" id="tcAt" aria-label="Дата и время старта">` +
      `<div class="hint" id="tcAtHint">по времени вашего телефона</div>` +
      `<div class="label">ВЗНОС</div><label class="amount"><span>$</span><input id="tcFee" inputmode="decimal" value="1" aria-label="Взнос"></label>` +
      `<label class="check"><input type="checkbox" id="tcAnnounce" checked> Сообщить всем игрокам в боте</label>` +
      `<label class="check"><input type="checkbox" id="tcVerified"> Только для игроков с галочкой ✔</label>` +
      `<div class="btns"><button class="cta ghost" id="tcBack">Отмена</button><button class="cta" id="tcOk">Создать</button></div>`, (el) => {
      el.classList.add('tall');
      el.querySelectorAll('.seg[data-f]').forEach((s) => { s.onclick = (e) => {
        const b = e.target.closest('button'); if (!b) return;
        f[s.dataset.f] = isNaN(+b.dataset.v) ? b.dataset.v : +b.dataset.v; haptic('select');
        s.querySelectorAll('button').forEach((x) => x.setAttribute('aria-selected', String(x === b)));
      }; });
      el.querySelector('#tcBack').onclick = closeSheet;
      const atIn = el.querySelector('#tcAt'), pad = (n) => String(n).padStart(2, '0'), loc = (d) =>
        `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
      atIn.min = loc(new Date(Date.now() + 5 * 60000)); atIn.max = loc(new Date(Date.now() + 90 * 86400000));
      atIn.oninput = () => {   // выбрана точная дата — кнопки «через N минут» не действуют
        atIn.classList.remove('err');
        const d = atIn.value ? new Date(atIn.value) : null;
        $('tcAtHint').textContent = d ? 'Старт ' + d.toLocaleString('ru-RU', { day: 'numeric', month: 'long', hour: '2-digit', minute: '2-digit' }) : 'по времени вашего телефона';
        el.querySelectorAll('.seg[data-f="start"] button').forEach((x) => x.setAttribute('aria-selected', d ? 'false' : String(+x.dataset.v === f.start)));
      };
      el.querySelector('.seg[data-f="start"]').addEventListener('click', () => { atIn.value = ''; $('tcAtHint').textContent = 'по времени вашего телефона'; });
      el.querySelector('#tcOk').onclick = async () => {
        const title = el.querySelector('#tcTitle').value.trim(), fee = toCents(el.querySelector('#tcFee').value);
        if (!title) { el.querySelector('#tcTitle').classList.add('err'); haptic('error'); return; }
        if (!(fee >= 50)) { el.querySelector('.amount').classList.add('err'); haptic('error'); return; }
        const atv = el.querySelector('#tcAt').value, at = atv ? new Date(atv) : null;
        if (at && !(at - Date.now() >= 5 * 60000 && at - Date.now() <= 90 * 86400000)) {
          el.querySelector('#tcAt').classList.add('err'); $('tcAtHint').textContent = 'Не раньше чем через 5 минут и не позже чем через 90 дней'; haptic('error'); return;
        }
        const r = await api('/api/app/admin/tournaments', { title, tc: f.tc, entry_cents: fee, max_players: f.size, start_in_min: f.start,
          announce: el.querySelector('#tcAnnounce').checked, verified_only: el.querySelector('#tcVerified').checked, league: f.league, start_at: at ? at.toISOString() : null });
        if (!r.ok) { toast(errText(r)); return; }
        haptic('ok'); closeSheet(); toast('Турнир создан'); state.tour = r.id; go('tournament');
      };
    });
  }
  $('admTour').addEventListener('click', () => { haptic('select'); tourCreateSheet(); });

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

  // ---------------------------------------------------------------- доска для просмотра (разбор партии и задачи)
  // Рисует позицию по FEN; правила проверяет сервер. Клетки создаются один раз, меняется только содержимое.
  function makeBoard(el, onTap) {
    const FILES = 'abcdefgh', cells = {};
    let flip = null, svg = null;
    function build(f) {
      flip = f; el.innerHTML = '';
      for (let r = 0; r < 8; r++) for (let c = 0; c < 8; c++) {
        const file = f ? 7 - c : c, rank = f ? r + 1 : 8 - r, sq = FILES[file] + rank;
        const d = document.createElement('div');
        d.className = 'c ' + ((file + rank) % 2 ? 'd' : 'l'); d.dataset.sq = sq;
        if (c === 0) d.dataset.r = rank;
        if (r === 7) d.dataset.f = FILES[file];
        el.appendChild(d); cells[sq] = d; d._p = undefined;
      }
      el.insertAdjacentHTML('beforeend', '<svg class="arrows" viewBox="0 0 8 8" aria-hidden="true"></svg>');
      svg = el.lastElementChild;
    }
    const at = (sq) => { const f = FILES.indexOf(sq[0]), r = +sq[1]; return flip ? [7.5 - f, r - 0.5] : [f + 0.5, 8.5 - r]; };
    const arrow = ([a, b, cls]) => {
      const [x1, y1] = at(a), [x2, y2] = at(b), n = Math.hypot(x2 - x1, y2 - y1) || 1, ux = (x2 - x1) / n, uy = (y2 - y1) / n;
      const p = (k, w) => `${(x2 - ux * k - uy * w).toFixed(2)},${(y2 - uy * k + ux * w).toFixed(2)}`;
      return `<g class="${cls}"><line x1="${x1 + ux * 0.3}" y1="${y1 + uy * 0.3}" x2="${x2 - ux * 0.5}" y2="${y2 - uy * 0.5}"/><polygon points="${p(0.12, 0)} ${p(0.55, 0.27)} ${p(0.55, -0.27)}"/></g>`;
    };
    if (onTap) el.addEventListener('click', (e) => { const d = e.target.closest('.c'); if (d) onTap(d.dataset.sq); });
    const pieces = (fen) => {
      const map = {};
      fen.split(' ')[0].split('/').forEach((row, i) => { let x = 0; for (const ch of row) { if (+ch) x += +ch; else map[FILES[x++] + (8 - i)] = ch; } });
      return map;
    };
    return (v) => {
      if (flip !== !!v.flip) build(!!v.flip);
      el.style.setProperty('--piece-filter', (SETS.find((s) => s.id === prefs.pieceSet) || SETS[0]).filter);
      const map = pieces(v.fen), last = v.last || [], best = v.best || [], to = v.targets || [];
      for (const sq in cells) {
        const d = cells[sq], p = map[sq] || '';
        if (d._p !== p) { d._p = p; d.innerHTML = p ? `<img draggable="false" alt="" src="/web/static/img/${p === p.toUpperCase() ? 'w' : 'b'}${p.toUpperCase()}.svg">` : ''; }
        d.classList.toggle('last', last.includes(sq)); d.classList.toggle('best', best.includes(sq)); d.classList.toggle('sel', v.sel === sq);
        d.classList.toggle('to', to.includes(sq)); d.classList.toggle('chk', v.check === sq);
        const b = v.badge && v.badge[0] === sq ? v.badge[1] : '';
        if (b) d.dataset.b = b; else delete d.dataset.b;
      }
      svg.innerHTML = (v.arrows || []).map(arrow).join('');
    };
  }
  const START = 'rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR';
  // Запись хода фигурками вместо латинских букв: Nf3 → ♞f3
  const fig = (san) => esc(san).replace(/^[KQRBN]/, (c) => ({ K: '♚', Q: '♛', R: '♜', B: '♝', N: '♞' }[c]) + '\uFE0E').replace(/=([QRBN])/, (_, c) => '=' + ({ Q: '♛', R: '♜', B: '♝', N: '♞' }[c]) + '\uFE0E');
  // Текст тренера: ходы приходят в фигурных скобках — {Nf3}
  const say = (t) => esc(t).replace(/\{([^{}]+)\}/g, (_, m) => `<b class="mv">${fig(m)}</b>`);
  const OWL = '<svg class="owl" viewBox="0 0 64 64" aria-hidden="true"><path d="M14 10 24 17a22 22 0 0 1 16 0l10-7c2 6 1 10 0 13 2 4 3 8 3 13 0 14-9 23-21 23S11 50 11 36c0-5 1-9 3-13-1-3-2-7 0-13z" fill="#6E6BD8"/>' +
    '<path d="M32 58c-7 0-12-6-12-14 0-7 5-11 12-11s12 4 12 11c0 8-5 14-12 14z" fill="#C9C7FF"/><path d="M26 45l2 2 2-2m4 0 2 2 2-2m-8 6 2 2 2-2" fill="none" stroke="#6E6BD8" stroke-width="1.6" stroke-linecap="round"/>' +
    '<circle cx="23" cy="28" r="8.5" fill="#F6F5FF"/><circle cx="41" cy="28" r="8.5" fill="#F6F5FF"/><circle cx="24" cy="28.5" r="3.8" fill="#13111F"/><circle cx="40" cy="28.5" r="3.8" fill="#13111F"/>' +
    '<circle cx="25.4" cy="27" r="1.2" fill="#fff"/><circle cx="41.4" cy="27" r="1.2" fill="#fff"/><g fill="none" stroke="#F2CF63" stroke-width="2"><circle cx="23" cy="28" r="9.3"/><circle cx="41" cy="28" r="9.3"/></g>' +
    '<path d="M32 32l-3.2 3.5L32 41l3.2-5.5z" fill="#FFB36B"/></svg>';
  const coach = (title, text, cls, extra) => `<div class="coach">${OWL}<div class="bub">${title ? `<b class="${cls || ''}">${title}</b>` : ''}${text ? `<p>${text}</p>` : ''}${extra || ''}</div></div>`;
  const chips = (line, at) => `<div class="chips">${line.map((m, i) => `<button class="pz-m${i + 1 === at ? ' on' : ''}" data-at="${i + 1}">${fig(m.san)}</button>`).join('')}</div>`;
  const plural = (n, a, b, c) => { const m = n % 10, h = n % 100; return m === 1 && h !== 11 ? a : m >= 2 && m <= 4 && (h < 12 || h > 14) ? b : c; };

  // ---------------------------------------------------------------- мои партии
  const gl = { page: 0, items: [] };
  LOADERS.games = async () => {
    if (!gl.items.length) $('gamesList').dataset.empty = 'Загружаем…';
    gl.page = 0; await loadGames(true);
  };
  async function loadGames(reset) {
    const r = await api('/api/app/games?page=' + gl.page);
    if (!r.ok) { toast(errText(r)); return; }
    gl.items = reset ? r.items : gl.items.concat(r.items);
    $('gamesList').dataset.empty = 'Сыгранных партий пока нет';
    $('gamesMore').hidden = !r.more;
    $('gamesList').innerHTML = gl.items.map((g) => {
      const o = OUTCOME[g.outcome] || [g.outcome, ''];
      return `<button class="li tap" data-mid="${esc(g.match_id)}"><span class="side ${g.color}" title="${g.color === 'w' ? 'белые' : 'чёрные'}"></span>` +
        `<span class="grow"><span class="${o[1]}">${o[0]}</span> · ${esc(g.opponent)}<small>${esc(g.tc)}${g.stake_cents ? ' · ' + usd(g.stake_cents) : ''} · ${esc(fmtWhen(g.at))}</small></span>` +
        (g.elo_delta ? `<span class="val ${g.elo_delta > 0 ? 'pos' : 'neg'}">${g.elo_delta > 0 ? '+' : '−'}${Math.abs(g.elo_delta)}</span>` : '') +
        (g.review === 'done' ? '<span class="tag">разбор</span>' : g.review === 'pending' ? '<span class="tag">разбираем</span>' : '') + '</button>';
    }).join('');
  }
  $('gamesMore').addEventListener('click', async () => { gl.page++; $('gamesMore').disabled = true; await loadGames(false); $('gamesMore').disabled = false; });
  $('gamesList').addEventListener('click', (e) => { const b = e.target.closest('[data-mid]'); if (b) { haptic('select'); gv.queue = null; state.gameAdmin = null; state.game = b.dataset.mid; go('game'); } });

  // ---------------------------------------------------------------- разбор партии
  const MARK = { brilliant: ['Блестящий ход', '!!'], great: ['Сильный ход', '!'], best: ['Лучший ход', '★'], good: ['Хороший ход', '✓'], book: ['Ход по теории', '≡'],
    inaccuracy: ['Неточность', '?!'], mistake: ['Ошибка', '?'], blunder: ['Зевок', '??'] };
  const gv = { g: null, i: 0, timer: null, mode: '', at: 0, sel: null, over: null, hint: 0, busy: false, queue: null, wait: null, asked: null, tour: false };
  const drawGv = makeBoard($('gvBoard'), tapGv);
  LOADERS.game = async () => {
    const mid = state.game; if (!mid) { go('games'); return; }
    clearTimeout(gv.timer);
    if (!gv.g || gv.g.match_id !== mid) { gv.g = null; gv.wait = null; gv.tour = false; $('gvHead').textContent = 'Загружаем…'; ['gvNote', 'gvSum', 'gvMoves', 'gvFoot'].forEach((x) => { $(x).innerHTML = ''; }); $('gvBar').hidden = true; drawGv({ fen: START }); }
    const admin = state.gameAdmin === mid;
    const r = await api(admin ? `/api/app/admin/games/${encodeURIComponent(mid)}/view` : '/api/app/games/' + encodeURIComponent(mid));
    if (state.screen !== 'game' || state.game !== mid) return;
    if (!r.ok) { toast(r.error === 'not_found' ? 'Партия не найдена или ещё не закончилась' : errText(r)); go(admin ? 'admin' : 'games'); return; }
    if (admin) { r.can_request = false; r.old = false; if (r.review === 'pending') r.review = 'none'; }
    const fresh = !gv.g; gv.g = r;
    const ready = r.reviewed && !r.old;
    if (fresh) gv.i = r.plies.length;
    const keep = !fresh && gv.mode;                          // игрок уже ищет ход — не сбиваем ему доску
    if (!keep) { renderGame(); if (r.report && (fresh || gv.wait === mid) && !state.gamePly) gvMode('sum'); }
    if (gv.wait === mid && ready) { gv.wait = null; haptic('ok'); }
    // Пришли сразу после партии или разбор старый, без объяснений — начинаем без лишнего нажатия
    if (r.can_request && r.review !== 'pending' && gv.asked !== mid && ((state.gameAsk && !r.reviewed) || r.old)) { gv.asked = mid; askReview(true); }
    state.gameAsk = false;
    const ply = state.gamePly; state.gamePly = 0;
    if (ply) { showPly(ply); if (canRetry(r.plies[ply - 1])) gvMode('retry'); }
    if (r.review === 'pending') { gv.wait = mid; waitReview(mid); }
  };
  async function askReview(quiet) {
    const mid = gv.g.match_id, ask = $('gvAsk');
    if (ask) ask.disabled = true;
    const r = await api(`/api/app/games/${encodeURIComponent(mid)}/review`, {});
    if (!r.ok) { if (ask) ask.disabled = false; if (!quiet) toast(errText(r)); return; }
    if (state.screen !== 'game' || state.game !== mid) return;
    if (!quiet) haptic('ok');
    gv.wait = mid; gv.g.review = 'pending'; renderGame(); waitReview(mid);
  }
  // Полоса готовности: сервер отвечает процентом, как закончит — загружаем партию с разбором
  async function waitReview(mid) {
    clearTimeout(gv.timer);
    const here = () => state.screen === 'game' && state.game === mid;
    const r = await api(`/api/app/games/${encodeURIComponent(mid)}/review`);
    if (!here()) return;
    if (r.ok && r.status === 'done') { LOADERS.game(); return; }
    if (r.ok && r.status === 'failed') { gv.wait = null; gv.g.review = 'none'; renderGame(); toast('Разобрать не получилось. Попробуйте ещё раз.'); return; }
    const bar = $('gvProg');
    if (r.ok && bar) {
      bar.querySelector('i').style.width = Math.max(4, r.percent) + '%';
      bar.querySelector('p').textContent = r.ahead ? `Перед вами ещё ${r.ahead} ${plural(r.ahead, 'партия', 'партии', 'партий')}.` : r.percent < 70 ? 'Смотрю каждый ход партии.' : 'Проверяю ошибки глубже.';
    }
    gv.timer = setTimeout(() => { if (here()) waitReview(mid); }, 1000);
  }
  const myErr = (p) => p.mark && p.mark !== 'inaccuracy' && p.side === gv.g.color;
  const canRetry = (p) => !!(p && p.dests);
  function renderGame() {
    const g = gv.g, o = OUTCOME[g.outcome] || [g.outcome, ''];
    $('gvHead').innerHTML = `<b class="${o[1]}">${o[0]}</b> · ${esc(g.opponent)}<small>${esc(g.tc)}${g.stake_cents ? ' · ' + usd(g.stake_cents) : ''} · ${esc(fmtWhen(g.at))} · вы играли ${g.color === 'w' ? 'белыми' : 'чёрными'}</small>`;
    if (g.admin) $('gvHead').innerHTML = `<b>${esc(g.names[0])} — ${esc(g.names[1])}</b><small>${esc(g.tc)} · ${esc(fmtWhen(g.at))} · объяснения даны глазами ${g.color === 'w' ? 'белых' : 'чёрных'}</small>`;
    $('gvFoot').innerHTML = `<button class="gid" data-f="id">ID партии <b>${esc(g.match_id)}</b><span>копировать</span></button>` +
      `<div class="btns"><button class="cta ghost" data-f="file">Скачать PGN</button>` + (g.admin ? '<button class="cta ghost" data-f="card">Карточка</button>' : `<button class="cta ghost" data-f="rep">${g.is_bot ? 'Сообщить о проблеме' : 'Пожаловаться'}</button>`) + '</div>';
    const S = g.summary, opp = g.color === 'w' ? 'b' : 'w', R = g.report;
    if (g.review === 'pending') $('gvSum').innerHTML = '<div class="gv-prog" id="gvProg"><b>Тренер разбирает партию</b><div><i></i></div><p>Обычно это меньше полуминуты.</p></div>';
    else if (S) {
      const kinds = Object.keys(MARK).filter((k) => S.w[k] || S.b[k]);
      const acc = (x) => (x == null ? '—' : x + '%');
      $('gvSum').innerHTML = '<div class="label">ШАНСЫ БЕЛЫХ ПО ХОДАМ</div>' + graph(g) +
        (R && R.moments.length ? `<div class="label">ГЛАВНЫЕ МОМЕНТЫ</div><div class="moms">${R.moments.map((m) => { const p = g.plies[m.ply - 1];
          return `<button data-i="${m.ply}"><em class="b-${m.cls}">${MARK[m.cls][1]}</em><span>${Math.ceil(m.ply / 2)}${m.ply % 2 ? '.' : '…'} ${fig(p.san)}<small>${p.side === g.color ? 'вы' : 'соперник'} · ${MARK[m.cls][0].toLowerCase()}</small></span></button>`; }).join('')}</div>` : '') +
        `<table class="gv-sum"><thead><tr><th></th><td>${g.admin ? 'белые' : 'вы'}</td><td>${g.admin ? 'чёрные' : 'соперник'}</td></tr></thead><tbody><tr class="acc"><th>Точность</th><td>${acc(S[g.color].accuracy)}</td><td>${acc(S[opp].accuracy)}</td></tr>` +
        (R ? R.phases.map((x) => `<tr><th>${esc(x.name)}</th><td>${acc(x.me)}</td><td>${acc(x.foe)}</td></tr>`).join('') : '') +
        kinds.map((k) => `<tr><th><em class="b-${k}">${MARK[k][1]}</em>${MARK[k][0]}</th><td>${S[g.color][k]}</td><td>${S[opp][k]}</td></tr>`).join('') + '</tbody></table>';
    } else $('gvSum').innerHTML = g.can_request ? '<button class="cta wide" id="gvAsk">Разобрать партию</button>' : `<div class="adm-queue">${g.admin ? 'Проверка движком ещё не готова.' : 'Партия слишком короткая для разбора.'}</div>`;
    if (g.old && g.review === 'done') $('gvSum').insertAdjacentHTML('afterbegin', '<button class="cta wide" id="gvAsk">Разобрать с объяснениями</button>');
    if ($('gvAsk')) $('gvAsk').onclick = () => askReview();
    $('gvMoves').innerHTML = g.plies.map((p, i) => (i % 2 ? '' : `<span class="n">${i / 2 + 1}.</span>`) +
      `<button data-i="${i + 1}" class="${p.mark || ['brilliant', 'great'].includes(p.cls) ? 'm-' + p.cls : ''}${p.fixed ? ' fixed' : ''}">${fig(p.san)}${p.mark || ['brilliant', 'great'].includes(p.cls) ? MARK[p.cls][1] : ''}${p.fixed ? '✓' : ''}</button>`).join('');
    errBtn();
    showPly(gv.i);
  }
  // График: светлое — шансы белых после каждого хода, точки — ошибки. Касание открывает этот ход.
  function graph(g) {
    const n = g.plies.length; let w = 50;
    const pts = g.plies.map((p, i) => { if (p.white != null) w = p.white; return [((i + 1) / n) * 320, 72 - w * 0.72]; });
    const dots = g.plies.map((p, i) => (p.mark === 'blunder' || p.mark === 'mistake' ? `<circle class="g-${p.mark}" cx="${pts[i][0].toFixed(1)}" cy="${Math.max(4, Math.min(68, pts[i][1])).toFixed(1)}" r="3.5"/>` : '')).join('');
    return `<div class="gv-graph" id="gvGraph" role="img" aria-label="Шансы белых по ходам"><svg viewBox="0 0 320 72" preserveAspectRatio="none"><path d="M0 72V36${pts.map((p) => `L${p[0].toFixed(1)} ${p[1].toFixed(1)}`).join('')}V72z"/><line class="mid" x1="0" x2="320" y1="36" y2="36"/><line class="cur" y1="0" y2="72"/></svg>` +
      `<svg class="dots" viewBox="0 0 320 72" preserveAspectRatio="none">${dots}</svg></div>`;
  }
  function errBtn() {
    const g = gv.g, any = g.plies.some(myErr), left = g.plies.some((p) => myErr(p) && !p.fixed);
    $('gvNextErr').disabled = !any;
    $('gvNextErr').textContent = g.reviewed && !any ? 'У вас нет ошибок' : any && !left ? 'Всё исправлено' : 'Следующая ошибка';
  }
  const fenAt = (i) => (i > 0 ? gv.g.plies[i - 1].fen : START);
  function showPly(i, sound) {
    const g = gv.g; if (!g) return;
    const prev = gv.i; gv.i = Math.max(0, Math.min(g.plies.length, i));
    Object.assign(gv, { mode: '', at: 0, sel: null, over: null, hint: 0 });
    const p = g.plies[gv.i - 1];
    if (sound && gv.i === prev + 1 && window.ChessSound) window.ChessSound.forMove(fenAt(gv.i - 1), p.fen, !!p.check);
    $('gvBar').hidden = !g.reviewed;
    if (g.reviewed) {
      let w = 50; for (let k = gv.i - 1; k >= 0; k--) if (g.plies[k].white != null) { w = g.plies[k].white; break; }
      $('gvBar').firstElementChild.style.width = w + '%';
      $('gvBar').lastElementChild.textContent = `Шансы: белые ${w}% · чёрные ${100 - w}%`;
    }
    $('gvPrev').disabled = $('gvFirst').disabled = !gv.i; $('gvNext').disabled = $('gvLast').disabled = gv.i >= g.plies.length;
    const gc = document.querySelector('#gvGraph .cur');
    if (gc) { const x = (gv.i / g.plies.length) * 320; gc.setAttribute('x1', x); gc.setAttribute('x2', x); }
    const list = $('gvMoves'), cur = list.querySelector(`[data-i="${gv.i}"]`);
    list.querySelectorAll('.on').forEach((x) => x.classList.remove('on'));
    if (cur) { cur.classList.add('on'); list.scrollTop = cur.offsetTop - list.offsetTop - list.clientHeight / 2 + 16; }
    renderPly();
  }
  // Что на доске и что говорит тренер. Режимы: '' — сам ход, retry — ищем ход лучше, best — лучшая линия, reply — что дальше
  function renderPly() {
    const g = gv.g, i = gv.i, p = g.plies[i - 1], flip = g.color === 'b';
    if (!p) { drawGv({ fen: START, flip }); $('gvNote').innerHTML = '<b>Начало партии</b>'; return; }
    if (gv.mode === 'sum') {
      drawGv({ fen: p.fen, flip, last: [p.from, p.to], check: p.check });
      const n = g.report.moments.length;
      $('gvNote').innerHTML = coach('Итог партии', g.report.text.map(say).join('</p><p>'), '', `<div class="acts"><button class="main" data-a="${n ? 'first' : 'start'}">${n ? 'Разобрать главные моменты' : 'Пройти по ходам'}</button></div>`);
      return;
    }
    const before = fenAt(i - 1), mine = p.side === g.color, num = `${Math.ceil(i / 2)}${i % 2 ? '.' : '…'} ${fig(p.san)}`;
    const btn = (a, t, main) => `<button class="${main ? 'main' : ''}" data-a="${a}">${t}</button>`, row = (...b) => `<div class="acts">${b.filter(Boolean).join('')}</div>`;
    const prev = g.plies[i - 2], lastBefore = prev ? [prev.from, prev.to] : [];
    if (gv.mode === 'retry') {
      const o = gv.over, hs = p.hints || [], h = gv.hint ? hs[gv.hint - 1] : null;
      if (o) {
        const r = o.step && o.reply && o.reply[0];
        drawGv({ fen: r ? r.fen : o.played.fen, flip, last: r ? [r.from, r.to] : [o.played.from, o.played.to], check: r && r.check, badge: r ? null : [o.played.to, o.good ? 'ok' : 'no'], arrows: r ? [[r.from, r.to, 'bad']] : [] });
        $('gvNote').innerHTML = coach(o.title, say(o.text), o.good ? 'pos' : 'neg', o.good
          ? row(btn('best', 'Лучшая линия'), gv.queue && gv.queue.length ? btn('queue', 'Следующая ошибка', 1) : btn('done', 'К партии', 1))
          : row(btn('best', 'Показать ответ'), btn('retry', 'Переходить', 1)));
        return;
      }
      drawGv({ fen: before, flip, last: lastBefore, sel: gv.sel, targets: gv.sel ? p.dests[gv.sel] : [], best: h && h.squares, check: prev && prev.check });
      $('gvNote').innerHTML = coach(h ? 'Подсказка' : 'Ваш ход', h ? say(h.text) : `В партии было <b class="mv">${fig(p.san)}</b>. Найдите ход сильнее.`, '',
        row(btn('best', 'Показать ответ'), gv.hint < hs.length && btn('hint', gv.hint ? 'Ещё подсказка' : 'Подсказка')));
      return;
    }
    if (gv.mode) {
      const best = gv.mode === 'best', line = best ? p.best_line : p.reply, m = gv.at ? line[gv.at - 1] : null;
      drawGv({ fen: m ? m.fen : best ? before : p.fen, flip, last: m ? [m.from, m.to] : best ? lastBefore : [p.from, p.to], check: m && m.check, arrows: m || !best ? [] : [[p.best.from, p.best.to, 'good']], badge: best && gv.at === 1 ? [m.to, 'ok'] : null });
      $('gvNote').innerHTML = coach(best ? `Лучше ${fig(p.best.san)}` : mine ? 'Чем это грозит' : 'Как наказать', (best ? say(p.best_why) + ' ' : '') + 'Нажимайте на ходы — покажу продолжение.', best ? 'pos' : '', chips(line, gv.at) +
        row(btn('done', 'К партии'), best && canRetry(p) && !p.fixed && btn('retry', 'Переходить', 1)));
      return;
    }
    const slips = p.best ? [[p.best.from, p.best.to, 'good']] : [];
    drawGv({ fen: p.fen, flip, last: [p.from, p.to], check: p.check, arrows: slips, badge: p.cls ? [p.to, p.cls] : null });
    if (!p.cls) { $('gvNote').innerHTML = `<b>${num}</b>`; return; }
    const odds = `<small>Шансы ${mine ? 'ваши' : 'соперника'}: ${p.win[0] === p.win[1] ? p.win[1] : p.win[0] + '% → ' + p.win[1]}%</small>`;
    const k = g.report ? g.report.moments.findIndex((m) => m.ply > i) : -1, next = k >= 0 && btn('next', 'Дальше');
    if (!p.mark) { $('gvNote').innerHTML = coach(`${num} — ${MARK[p.cls][0].toLowerCase()}`, p.text ? say(p.text) : '', 'm-' + p.cls, odds); return; }
    $('gvNote').innerHTML = coach(`${num} — ${MARK[p.mark][0].toLowerCase()}${p.fixed ? ' · исправлено ✓' : ''}`,
      (p.why ? say(p.why) : '') + (p.best ? `</p><p class="better"><b>Как лучше</b>${p.best_why ? say(p.best_why) : `<b class="mv">${fig(p.best.san)}</b>`}` : ''), 'm-' + p.mark, odds +
      (p.why ? row(p.reply.length && btn('reply', mine ? 'Чем грозит' : 'Как наказать'), btn('best', 'Продолжение'), canRetry(p) && btn('retry', 'Переходить', !p.fixed)) : '') +
      (gv.tour && next ? row(next) : ''));
  }
  function toMoment(after) {
    const m = gv.g.report.moments.find((x) => x.ply > after);
    if (m) { gv.tour = true; showPly(m.ply); $('gvHead').scrollIntoView({ block: 'start' }); }
  }
  function gvMode(m) { Object.assign(gv, { mode: m, at: 0, sel: null, over: null }); if (m !== 'retry') gv.hint = 0; renderPly(); }
  async function tapGv(sq) {
    const p = gv.g && gv.g.plies[gv.i - 1];
    if (!p || gv.mode !== 'retry' || gv.busy) return;
    if (gv.over) { if (!gv.over.good) gvMode('retry'); return; }
    if (!gv.sel || !(p.dests[gv.sel] || []).includes(sq)) { gv.sel = p.dests[sq] && gv.sel !== sq ? sq : null; haptic('select'); renderPly(); return; }
    const mid = gv.g.match_id, i = gv.i, uci = gv.sel + sq, S = window.ChessSound;
    const here = () => state.screen === 'game' && gv.g && gv.g.match_id === mid && gv.i === i && gv.mode === 'retry';
    gv.busy = true; gv.sel = null; $('gvBoard').classList.add('wait');
    const r = await api(`/api/app/games/${encodeURIComponent(mid)}/try`, { ply: i, uci });
    gv.busy = false; $('gvBoard').classList.remove('wait');
    const good = r.ok && (r.result === 'best' || r.result === 'good');
    if (good) {
      p.fixed = true; if (gv.g && gv.g.match_id === mid) errBtn();
      if (gv.queue) gv.queue = gv.queue.filter((q) => !(q.match_id === mid && q.ply === i));
      const b = $('gvMoves').querySelector(`[data-i="${i}"]`); if (b && !b.classList.contains('fixed')) { b.classList.add('fixed'); b.textContent += '✓'; }
    }
    if (!here()) return;
    if (!r.ok) { toast(errText(r)); renderPly(); return; }
    if (r.result === 'illegal') { renderPly(); return; }
    const o = gv.over = { played: r.played, reply: r.reply, good, text: r.text, title: good ? (r.result === 'best' ? 'Это лучший ход!' : 'Хороший ход!') : r.result === 'same' ? 'Этот ход уже был' : 'Не этот ход' };
    if (S) { S.forMove(fenAt(i - 1), r.played.fen, false); setTimeout(() => S.play(good ? 'good' : 'bad'), 120); }
    haptic(good ? 'ok' : 'error');
    renderPly();
    if (!good && r.reply && r.reply.length) setTimeout(() => { if (here() && gv.over === o) { o.step = 1; renderPly(); if (S) S.forMove(r.played.fen, r.reply[0].fen, !!r.reply[0].check); } }, 900);
  }
  $('gvNote').addEventListener('click', (e) => {
    const c = e.target.closest('[data-at]'), b = e.target.closest('[data-a]');
    if (c) { haptic('select'); gv.at = +c.dataset.at; renderPly(); return; }
    if (!b || gv.busy) return;
    haptic('select');
    const a = b.dataset.a;
    if (a === 'hint') { gv.hint++; gv.sel = null; renderPly(); }
    else if (a === 'done') gvMode('');
    else if (a === 'queue') openMistake(gv.queue);
    else if (a === 'first') toMoment(0);
    else if (a === 'next') toMoment(gv.i);
    else if (a === 'start') showPly(1);
    else gvMode(a);
  });
  // Работа над ошибками: список с экрана тренера, по одной
  function openMistake(list) {
    gv.queue = list; state.gameAdmin = null; const q = list[0]; state.gamePly = q.ply;
    state.game = q.match_id; go('game');
  }
  $('gvFirst').addEventListener('click', () => showPly(0));
  $('gvLast').addEventListener('click', () => showPly(1e9));
  $('gvPrev').addEventListener('click', () => { haptic('select'); showPly(gv.i - 1); });
  $('gvNext').addEventListener('click', () => { haptic('select'); showPly(gv.i + 1, true); });
  $('gvNextErr').addEventListener('click', () => {
    const ps = gv.g ? gv.g.plies : [], left = ps.some((p) => myErr(p) && !p.fixed), at = (from) => ps.findIndex((p, k) => k >= from && myErr(p) && !(left && p.fixed));
    let k = at(gv.i); if (k < 0) k = at(0);   // после последней ошибки — снова к первой
    if (k >= 0) { haptic('select'); showPly(k + 1); }
  });
  $('gvFoot').addEventListener('click', (e) => {
    const b = e.target.closest('[data-f]'); if (!b || !gv.g) return;
    const id = gv.g.match_id; haptic('select');
    if (b.dataset.f === 'id') copyText(id, 'ID партии скопирован');
    else if (b.dataset.f === 'file') gameFile(id, b, gv.g.admin);
    else if (b.dataset.f === 'card') gameAdminSheet(id);
    else reportGame(id);
  });
  $('gvSum').addEventListener('click', (e) => {
    const b = e.target.closest('[data-i]'), gr = e.target.closest('#gvGraph');
    if (b) { haptic('select'); gv.tour = true; showPly(+b.dataset.i); $('gvHead').scrollIntoView({ block: 'start' }); }
    else if (gr) { const x = gr.getBoundingClientRect(); haptic('select'); showPly(Math.max(1, Math.round(((e.clientX - x.left) / x.width) * gv.g.plies.length))); }
  });
  $('gvMoves').addEventListener('click', (e) => { const b = e.target.closest('[data-i]'); if (b) { haptic('select'); showPly(+b.dataset.i); } });
  swipe($('gvBoard'), (d) => { if (!gv.mode || gv.mode === 'sum') showPly(gv.i + d, d > 0); });
  document.addEventListener('keydown', (e) => { if (state.screen === 'game' && (e.key === 'ArrowLeft' || e.key === 'ArrowRight')) showPly(gv.i + (e.key === 'ArrowRight' ? 1 : -1), true); });

  // ---------------------------------------------------------------- решатель: задачи дня и тренировка
  // Один и тот же экран задачи: доска, тренер, кнопки. ui.* — чем отличаются два места.
  const isDone = (x) => x.status === 'solved' || x.status === 'shown';
  function solver(board, note, btns, ui) {
    const st = { x: null, next: null, sel: null, busy: false, say: null, over: null, hint: null, level: 0, at: null, run: 0 };
    const draw = makeBoard(board, tap);
    const S = () => window.ChessSound;
    function open(x) { st.run++; Object.assign(st, { x, sel: null, busy: false, say: null, over: null, hint: null, level: 0, at: null }); render(); }
    function task(x) {
      const who = x.side === 'w' ? 'Белые' : 'Чёрные';
      return `${who} ${x.mate ? `ставят мат ${x.moves === 1 ? 'в один ход' : `в ${x.moves} хода`}` : 'начинают и выигрывают'}`;
    }
    function render() {
      const x = st.x; if (!x) return;
      const done = isDone(x), flip = x.side === 'b', o = st.over, btn = (a, t, main) => `<button class="cta${main ? '' : ' ghost'}" data-a="${a}">${t}</button>`;
      if (o) {
        const r = o.step ? o.reply : null;
        draw({ fen: r ? r.fen : o.fen, flip, last: r ? [r.from, r.to] : o.last, check: r && r.check, badge: r ? null : [o.last[1], o.good ? 'ok' : 'no'], arrows: r ? [[r.from, r.to, 'bad']] : [] });
        note.innerHTML = coach(o.title, say(o.text), o.good ? 'pos' : 'neg');
        btns.innerHTML = o.good ? btn('go', 'Дальше', 1) : btn('show', 'Решение') + btn('again', 'Переходить', 1);
        return;
      }
      if (done) {
        const sol = x.solution, at = st.at == null ? sol.length : st.at, cur = at ? sol[at - 1] : null, ok = x.status === 'solved';
        draw({ fen: cur ? cur.fen : x.fen, flip, last: cur ? [cur.from, cur.to] : x.last, check: cur && cur.check, badge: cur && at % 2 ? [cur.to, 'ok'] : null });
        note.innerHTML = coach((ok ? (x.mistakes || x.hints ? 'Решено!' : 'Решено без ошибок!') : 'Решение') + ui.stars(x), say(x.why), ok ? 'pos' : '',
          (x.motif ? `<small>Тема: ${esc(x.motif.toLowerCase())}</small>` : '') + chips(sol, at));
        btns.innerHTML = btn('from', 'С начала') + ui.next(x);
        return;
      }
      draw({ fen: x.fen, flip, last: x.last, sel: st.sel, targets: st.sel ? x.dests[st.sel] : [], check: x.check, best: st.hint && st.hint.squares });
      const left = x.moves > 1 ? `<small>Ход ${x.step + 1} из ${x.moves}</small>` : '';
      note.innerHTML = st.hint ? coach('Подсказка', say(st.hint.text), '', left) : st.say ? coach(st.say[0], st.say[1], 'pos', left)
        : coach(task(x), ui.intro(x) || 'Сильный ход здесь один. Нажмите на фигуру, затем на клетку.', '', left);
      btns.innerHTML = btn('show', 'Решение') + (st.level < 2 ? btn('hint', st.level ? 'Ещё подсказка' : 'Подсказка') : '');
    }
    async function call(what, body) {
      const run = st.run; st.busy = true; board.classList.add('wait');
      const r = await api('/api/app/puzzles/' + what, { id: st.x.id, train: ui.train, ...body });
      board.classList.remove('wait');
      if (r.ok) ui.saved(r);                                // прогресс помним, даже если открыли другую задачу
      if (run !== st.run) return null;
      st.busy = false;
      if (!r.ok) { toast(errText(r)); render(); ui.lost(r); return null; }
      return r;
    }
    async function tap(sq) {
      const x = st.x; if (!x || st.busy) return;
      if (st.over) { if (!st.over.good) again(); return; }
      if (isDone(x)) return;
      if (!st.sel || !(x.dests[st.sel] || []).includes(sq)) { st.sel = x.dests[sq] && st.sel !== sq ? sq : null; haptic('select'); render(); return; }
      const uci = st.sel + sq, last = [uci.slice(0, 2), uci.slice(2, 4)];
      st.sel = null;
      const r = await call('move', { uci }); if (!r) return;
      if (r.result === 'illegal' || r.result === 'done') { st.x = r.puzzle; render(); return; }
      const t = r.teach || {}, good = r.result !== 'wrong', solved = r.result === 'solved', fen = good ? r.played : t.played && t.played.fen, run = st.run;
      if (S()) { if (fen) S().forMove(x.fen, fen, false); if (solved || !good) setTimeout(() => S().play(good ? 'good' : 'bad'), 120); }
      haptic(solved ? 'ok' : good ? 'light' : 'error');
      if (solved) { Object.assign(st, { x: r.puzzle, hint: null, say: null, at: null }); render(); return; }
      const o = st.over = { fen: fen || x.fen, last, good, title: good ? 'Верно!' : 'Не этот ход', text: good ? r.text : t.text || '', reply: t.reply && t.reply[0] };
      st.next = r.puzzle; render();
      if (good) setTimeout(() => { if (run === st.run && st.over === o) forward(); }, 1600);
      else if (o.reply) setTimeout(() => { if (run === st.run && st.over === o) { o.step = 1; render(); if (S()) S().forMove(o.fen, o.reply.fen, !!o.reply.check); } }, 900);
    }
    function forward() {                                   // верный ход сыгран — соперник отвечает
      const o = st.over; Object.assign(st, { x: st.next, over: null, hint: null, level: 0, say: ['Верно! Что дальше?', say(o.text)] }); render();
      if (S()) S().forMove(o.fen, st.x.fen, !!st.x.check);
    }
    function again() { st.x = st.next; st.over = null; render(); }
    note.addEventListener('click', (e) => { const b = e.target.closest('[data-at]'); if (b) { haptic('select'); st.at = +b.dataset.at; render(); } });
    btns.addEventListener('click', async (e) => {
      const b = e.target.closest('[data-a]'); if (!b || st.busy) return;
      const a = b.dataset.a; haptic('select');
      if (a === 'from') { st.at = 0; render(); }
      else if (a === 'again') again();
      else if (a === 'go') forward();
      else if (a === 'hint') { const r = await call('hint', { level: st.level + 1 }); if (r) { st.level++; st.x = r.puzzle; st.hint = r.hint || null; st.sel = null; render(); } }
      else if (a === 'show') { const r = await call('show', {}); if (r) { Object.assign(st, { x: r.puzzle, over: null, hint: null, say: null, sel: null, at: 0 }); render(); } }
      else ui.act(a, b);
    });
    return { open, st };
  }

  // ---------------------------------------------------------------- задачи дня
  const PZ = ['Лёгкая', 'Средняя', 'Трудная'];
  const pz = { d: null, n: 0 };
  const pzS = solver($('pzBoard'), $('pzNote'), $('pzBtns'), {
    train: false, stars: () => '', intro: () => '',
    next: () => {
      const n = pz.d.items.findIndex((q, i) => i !== pz.n && !isDone(q));
      return n >= 0 ? `<button class="cta" data-a="next" data-n="${n}">${PZ[n]} задача</button>` : '<button class="cta" data-a="coach">К тренеру</button>';
    },
    act: (a, b) => { if (a === 'next') pickPz(+b.dataset.n); else go('coach'); },
    lost: (r) => { if (r.error === 'puzzle_expired') { pz.d = null; LOADERS.puzzles(); } },
    saved: (r) => { pz.d.items[r.puzzle.n] = r.puzzle; pz.d.streak = r.streak; pz.d.solved_total = r.solved_total; renderPz(); },
  });
  LOADERS.puzzles = async () => {
    const r = await api('/api/app/puzzles');
    if (!r.ok) { toast(errText(r)); return; }
    const other = !pz.d || pz.d.day !== r.day;
    pz.d = r;
    if (other) { const k = r.items.findIndex((x) => !isDone(x)); pz.n = k < 0 ? 0 : k; }
    pickPz(pz.n);
  };
  function pickPz(n) { pz.n = n; renderPz(); pzS.open(pz.d.items[n]); }
  function renderPz() {
    const d = pz.d, h = Math.floor(d.next_in / 3600);
    $('pzStreak').innerHTML = `<span><b>${d.streak}</b> ${plural(d.streak, 'день', 'дня', 'дней')} подряд</span><span><b>${d.solved_total}</b> ${plural(d.solved_total, 'решена', 'решено', 'решено')}</span><span>новые через <b>${h ? h + ' ч' : Math.ceil(d.next_in / 60) + ' мин'}</b></span>`;
    $('pzTabs').innerHTML = d.items.map((q, i) => `<button role="tab" data-n="${i}" aria-selected="${i === pz.n}">${q.status === 'solved' ? '✓ ' : ''}${PZ[i]}</button>`).join('');
  }
  $('pzTabs').addEventListener('click', (e) => { const b = e.target.closest('[data-n]'); if (b && !pzS.st.busy) { haptic('select'); pickPz(+b.dataset.n); } });

  // ---------------------------------------------------------------- тренировка с тренером
  const LV = { easy: 'лёгкие', medium: 'средние', hard: 'трудные' };
  const tr = { d: null, n: 0, again: false, from: null, to: null };
  const starRow = (n) => `<i class="stars" aria-label="${n} из 3">${'★'.repeat(n)}<s>${'★'.repeat(3 - n)}</s></i>`;
  const chapterOf = (n) => { const c = tr.d.chapters, k = c.findIndex((x) => n < x.to); return k < 0 ? c.length - 1 : k; };
  LOADERS.coach = async () => {
    const r = await api('/api/app/trainer');
    if (!r.ok) { toast(errText(r)); return; }
    if (!tr.d || tr.d.current !== r.current) tr.from = tr.to = null;
    tr.d = r; if (state.screen === 'coach') renderPath(true);
  };
  function renderPath(scroll) {
    const d = tr.d, here = chapterOf(d.current), end = d.current >= d.total, lastCh = d.chapters.length - 1;
    const first = tr.from == null ? here : tr.from, last = tr.to == null ? Math.min(here + 1, lastCh) : tr.to, c = d.chapters[here], m = d.mistakes.length;
    $('coTop').innerHTML = coach(end ? 'Дорожка пройдена!' : d.current ? esc(c.title) : 'Давайте тренироваться',
      end ? 'Вы прошли все задачи. Можно собрать недостающие звёзды.' : d.current ? say(c.about) : 'Начнём с простого и дойдём до трудного. Если ошибётесь — покажу, чем ответит соперник, и дам переходить.', '',
      `<small>Пройдено ${d.current} из ${d.total} · ★ ${d.stars_total}</small>`) +
      (m ? `<button class="mist" id="coMist"><span class="ic">?!</span><span class="grow"><b>Работа над ошибками</b><small>${m} ${plural(m, 'ошибка', 'ошибки', 'ошибок')} из ваших партий</small></span><span>›</span></button>` : '');
    const X = [0, 1, 2, 1, 0, -1, -2, -1], STEP = 72;
    let html = first > 0 ? '<button class="cta ghost wide" data-more="up">Показать пройденные</button>' : '';
    for (let k = first; k <= last; k++) {
      const ch = d.chapters[k], len = ch.to - ch.from, pt = (i) => [X[(ch.from + i) % 8] * 46, i * STEP + 36];
      html += `<div class="ch-head${ch.from > d.current ? ' lock' : ''}"><b>${esc(ch.title)}</b><span>${LV[ch.level]} · ${Math.max(0, Math.min(len, d.current - ch.from))} из ${len}</span></div><div class="path" style="height:${len * STEP}px">` +
        `<svg aria-hidden="true" viewBox="-160 0 320 ${len * STEP}" width="320" height="${len * STEP}"><polyline points="${Array.from({ length: len }, (_, i) => pt(i).join(',')).join(' ')}"/></svg>`;
      for (let i = 0; i < len; i++) {
        const n = ch.from + i, now = n === d.current, open = n <= d.current, [x, y] = pt(i);
        html += `<button class="node${now ? ' now' : open ? ' done' : ''}" data-n="${n}"${open ? '' : ' disabled'} style="left:calc(50% + ${x}px);top:${y}px" aria-label="Задача ${n + 1}">${n + 1}${open && !now ? starRow(+d.stars[n] || 0) : ''}</button>` +
          (now ? `<span class="here" style="left:calc(50% + ${x + (x > 40 ? -66 : 66)}px);top:${y}px">${OWL}</span>` : '');
      }
      html += '</div>';
    }
    if (last < lastCh) html += '<button class="cta ghost wide" data-more="down">Что дальше</button>';
    $('coPath').innerHTML = html;
    $('coGo').hidden = end; $('coGo').textContent = d.current ? `Решать задачу ${d.current + 1}` : 'Начать тренировку';
    if (scroll) { const now = $('coPath').querySelector('.now'), y = now ? now.getBoundingClientRect().top + window.scrollY : 0; window.scrollTo(0, Math.max(0, y - window.innerHeight * 0.6)); }
  }
  $('coPath').addEventListener('click', (e) => {
    const b = e.target.closest('[data-n]'), m = e.target.closest('[data-more]');
    if (m) {
      haptic('select'); const here = chapterOf(tr.d.current);
      if (m.dataset.more === 'up') tr.from = Math.max(0, (tr.from == null ? here : tr.from) - 4); else tr.to = Math.min(tr.d.chapters.length - 1, (tr.to == null ? here + 1 : tr.to) + 4);
      renderPath(false);
    } else if (b) { haptic('select'); openTrain(+b.dataset.n); }
  });
  $('coTop').addEventListener('click', (e) => { if (e.target.closest('#coMist')) { haptic('select'); openMistake(tr.d.mistakes); } });
  $('coGo').addEventListener('click', () => { haptic('select'); openTrain(tr.d.current); });
  const trS = solver($('trBoard'), $('trNote'), $('trBtns'), {
    train: true, stars: (x) => (x.stars == null ? '' : starRow(x.stars)),
    intro: (x) => (x.first && !x.step ? say(x.about) : ''),
    next: (x) => '<button class="cta ghost" data-a="redo">Ещё раз</button>' + (x.last_one ? '<button class="cta" data-a="map">К дорожке</button>' : '<button class="cta" data-a="next">Дальше</button>'),
    act: (a) => { if (a === 'next') openTrain(tr.n + 1); else if (a === 'redo') openTrain(tr.n, true); else go('coach'); },
    lost: (r) => { if (r.error === 'puzzle_locked' || r.error === 'puzzle_expired') go('coach'); },
    saved: (r) => { if (r.puzzle.n === tr.n) trHead(r.puzzle); },
  });
  const trHead = (x) => { $('trHead').innerHTML = `<b>${esc(x.chapter)}</b><span class="muted-s">задача ${x.n + 1} из ${x.total}</span>`; };
  function openTrain(n, again) { tr.n = n; tr.again = !!again; go('train'); }
  LOADERS.train = async () => {
    const n = tr.n, r = await api(`/api/app/trainer/${n}${tr.again ? '?again=true' : ''}`); tr.again = false;
    if (state.screen !== 'train' || tr.n !== n) return;
    if (!r.ok) { toast(errText(r)); go('coach'); return; }
    trHead(r.puzzle); trS.open(r.puzzle);
  };

  // ---------------------------------------------------------------- 10 админ
  // Видно только ADMIN_TG_ID (флаг is_admin из /api/app/me); сервер проверяет каждый запрос сам.
  const adm = { tab: 'wallet', q: '', items: [], timer: null };
  const ADM_EMPTY = { support: 'Вопросов нет', reports: 'Открытых жалоб нет', wallet: 'Заявок нет', players: 'Игроки не найдены', suspicious: 'Подозрительных нет', banned: 'Банов нет' };
  const OUTCOME = { win: ['Победа', 'pos'], loss: ['Поражение', 'neg'], draw: ['Ничья', ''], aborted: ['Отменена', ''], live: ['Идёт', ''] };
  const fmtWhen = (iso) => iso ? new Date(iso).toLocaleString('ru-RU', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }) : '';
  const toCents = (v) => Math.round(parseFloat(String(v).replace(',', '.')) * 100);

  LOADERS.admin = async () => {
    if (!state.me || !state.me.is_admin) { go('lobby'); return; }
    renderAdmTabs();
    loadAdmOverview();
    loadAdmList();
  };
  async function loadAdmOverview() {
    const o = await api('/api/app/admin/overview');
    if (!o.ok) return;
    $('admStats').innerHTML = `<div><b>${o.pending}</b><span>заявок</span></div><div><b>${o.reports_open}</b><span>жалоб</span></div><div><b>${o.support_open}</b><span>вопросов</span></div>` +
      `<div><b>${o.games_24h}</b><span>партий/сутки</span></div>`;
    // Очередь разбора Stockfish: если партии на деньги ждут долго — выигрыши задерживаются
    const q = o.analysis;
    $('admQueue').innerHTML = !q || !q.total ? '' :
      `<div class="adm-queue ${q.oldest_money_min >= 20 ? 'warn' : ''}">♟ На разборе ${q.total} ${q.total === 1 ? 'партия' : 'партий'}` +
      (q.money ? `, из них на деньги ${q.money} — самая старая ждёт ${q.oldest_money_min} мин` : '') +
      (q.oldest_money_min >= 20 ? '. Выигрыши задерживаются: серверу не хватает мощности для разбора.' : '') + `</div>`;
    adm.backup = o.backup;
    if (o.backup && (o.backup.problem || o.backup.stale)) {
      $('admQueue').insertAdjacentHTML('beforeend', `<div class="adm-queue warn">💾 ${o.backup.problem ? 'Копии базы выключены' : 'Свежей копии базы нет'} — нажмите «Копия»</div>`);
    }
    const todo = o.pending + o.reports_open + o.support_open;
    $('drawAdminBadge').innerHTML = todo ? `<span class="badge">${todo}</span>` : '';
  }
  function backupSheet() {
    const b = adm.backup || {}, last = b.last;
    const why = { no_backup_password: 'Копии выключены: на сервере не задан пароль. Render → ваш сервис → Environment → добавьте <b>BACKUP_PASSWORD</b> (от 12 символов) и сохраните. Пароль запишите отдельно: без него копию не открыть.',
      short_backup_password: 'Пароль BACKUP_PASSWORD слишком короткий — нужно от 12 символов.', no_backup_chat: 'Не задан ADMIN_TG_ID — некуда отправлять копию.' }[b.problem];
    sheet(`<h3>Копия базы</h3><p>${why || 'Раз в сутки бот присылает вам в чат зашифрованный файл: игроки, балансы, партии, заявки. Если база на Render пропадёт, её можно восстановить из этого файла.'}</p>` +
      `<div class="rows"><div><span>Последняя копия</span><b>${last ? esc(fmtWhen(last.at)) : 'ещё не было'}</b></div>` +
      (last ? `<div><span>В ней</span><b>${last.users} игроков · ${last.games} партий</b></div><div><span>Размер</span><b>${(last.bytes / 1048576).toFixed(1)} МБ</b></div>` : '') + '</div>' +
      `<div class="btns"><button class="cta ghost" id="bkNo">Закрыть</button><button class="cta" id="bkYes" ${b.problem ? 'disabled' : ''}>Сделать сейчас</button></div>`, (el) => {
      el.querySelector('#bkNo').onclick = () => closeSheet();
      el.querySelector('#bkYes').onclick = async (e) => {
        e.target.disabled = true; e.target.textContent = 'Готовим…';
        const r = await api('/api/app/admin/backup', {});
        if (!r.ok) { toast(errText(r)); e.target.disabled = false; e.target.textContent = 'Сделать сейчас'; return; }
        haptic('ok'); closeSheet(); toast('Копия отправлена в чат с ботом'); loadAdmOverview();
      };
    });
  }
  $('admBackup').addEventListener('click', () => { haptic('select'); backupSheet(); });
  function renderAdmTabs() {
    document.querySelectorAll('#admTabs button').forEach((b) => b.setAttribute('aria-selected', String(b.dataset.tab === adm.tab)));
    const searchable = adm.tab === 'players' || adm.tab === 'banned';
    $('admSearchBox').hidden = !searchable;
    if (searchable) $('admSearch').value = adm.q;
  }
  async function loadAdmList() {
    const tab = adm.tab;
    const url = { support: '/api/app/admin/support?status=all', reports: '/api/app/admin/reports?status=open', wallet: '/api/app/admin/wallet', players: '/api/app/admin/players?q=', suspicious: '/api/app/admin/suspicious', banned: '/api/app/admin/banned?q=' }[tab]
      + (tab === 'players' || tab === 'banned' ? encodeURIComponent(adm.q) : '');
    const r = await api(url);
    if (tab !== adm.tab) return; // пока ждали, переключили вкладку
    if (!r.ok) { toast(errText(r)); return; }
    adm.items = r.items;
    $('admList').dataset.empty = ADM_EMPTY[tab];
    if (tab === 'wallet') loadCryptoBox();
    $('admList').innerHTML = r.items.map(tab === 'wallet' ? walletRow : tab === 'reports' ? reportRow : tab === 'support' ? supportRow : playerRow).join('');
  }
  async function loadCryptoBox() {
    const c = await api('/api/app/admin/cryptopay');
    if (!c.ok || adm.tab !== 'wallet') return;
    const box = !c.enabled ? 'Crypto Pay не подключён — пополнения и выводы идут ручными заявками'
      : c.error ? `Crypto Pay: ошибка (${c.error})`
      : `Касса @CryptoBot${c.testnet ? ' (тестовая сеть)' : ''}: ` + ((c.balances || []).map((b) => `${b.available} ${b.asset}`).join(' · ') || 'пусто') +
        (c.paused ? ' · автовыводы ОСТАНОВЛЕНЫ' : ' · автовыводы работают');
    const el = document.createElement('div'); el.className = 'li crypto-box';
    el.innerHTML = `<span class="grow"><small>${esc(box)}</small></span>` + (c.enabled ? `<button class="mini-btn" id="payPause">${c.paused ? 'Включить' : 'Остановить'}</button>` : '');
    const pb = el.querySelector('#payPause');
    if (pb) pb.onclick = async () => { const r = await api('/api/app/admin/payouts', { on: !c.paused }); if (r.ok) { haptic('ok'); toast(r.paused ? 'Автовыводы остановлены' : 'Автовыводы снова работают'); loadAdmList(); } };
    $('admList').prepend(el);
  }
  function walletRow(t, i) {
    const dep = t.kind === 'deposit';
    const how = t.provider ? (t.status === 'processing' ? ' · @CryptoBot, выплачивается' : ' · @CryptoBot, на проверке') : '';
    return `<button class="li tap" data-i="${i}"><span class="glyph">${dep ? '♜' : '♝'}</span>` +
      `<span class="grow">${esc(t.name)}<small>${dep ? 'Пополнение' : 'Вывод'}${how} · ${esc(fmtWhen(t.at))}</small>${t.error ? `<small class="neg">${esc(t.error)}</small>` : ''}</span>` +
      `<span class="val ${dep ? 'pos' : 'neg'}">${dep ? '+' : '−'}${usd(t.amount_cents)}</span></button>`;
  }
  function playerRow(p, i) {
    const tag = p.banned ? '<span class="tag bad">бан</span>' : (p.suspicion ? `<span class="tag bad">${p.suspicion}</span>` : '');
    return `<button class="li tap" data-i="${i}"><span class="avatar">${esc(initials(p.name))}</span>` +
      `<span class="grow">${esc(p.name)}${vb(p.badge) + lv(p)}<small>ELO ${p.elo} · ${esc(p.id)} · ${usd(p.balance_cents)}</small></span>${tag}</button>`;
  }
  $('admTabs').addEventListener('click', (e) => {
    const b = e.target.closest('button'); if (!b || b.dataset.tab === adm.tab) return;
    adm.tab = b.dataset.tab; adm.q = ''; haptic('select');
    $('admList').innerHTML = ''; renderAdmTabs(); loadAdmList();
  });
  $('admSearch').addEventListener('input', () => {
    adm.q = $('admSearch').value.trim();
    clearTimeout(adm.timer); adm.timer = setTimeout(loadAdmList, 300);
  });
  $('admList').addEventListener('click', (e) => {
    const row = e.target.closest('.li.tap'); if (!row) return;
    const item = adm.items[+row.dataset.i]; if (!item) return;
    haptic('select');
    if (adm.tab === 'wallet') walletSheet(item); else if (adm.tab === 'reports') reportAdminSheet(item); else if (adm.tab === 'support') threadSheet(item.id, true); else dossierSheet(item.id);
  });

  // заявка кошелька
  function walletSheet(t) {
    const dep = t.kind === 'deposit';
    sheet(`<h3>${dep ? 'Пополнение' : 'Вывод'} ${usd(t.amount_cents)}</h3>` +
      `<p>${esc(t.name)} · <span class="muted-s">${esc(t.user_id)}</span><br>${esc(fmtWhen(t.at))} · баланс ${usd(t.balance_cents)}</p>` +
      `<p>${dep ? 'Одобрите, когда оплата получена: сумма зачислится на баланс игрока.' : t.provider
        ? `Сумма заморожена. «Перевести» отправит её в USDT на @CryptoBot игрока${t.error ? ` (прошлая попытка: ${esc(t.error)})` : ''}; «Отклонить» вернёт на баланс.`
        : 'Сумма уже заморожена. «Выплачено» — после перевода игроку; «Отклонить» вернёт её на баланс.'}</p>` +
      `<div class="btns"><button class="cta ghost" id="wxNo">Отклонить</button><button class="cta" id="wxOk">${dep ? 'Зачислить' : t.provider ? 'Перевести в @CryptoBot' : 'Выплачено'}</button></div>` +
      `<div class="btns one"><button class="cta ghost" id="wxUser">Досье игрока</button></div>`, (el) => {
      const act = async (approve) => {
        el.querySelectorAll('.cta').forEach((b) => { b.disabled = true; });
        const r = await api(`/api/app/admin/wallet/${encodeURIComponent(t.id)}`, { approve });
        if (!r.ok) { toast(r.error === 'not_pending' ? 'Заявка уже обработана' : errText(r)); closeSheet(); loadAdmList(); return; }
        haptic('ok'); closeSheet();
        toast(approve ? (dep ? 'Зачислено, игрок получил уведомление' : 'Отмечено как выплачено') : 'Заявка отклонена');
        loadAdmList(); loadAdmOverview();
      };
      el.querySelector('#wxOk').onclick = () => act(true);
      el.querySelector('#wxNo').onclick = () => act(false);
      el.querySelector('#wxUser').onclick = () => dossierSheet(t.user_id);
    });
  }

  const supportRow = (t, i) => `<button class="li tap" data-i="${i}"><span class="glyph">✉︎</span><span class="grow">${esc(t.user)} · ${esc(t.topic)}<small>${esc(t.last)}</small><small>#${t.id} · ${esc(fmtWhen(t.at))}</small></span>` +
    `<span class="tag ${t.status === 'open' ? 'new' : ''}">${{ open: 'ответить', answered: 'отвечено', closed: 'закрыт' }[t.status]}</span></button>`;

  // карточка партии: всё, что нужно для проверки, и файл
  async function gameAdminSheet(mid) {
    const g = await api(`/api/app/admin/games/${encodeURIComponent(mid)}`);
    if (!g.ok) { toast(g.error === 'not_found' ? 'Партии с таким ID нет' : errText(g)); return; }
    const res = { white: 'победили белые', black: 'победили чёрные', draw: 'ничья', aborted: 'отменена' }[g.result] || 'ещё идёт';
    const an = { done: 'готова', pending: 'в очереди', processing: 'идёт', error: 'ошибка' }[g.analysis] || 'не проводилась';
    const who = (p, t) => `<div><span>${t}</span><b>${p.id ? `<button class="mini-btn" data-who="${esc(p.id)}">${esc(p.name)}</button>` : esc(p.name)}</b></div>`;
    const hold = { held: 'на проверке', review: 'ждёт вашего решения', released: 'выплачен', refunded: 'возвращён проигравшему' }[g.hold];
    sheet(`<h3>Партия ${esc(g.match_id)}</h3><p>${esc(g.tc)}${g.stake_cents ? ' · ставка ' + usd(g.stake_cents) : ''}${g.tournament ? ' · турнир' : ''}${g.bot ? ' · с ботом' : ''} · ${esc(fmtWhen(g.at))}</p>` +
      `<div class="rows">${who(g.white, 'Белые')}${who(g.black, 'Чёрные')}<div><span>Итог</span><b>${res}${g.reason ? ', ' + esc(g.reason) : ''}</b></div>` +
      `<div><span>Ходов · жалоб</span><b>${g.moves} · ${g.reports}</b></div><div><span>Проверка движком</span><b>${an}</b></div>` +
      (g.white.cpl != null ? `<div><span>Потеря за ход, белые / чёрные</span><b>${g.white.cpl} / ${g.black.cpl}</b></div>` : '') +
      `<div><span>Вне партии, белые / чёрные</span><b>${g.white.away_sec} / ${g.black.away_sec} с</b></div>${hold ? `<div><span>Выигрыш</span><b>${hold}</b></div>` : ''}</div>` +
      `<p class="muted-s">В файле у каждого хода: время, оценка, был ли это ход движка и сколько игрок был вне партии.</p>` +
      `<div class="btns"><button class="cta ghost" id="gaRe">Пере-анализ</button><button class="cta ghost" id="gaSee">На доске</button></div><div class="btns one"><button class="cta" id="gaFile">Скачать партию (PGN)</button></div>`, (el) => {
      el.classList.add('tall');
      const over = !!g.result && g.result !== 'aborted' && g.moves > 0;
      el.querySelector('#gaFile').disabled = el.querySelector('#gaSee').disabled = !over;
      el.querySelector('#gaRe').disabled = !g.analysis;
      el.querySelector('#gaFile').onclick = (e) => gameFile(g.match_id, e.currentTarget, true);
      el.querySelector('#gaSee').onclick = () => { closeSheet(); gv.g = null; state.gameAdmin = state.game = g.match_id; go('game'); };
      el.querySelector('#gaRe').onclick = (e) => reanalyze(g.match_id, e.currentTarget);
      el.querySelectorAll('[data-who]').forEach((b) => { b.onclick = () => dossierSheet(b.dataset.who); });
    });
  }

  // жалоба (админ)
  function reportRow(r, i) {
    const tag = r.accused_banned ? '<span class="tag bad">бан</span>' : (r.accused_reports > 1 ? `<span class="tag bad">${r.accused_reports} жалобы</span>` : '');
    return `<button class="li tap" data-i="${i}"><span class="glyph">⚑</span>` +
      `<span class="grow">${esc(r.accused)}<small>${esc(r.reason_text)} · от ${esc(r.reporter)} · ${esc(fmtWhen(r.at))}</small></span>${tag}</button>`;
  }
  function reportAdminSheet(r) {
    const an = r.analysis ? ({ done: 'готов', pending: 'в очереди', processing: 'идёт', error: 'ошибка' }[r.analysis] || r.analysis) : 'нет';
    sheet(`<h3>Жалоба #${r.id}</h3><p>${esc(r.reason_text)} · ${esc(fmtWhen(r.at))}</p>` +
      `<div class="rows"><div><span>На игрока</span><b>${esc(r.accused)}</b></div>` +
      `<div><span>Подозрение · жалоб всего</span><b>${r.accused_suspicion} · ${r.accused_reports}</b></div>` +
      `<div><span>От</span><b>${esc(r.reporter)}</b></div>` +
      `<div><span>Партия</span><b><button class="mini-btn" id="raGame">${esc(r.match_id)}</button></b></div>` +
      `<div><span>Анализ · CPL игрока</span><b>${an}${r.accused_cpl != null ? ' · ' + r.accused_cpl : ''}</b></div></div>` +
      (r.details ? `<p class="quote">${esc(r.details)}</p>` : '') +
      `<div class="btns"><button class="cta ghost" id="raUser">Досье игрока</button><button class="cta ghost" id="raRe">Пере-анализ</button></div>` +
      `<textarea id="raNote" maxlength="500" placeholder="Комментарий автору жалобы (необязательно)"></textarea>` +
      `<p class="muted-s">«Подтвердить» сообщит автору, что меры приняты. Забанить игрока можно в его досье.</p>` +
      `<div class="btns"><button class="cta ghost" id="raNo">Отклонить</button><button class="cta" id="raOk">Подтвердить</button></div>`, (el) => {
      el.classList.add('tall');
      el.querySelector('#raUser').onclick = () => dossierSheet(r.accused_id);
      el.querySelector('#raGame').onclick = () => gameAdminSheet(r.match_id);
      el.querySelector('#raRe').onclick = (e) => reanalyze(r.match_id, e.currentTarget);
      const act = async (action) => {
        const r2 = await api(`/api/app/admin/reports/${r.id}`, { action, note: el.querySelector('#raNote').value });
        if (!r2.ok) { toast(r2.error === 'not_pending' ? 'Жалоба уже закрыта' : errText(r2)); closeSheet(); loadAdmList(); return; }
        haptic('ok'); closeSheet(); toast(action === 'confirmed' ? 'Жалоба подтверждена, автор получил ответ' : 'Жалоба отклонена');
        loadAdmList(); loadAdmOverview();
      };
      el.querySelector('#raOk').onclick = () => act('confirmed');
      el.querySelector('#raNo').onclick = () => act('dismissed');
    });
  }

  // ML-античит
  function mlBlock(ml) {
    if (!ml || !ml.available) return `<div class="label">ML-АНТИЧИТ</div><p class="muted-s">${esc((ml && ml.reason) || 'нет данных')}</p>`;
    const cls = ml.verdict === 'высокий' ? 'neg' : ml.verdict === 'повышенный' ? 'neg' : '';
    const why = (ml.top || []).map((t) => `<div><span>${esc(t.name)}</span><b>${t.value}</b></div>`).join('');
    return `<div class="label">ML-АНТИЧИТ</div><div class="rows">` +
      `<div><span>Риск по ${ml.games} партиям</span><b class="${cls}">${esc(ml.verdict)} · ${Math.round(ml.probability * 100)}%</b></div>` +
      `<div><span class="muted-s">Главные признаки модели</span><b></b></div>${why}</div>`;
  }
  async function mlSheet() {
    sheet('<p>Загружаем статус…</p>');
    const s = await api('/api/app/admin/ml');
    if (!s.ok) { closeSheet(); toast(errText(s)); return; }
    const m = s.metrics || {};
    const pct = (v) => v == null ? '—' : Math.round(v * 100) + '%';
    const canTrain = s.sklearn && s.pool_cheaters >= s.need_cheaters;
    sheet(`<h3>ML-античит</h3>` +
      `<p>Модель обучена на игроках Lichess: аккаунты, помеченные их модераторами за помощь движка, против обычных. ` +
      `Она добавляет очки подозрения только к партии, которую правила уже сочли подозрительной, и сама никого не банит.</p>` +
      `<div class="rows"><div><span>Модель</span><b>${s.trained ? esc(s.source) : 'не загружена'}</b></div>` +
      (s.trained_at ? `<div><span>Дообучена</span><b>${esc(fmtWhen(s.trained_at))}</b></div>` : '') +
      (m.auc ? `<div><span>Качество на проверочных игроках (AUC)</span><b>${m.auc}</b></div>` +
        `<div><span>Ловит читеров при 1% ложных</span><b>${pct(m.recall_review)}</b></div>` +
        `<div><span>Ловит при 0,2% ложных</span><b>${pct(m.recall_strong)}</b></div>` +
        `<div><span>Обучено на игроках</span><b>${m.train_total} (читеров ${m.train_cheaters})</b></div>` : '') +
      `<div><span>Ваших забаненных (для дообучения нужно ${s.need_cheaters})</span><b>${s.pool_cheaters}</b></div>` +
      `<div><span>Дообучение</span><b>раз в ${s.retrain_hours} ч</b></div>` +
      (s.last_error ? `<div><span>Последняя попытка</span><b class="neg">${s.last_error === 'not_enough_data' ? 'мало своих данных' : 'ошибка'}</b></div>` : '') + `</div>` +
      (!canTrain ? '<p class="muted-s">Дообучение на ваших игроках начнётся само, когда появятся забаненные читеры.</p>' : '') +
      `<div class="btns"><button class="cta ghost" id="mlBack">Закрыть</button>` +
      `<button class="cta" id="mlTrain"${!canTrain || s.training ? ' disabled' : ''}>${s.training ? 'Обучается…' : 'Дообучить'}</button></div>`, (el) => {
      el.querySelector('#mlBack').onclick = closeSheet;
      el.querySelector('#mlTrain').onclick = async () => {
        const r = await api('/api/app/admin/ml/train', {});
        if (!r.ok) { toast(r.error === 'already_training' ? 'Модель уже обучается' : errText(r)); return; }
        haptic('ok'); toast('Дообучение запущено');
        setTimeout(mlSheet, 5000);
      };
    });
  }
  $('admMl').addEventListener('click', () => { haptic('select'); mlSheet(); });
  // Выплаты: выигрыши на проверке и пары с признаками сговора
  async function holdsSheet() {
    sheet('<p>Загружаем…</p>');
    const [h, c] = await Promise.all([api('/api/app/admin/holds'), api('/api/app/admin/collusion')]);
    if (!h.ok) { closeSheet(); toast(errText(h)); return; }
    const review = h.items.filter((x) => x.status === 'review'), waiting = h.items.filter((x) => x.status === 'held');
    const tour = (x) => x.kind === 'tournament';
    const holdRow = (x) => `<div class="hold"><div class="hold-top"><b>${esc(x.winner.name)}</b> ${tour(x) ? '— приз турнира' : `выиграл у <b>${esc(x.loser.name)}</b>`}<span class="val">+${usd(x.amount_cents)}</span></div>` +
      `<small>${tour(x) ? `турнир №${esc(String(x.tournament_id))}` : `ставка ${usd(x.stake_cents)} · партия ${esc(x.match_id)}`}</small>` +
      (x.reasons.length ? `<ul>${x.reasons.map((r) => `<li>${esc(r)}</li>`).join('')}</ul>` : '') +
      (x.status === 'review' ? `<button class="v-chip ${x.verdict ? x.verdict.light : 'gray'}" data-who="${esc(x.winner.id)}">` +
        `${x.verdict ? V_ICON[x.verdict.light] + ' ' + esc(x.verdict.title) + (x.verdict.light !== 'gray' ? ` · ${x.verdict.score}/10` : '') : 'Карточка проверки'} — открыть ›</button>` : '') +
      (x.status === 'review' ? `<div class="btns"><button class="cta ghost" data-hold="${esc(x.match_id)}" data-act="refund" data-tour="${tour(x) ? 1 : ''}">${tour(x) ? 'Не выплачивать' : 'Вернуть проигравшему'}</button>` +
        `<button class="cta" data-hold="${esc(x.match_id)}" data-act="pay">Выплатить</button></div>` : '') + `</div>`;
    const pairs = (c.ok ? c.items : []).map((p) => `<div class="hold"><div class="hold-top"><b>${esc(p.winner.name)}</b> ← <b>${esc(p.loser.name)}</b><span class="muted-s">${p.games} партий</span></div>` +
      `<ul>${p.flags.map((r) => `<li>${esc(r)}</li>`).join('')}</ul></div>`).join('');
    const m = h.money || {};
    const moneyBox = h.money ? `<div class="rows">` +
      `<div><span>Должны игрокам (балансы, заморожено, на проверке)</span><b>${usd(m.owed)}</b></div>` +
      `<div><span>— из них на проверке</span><b>${usd(m.held)}</b></div>` +
      `<div><span>Заработано комиссией за 30 дней</span><b>${usd(m.fees_30d)}</b></div>` +
      `<div><span>Заработано комиссией всего</span><b>${usd(m.fees)}</b></div>` +
      (m.withheld ? `<div><span>Невыплаченные призы нарушителей</span><b>${usd(m.withheld)}</b></div>` : '') +
      `</div><p class="muted-s">В кассе @CryptoBot должно быть не меньше, чем «должны игрокам».</p>` : '';
    sheet(`<h3>Выплаты</h3>` + moneyBox +
      `<p class="muted-s">Выигрыш в партии на деньги и приз турнира приходят после проверки партий. Здесь — те, где проверка нашла причины.</p>` +
      `<div class="label">НА РУЧНОЙ ПРОВЕРКЕ · ${review.length}</div>${review.map(holdRow).join('') || '<p class="muted-s">Нет</p>'}` +
      `<div class="label">ЖДУТ АВТОПРОВЕРКИ · ${waiting.length}</div>${waiting.map(holdRow).join('') || '<p class="muted-s">Нет</p>'}` +
      `<div class="label">ВОЗМОЖНЫЙ СГОВОР ЗА 30 ДНЕЙ</div>${pairs || '<p class="muted-s">Подозрительных пар нет</p>'}` +
      `<div class="btns"><button class="cta ghost" id="hdClose">Закрыть</button></div>`, (el) => {
      el.classList.add('tall');
      el.querySelector('#hdClose').onclick = closeSheet;
      el.querySelectorAll('[data-who]').forEach((b) => { b.onclick = () => { haptic('select'); dossierSheet(b.dataset.who); }; });
      el.querySelectorAll('[data-hold]').forEach((b) => { b.onclick = async () => {
        const pay = b.dataset.act === 'pay';
        if (!confirm(pay ? 'Выплатить?' : b.dataset.tour ? 'Не выплачивать приз турнира?' : 'Не выплачивать выигрыш и вернуть ставку проигравшему?')) return;
        const r = await api(`/api/app/admin/holds/${encodeURIComponent(b.dataset.hold)}`, { action: b.dataset.act });
        if (!r.ok) { toast(r.error === 'already_decided' ? 'Уже решено' : errText(r)); return; }
        haptic('ok'); toast(pay ? 'Выплачено' : b.dataset.tour ? 'Приз не выплачен' : 'Ставка возвращена проигравшему'); holdsSheet();
      }; });
    });
  }
  $('admHolds').addEventListener('click', () => { haptic('select'); holdsSheet(); });
  // Пост «Честная игра» для канала: текст, копирование, публикация (если задан FAIRPLAY_CHANNEL)
  async function fairSheet() {
    sheet('<p>Загружаем…</p>');
    const f = await api('/api/app/admin/fairplay');
    if (!f.ok) { closeSheet(); toast(errText(f)); return; }
    const plain = f.text.replace(/<[^>]+>/g, '');
    const html = esc(f.text).replace(/&lt;b&gt;/g, '<b>').replace(/&lt;\/b&gt;/g, '</b>').replace(/\n/g, '<br>');
    sheet(`<h3>Пост «Честная игра»</h3>` +
      `<p class="muted-s">${f.channel ? `Публикуется сам каждый понедельник в ${esc(f.channel)}.` : 'Канал не задан: чтобы бот публиковал сам, добавьте его админом канала и укажите FAIRPLAY_CHANNEL на сервере. Пока — скопируйте текст.'}</p>` +
      `<div class="fair-post">${html}</div>` +
      `<div class="btns"><button class="cta ghost" id="fpCopy">Скопировать</button>` +
      (f.channel ? `<button class="cta" id="fpPost">Опубликовать сейчас</button>` : `<button class="cta ghost" id="fpClose">Закрыть</button>`) + `</div>`, (el) => {
      el.querySelector('#fpCopy').onclick = async () => {
        try { await navigator.clipboard.writeText(plain); toast('Текст скопирован'); }
        catch (e) { toast('Не удалось скопировать — выделите текст вручную'); }
      };
      const c = el.querySelector('#fpClose'); if (c) c.onclick = closeSheet;
      const pb = el.querySelector('#fpPost');
      if (pb) pb.onclick = async () => {
        if (!confirm('Опубликовать пост в канал сейчас?')) return;
        pb.disabled = true; const r = await api('/api/app/admin/fairplay/post', {}); pb.disabled = false;
        if (!r.ok) { toast(r.error === 'send_failed' ? 'Не отправилось: бот админ канала?' : errText(r)); return; }
        haptic('ok'); toast('Опубликовано');
      };
    });
  }
  $('admFair').addEventListener('click', () => { haptic('select'); fairSheet(); });

  // досье игрока
  async function dossierSheet(id) {
    sheet('<p>Загружаем досье…</p>');
    const d = await api(`/api/app/admin/player/${encodeURIComponent(id)}`);
    if (!d.ok) { closeSheet(); toast(d.error === 'not_found' ? 'Игрок не найден' : errText(d)); return; }
    const p = d.player, s = d.stats;
    const status = p.banned ? `<b class="neg">${p.ban_reason === 'cheat' ? 'забанен за читы' : 'забанен'}</b>` : (p.temp_banned_until && new Date(p.temp_banned_until) > new Date() ? `<b class="neg">бан до ${esc(fmtWhen(p.temp_banned_until))}</b>` : '<b>активен</b>');
    const games = d.games.map((g) => {
      const o = OUTCOME[g.outcome] || [g.outcome, ''];
      const btn = `<button class="mini-btn" data-re="${esc(g.match_id)}">Партия</button>`;
      return `<div class="li"><span class="grow"><span class="${o[1]}">${o[0]}</span> · ${esc(g.opponent)}` +
        `<small>${esc(g.tc)}${g.stake_cents ? ' · ' + usd(g.stake_cents) : ''} · ${esc(fmtWhen(g.at))}${g.cpl != null ? ' · CPL ' + g.cpl : ''}</small></span>${btn}</div>`;
    }).join('');
    const tr = d.trust || {};
    sheet(`<div class="head"><span class="avatar lg">${esc(initials(p.name))}</span><span class="grow"><b>${esc(p.name)}${vb(p.badge) + lv(p)}</b><small>ID ${esc(p.id)} · ${esc(tr.tier_name || '')}${tr.phone_verified ? ' · номер подтверждён' : ''}</small></span>` +
      `<button class="mini-btn" id="dGold">${p.badge === 'admin' ? 'Снять ⭐' : 'Выдать ⭐'}</button></div>` +
      (tr.wager_left_cents ? `<p class="muted-s">Осталось отыграть ${usd(tr.wager_left_cents)}, можно вывести ${usd(tr.withdrawable_cents)}</p>` : '') +
      verdictBlock(d.verdict) +
      `<div class="stats"><div><b>${p.elo}</b><span>ELO</span></div><div><b>${usd(p.balance_cents)}</b><span>баланс</span></div>` +
      `<div><b>${s.avg_cpl != null ? s.avg_cpl : '—'}</b><span>средний CPL</span></div></div>` +
      `<div class="rows"><div><span>Статус</span>${status}</div>` +
      `<div><span>Подозрение · врем. банов</span><b>${p.suspicion} · ${p.temp_bans}</b></div>` +
      `<div><span>Победы / ничьи / поражения</span><b>${s.wins} / ${s.draws} / ${s.losses}</b></div>` +
      `<div><span>Заморожено</span><b>${usd(p.locked_cents)}</b></div>` +
      `<div><span>Проанализировано</span><b>${s.analyzed}</b></div>` +
      `<div><span>Жалоб на игрока (открыто)</span><b>${d.reports.against} (${d.reports.open})</b></div></div>` + acBlock(p, d.anticheat) + mlBlock(d.ml) +
      linksBlock(d.links) +
      `<div class="label">ПОСЛЕДНИЕ ПАРТИИ</div><div class="list" data-empty="Партий нет">${games}</div>` +
      (p.ban_reason !== 'cheat' ? `<button class="cta danger wide" id="dPunish">⚖️ Наказать за читы</button>` : '') +
      `<div class="btns three"><button class="cta ghost" id="dElo">ELO</button><button class="cta ghost" id="dBal">Баланс</button>` +
      `<button class="cta ${p.banned ? '' : 'danger'}" id="dBan">${p.banned ? 'Разбанить' : 'Забанить'}</button></div>`, (el) => {
      el.classList.add('tall');
      el.querySelector('#dElo').onclick = () => eloSheet(p);
      el.querySelector('#dGold').onclick = async () => {
        const r = await api(`/api/app/admin/player/${encodeURIComponent(p.id)}/gold`, { on: p.badge !== 'admin' });
        if (!r.ok) { toast(errText(r)); return; }
        haptic('ok'); toast(p.badge === 'admin' ? 'Золотая галочка снята' : 'Выдана золотая галочка ⭐'); dossierSheet(p.id); loadAdmList();
      };
      el.querySelector('#dBal').onclick = () => balanceSheet(p);
      el.querySelector('#dBan').onclick = () => banSheet(p);
      el.querySelectorAll('[data-dos]').forEach((b) => { b.onclick = () => { haptic('select'); dossierSheet(b.dataset.dos); }; });
      const lc = el.querySelector('#dLinksOk');
      if (lc) lc.onclick = async () => {
        if (!confirm('Разрешить игру на деньги? Подтвердите, что это другой человек с общим телефоном.')) return;
        const r = await api(`/api/app/admin/player/${encodeURIComponent(p.id)}/links/clear`, {});
        if (!r.ok) { toast(errText(r)); return; }
        haptic('ok'); toast('Игра на деньги разрешена'); dossierSheet(p.id);
      };
      const pun = el.querySelector('#dPunish');
      if (pun) pun.onclick = () => { haptic('select'); punishSheet(p); };
      el.querySelectorAll('[data-re]').forEach((b) => { b.onclick = () => gameAdminSheet(b.dataset.re); });
      const clr = el.querySelector('#dClear');
      if (clr) clr.onclick = async () => {
        clr.disabled = true;
        const r = await api(`/api/app/admin/player/${encodeURIComponent(p.id)}/clear_suspicion`, {});
        if (!r.ok) { clr.disabled = false; toast(errText(r)); return; }
        haptic('ok'); toast('Подозрения обнулены'); dossierSheet(p.id); loadAdmList();
      };
    });
  }
  // Связанные аккаунты: тот же телефон (сильная связь) или та же сеть (слабая)
  function linksBlock(L) {
    if (!L || (!L.items.length && !L.banned_link)) return '';
    const rows = L.items.map((x) => `<button class="li tap" data-dos="${esc(x.id)}"><span class="grow">${esc(x.name)}` +
      `<small>${x.via.includes('dev') ? 'тот же телефон' : 'та же сеть (IP) — бывает у семьи и соседей'}</small></span>` +
      (x.banned ? `<span class="tag bad">${x.ban_reason === 'cheat' ? 'бан за читы' : 'бан'}</span>` : '') + '</button>').join('');
    const warn = L.banned_link ? `<div class="links-warn">⛔️ Заходит с того же телефона, что и <b>${esc(L.banned_link.name)}</b>, заблокированный за читы. ` +
      `Игра на деньги закрыта.<button class="cta ghost wide" id="dLinksOk">Разрешить — это другой человек</button></div>` :
      (L.cleared ? '<p class="muted-s">Игра на деньги разрешена админом, несмотря на общий телефон.</p>' : '');
    return `<div class="label">СВЯЗАННЫЕ АККАУНТЫ</div>${warn}${rows ? `<div class="list">${rows}</div>` : ''}`;
  }
  // Античит: за что начислены очки в последних партиях
  const AC_LEVEL = ['чисто', 'точнее обычного', 'подозрительно', 'как движок'];
  // Карточка проверки: светофор, вывод простым языком и признаки «этот игрок / обычно у его уровня»
  const V_ICON = { red: '🔴', yellow: '🟡', green: '🟢', gray: '⚪️' };
  function verdictBlock(v) {
    if (!v) return '';
    const head = `<div class="verdict ${v.light}"><div class="v-top"><span class="v-ic">${V_ICON[v.light] || ''}</span><b>${esc(v.title)}</b>` +
      (v.light !== 'gray' ? `<span class="v-score">${v.score} из 10</span>` : '') + `</div><p>${esc(v.advice)}</p></div>`;
    if (!v.signals || !v.signals.length) return `<div class="label">ПРОВЕРКА НА ЧИТЫ</div>` + head;
    const bar = (s) => {
      if (s.you == null || s.norm == null || s.key === 'jump') return '';
      const max = Math.max(Number(s.you), Number(s.norm), 1) * 1.1;
      const w = (x) => Math.max(3, Math.round(Number(x) / max * 100));
      const lbl = s.key === 'flagged' ? 'проверено партий' : s.key === 'switch' ? 'ходов сразу после выхода' : s.key === 'wl' ? 'честные — не меньше' : 'обычно у его уровня';
      const me = s.key === 'switch' ? 'из них ход движка' : 'этот игрок';
      const pc = s.unit === '%' ? '%' : '';
      return `<div class="v-bars"><div><span>${lbl}</span><i style="width:${w(s.norm)}%"></i><em>${esc(String(s.norm)) + pc}</em></div>` +
        `<div class="me"><span>${me}</span><i style="width:${w(s.you)}%"></i><em>${esc(String(s.you)) + pc}</em></div>` +
        (s.unit && !pc ? `<small>${esc(s.unit)}</small>` : '') + `</div>`;
    };
    const rows = v.signals.map((s) => `<div class="sig ${s.bad ? (s.strength >= 2 ? 'bad strong' : 'bad') : 'ok'}">` +
      `<div class="sig-top"><span class="sig-ic">${s.bad ? '✗' : '✓'}</span><b>${esc(s.title)}</b>` +
      (s.bad ? `<span class="sig-w">${s.strength >= 2 ? 'сильный признак' : 'слабый признак'}</span>` : '') + `</div>` +
      `<p>${esc(s.text)}</p>${s.bad ? bar(s) : ''}</div>`).join('');
    return `<div class="label">ПРОВЕРКА НА ЧИТЫ · ПО ${v.games} ПАРТИЯМ</div>` + head + rows +
      `<details class="v-help"><summary>Как принимать решение</summary><ul>` +
      `<li>🔴 и 3+ сильных признака — бан, выигрыш не выплачивать, ставки вернуть соперникам.</li>` +
      `<li>🟡 — задержать выигрыш, дать сыграть ещё 5 партий без денег и открыть карточку снова.</li>` +
      `<li>🟢 — выплатить.</li>` +
      `<li>Сомневаетесь — не баньте. Ошибочный бан честного игрока вредит сильнее, чем пропущенный читер.</li></ul></details>`;
  }
  function acBlock(p, events) {
    const rows = (events || []).map((e) => {
      const lv = e.level == null ? 'не оценена' : AC_LEVEL[e.level];
      const delta = e.points ? `+${e.points}` : (e.decay ? `−${e.decay}` : '0');
      const m = e.metrics || {};
      const facts = m.acpl != null ? `CPL ${m.acpl} / ожид. ${m.expected} · движок ${Math.round((m.match || 0) * 100)}%` : (e.reasons[0] || '');
      return `<div class="li ac"><span class="grow"><span class="${e.level >= 2 ? 'neg' : ''}">${esc(lv)}</span> · ${esc(e.match_id)}` +
        `<small>${esc(facts)} · ${esc(fmtWhen(e.at))}</small>` +
        (e.level >= 1 ? `<small>${e.reasons.slice(1).map(esc).join(' · ')}</small>` : '') +
        `</span><b class="${e.points ? 'neg' : 'pos'}">${delta}</b></div>`;
    }).join('');
    return `<div class="label">АНТИЧИТ · СЧЁТ ${p.suspicion}` +
      (p.suspicion ? ' <button class="mini-btn" id="dClear">Обнулить</button>' : '') + `</div>` +
      `<div class="list" data-empty="Партий с анализом пока нет">${rows}</div>`;
  }
  const _closeSheet = closeSheet;
  closeSheet = function () { $('sheet').classList.remove('tall'); _closeSheet(); };

  function eloSheet(p) {
    sheet(`<h3>Рейтинг ${esc(p.name)}</h3><p>Сейчас ${p.elo}. Новое значение от 100 до 3500.</p>` +
      `<label class="amount"><span>♛</span><input id="eloIn" inputmode="numeric" value="${p.elo}" aria-label="ELO"></label>` +
      `<div class="btns"><button class="cta ghost" id="eBack">Назад</button><button class="cta" id="eOk">Сохранить</button></div>`, (el) => {
      el.querySelector('#eBack').onclick = () => dossierSheet(p.id);
      el.querySelector('#eOk').onclick = async () => {
        const v = parseInt(el.querySelector('#eloIn').value, 10);
        if (!(v >= 100 && v <= 3500)) { el.querySelector('.amount').classList.add('err'); haptic('error'); return; }
        const r = await api(`/api/app/admin/player/${encodeURIComponent(p.id)}/elo`, { elo: v });
        if (!r.ok) { toast(errText(r)); return; }
        haptic('ok'); toast(`ELO: ${v}`); dossierSheet(p.id); loadAdmList();
      };
    });
  }
  function balanceSheet(p) {
    let sign = 1;
    sheet(`<h3>Баланс ${esc(p.name)}</h3><p>Сейчас ${usd(p.balance_cents)}. Игрок получит уведомление в чат.</p>` +
      `<div class="seg" style="margin:14px 0 0"><button data-s="1" aria-selected="true">Зачислить</button><button data-s="-1">Списать</button></div>` +
      `<label class="amount"><span>$</span><input id="balIn" inputmode="decimal" autocomplete="off" aria-label="Сумма"></label>` +
      `<textarea id="balNote" placeholder="Комментарий (необязательно)" maxlength="120"></textarea>` +
      `<div class="btns"><button class="cta ghost" id="bBack">Назад</button><button class="cta" id="bOk">Зачислить</button></div>`, (el) => {
      const seg = el.querySelector('.seg');
      seg.onclick = (e) => {
        const b = e.target.closest('button'); if (!b) return;
        sign = +b.dataset.s; haptic('select');
        seg.querySelectorAll('button').forEach((x) => x.setAttribute('aria-selected', String(x === b)));
        el.querySelector('#bOk').textContent = sign > 0 ? 'Зачислить' : 'Списать';
      };
      el.querySelector('#bBack').onclick = () => dossierSheet(p.id);
      el.querySelector('#bOk').onclick = async () => {
        const c = toCents(el.querySelector('#balIn').value);
        if (!(c > 0) || (sign < 0 && c > p.balance_cents)) { el.querySelector('.amount').classList.add('err'); haptic('error'); return; }
        const r = await api(`/api/app/admin/player/${encodeURIComponent(p.id)}/balance`, { cents: sign * c, comment: el.querySelector('#balNote').value });
        if (!r.ok) { toast(errText(r)); return; }
        haptic('ok'); toast(`${sign > 0 ? 'Зачислено' : 'Списано'} ${usd(c)}`); dossierSheet(p.id); loadAdmList(); loadAdmOverview();
      };
    });
  }
  // Наказание за читы: сначала план (кому сколько вернётся), потом подтверждение
  async function punishSheet(p, days = 30) {
    sheet('<p>Считаем…</p>');
    const r = await api(`/api/app/admin/player/${encodeURIComponent(p.id)}/punish?days=${days}`);
    if (!r.ok) { dossierSheet(p.id); toast(errText(r)); return; }
    const back = r.victims.reduce((a, v) => a + v.cents, 0);
    const vrows = r.victims.map((v) => `<div class="li"><span class="grow">${esc(v.name)}<small class="wrap">` +
      [v.games ? `${v.games} парт. выплачено читеру` : '', v.held ? `${v.held} на проверке` : '', v.elo ? `рейтинг +${v.elo}` : ''].filter(Boolean).join(' · ') +
      `</small></span><b class="pos">${v.cents ? '+' + usd(v.cents) : ''}</b></div>`).join('');
    sheet(`<h3>Наказать ${esc(r.name)} за читы?</h3>` +
      `<div class="seg" id="pDays">${[7, 30, 90].map((d) => `<button aria-selected="${d === days}" data-d="${d}">${d} дней</button>`).join('')}</div>` +
      `<p class="muted-s">Выигрыши за этот срок вернутся его соперникам.</p>` +
      `<div class="rows">` +
      `<div><span>Баланс читера</span><b>${usd(r.balance_cents)}</b></div>` +
      (r.withdraw_pending_cents ? `<div><span>Заявки на вывод — отменить</span><b>${usd(r.withdraw_pending_cents)}</b></div>` : '') +
      (r.held_count ? `<div><span>Выигрыши на проверке — не выплачивать</span><b>${r.held_count} · ${usd(r.held_cents)}</b></div>` : '') +
      `<div><span>Уже выплачено ему за ${r.days} дн.</span><b>${r.paid_games} · ${usd(r.paid_cents)}</b></div>` +
      `<div><span>Вернётся пострадавшим</span><b class="pos">${usd(back)}</b></div>` +
      (r.fees_refunded ? `<div><span>— из них комиссия от приложения</span><b>${usd(r.fees_refunded)}</b></div>` : '') +
      `<div><span>Изъять в пользу приложения</span><b>${usd(r.confiscated_cents)}</b></div></div>` +
      (r.to_victims_from_balance + (r.withdraw_pending_cents || 0) < r.paid_cents ? `<p class="muted-s">Денег на балансе не хватает, чтобы вернуть всё: пострадавшие получат, сколько есть, начиная с последних партий.</p>` : '') +
      (r.locked_cents ? `<p class="muted-s">Заморожено в идущих партиях ${usd(r.locked_cents)} — останется до их конца.</p>` : '') +
      `<div class="label">ПОСТРАДАВШИЕ · ${r.victims.length}</div><div class="list" data-empty="Пострадавших за этот срок нет">${vrows}</div>` +
      `<p class="muted-s">Игрок будет заблокирован навсегда с отметкой «за читы». Пострадавшие получат уведомление. Отменить деньги потом нельзя.</p>` +
      `<div class="btns"><button class="cta ghost" id="pBack">Назад</button><button class="cta danger" id="pOk">Наказать</button></div>`, (el) => {
      el.classList.add('tall');
      el.querySelectorAll('[data-d]').forEach((b) => { b.onclick = () => punishSheet(p, Number(b.dataset.d)); });
      el.querySelector('#pBack').onclick = () => dossierSheet(p.id);
      el.querySelector('#pOk').onclick = async () => {
        if (!confirm(`Наказать ${r.name}? Деньги вернутся пострадавшим, это нельзя отменить.`)) return;
        const b = el.querySelector('#pOk'); b.disabled = true;
        const x = await api(`/api/app/admin/player/${encodeURIComponent(p.id)}/punish`, { days });
        b.disabled = false;
        if (!x.ok) { toast(x.error === 'already_punished' ? 'Уже наказан' : errText(x)); return; }
        haptic('warning');
        toast(`Наказан. Пострадавшим ${usd(x.victims.reduce((a, v) => a + v.cents, 0))}` + (x.skipped_withdrawals && x.skipped_withdrawals.length ? ', один вывод уже уходит — проверьте заявки' : ''));
        dossierSheet(p.id); loadAdmList(); loadAdmOverview();
      };
    });
  }
  function banSheet(p) {
    const ban = !p.banned;
    sheet(`<h3>${ban ? 'Забанить' : 'Разбанить'} ${esc(p.name)}?</h3>` +
      `<p>${ban ? 'Бан навсегда: игрок не сможет искать партии, играть с ботом и создавать вызовы.' : 'Полная разблокировка: бан снимается, счётчик подозрений и временные баны сбрасываются.'}</p>` +
      `<div class="btns"><button class="cta ghost" id="kBack">Назад</button><button class="cta ${ban ? 'danger' : ''}" id="kOk">${ban ? 'Забанить' : 'Разбанить'}</button></div>`, (el) => {
      el.querySelector('#kBack').onclick = () => dossierSheet(p.id);
      el.querySelector('#kOk').onclick = async () => {
        const r = await api(`/api/app/admin/player/${encodeURIComponent(p.id)}/ban`, { banned: ban });
        if (!r.ok) { toast(r.error === 'self_ban' ? 'Себя забанить нельзя' : errText(r)); return; }
        haptic(ban ? 'warning' : 'ok'); toast(ban ? 'Игрок забанен' : 'Игрок разбанен'); dossierSheet(p.id); loadAdmList(); loadAdmOverview();
      };
    });
  }
  async function reanalyze(mid, btn) {
    if (btn) btn.disabled = true;
    const r = await api('/api/app/admin/reanalyze', { match_id: mid });
    if (btn) btn.disabled = false;
    if (!r.ok) { toast(r.error === 'not_in_queue' ? 'Партии нет в очереди анализа' : errText(r)); return; }
    haptic('ok'); toast('Партия отправлена на пере-анализ');
  }
  $('admReanalyze').addEventListener('click', () => {
    sheet(`<h3>Найти партию</h3><p>ID партии приходит в жалобе и в вопросе игрока. Игрок видит его внизу экрана партии.</p>` +
      `<label class="amount"><span>#</span><input id="reIn" autocomplete="off" autocapitalize="none" aria-label="ID партии"></label>` +
      `<div class="btns"><button class="cta ghost" id="rBack">Отмена</button><button class="cta" id="rOk">Открыть</button></div>`, (el) => {
      el.querySelector('#rBack').onclick = () => closeSheet();
      el.querySelector('#rOk').onclick = () => {
        const v = el.querySelector('#reIn').value.trim();
        if (!v) { el.querySelector('.amount').classList.add('err'); return; }
        gameAdminSheet(v);
      };
    });
  });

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

  // ---------------------------------------------------------------- полный экран на компьютере
  // Telegram Desktop и macOS открывают Mini App маленьким «телефонным» окном; полный экран — Bot API 8.0+.
  const DESKTOP = tg && ['tdesktop', 'macos', 'unigram'].includes(tg.platform);
  const canFullscreen = () => !!(DESKTOP && tg.requestFullscreen && tg.isVersionAtLeast && tg.isVersionAtLeast('8.0'));
  function applyFullscreen() {
    if (!canFullscreen()) return;
    try {
      if (prefs.fullscreen && !tg.isFullscreen) tg.requestFullscreen();
      else if (!prefs.fullscreen && tg.isFullscreen) tg.exitFullscreen();
    } catch (e) { /* клиент отказал */ }
  }

  // ---------------------------------------------------------------- старт
  const skipSplash = () => { if (window.ChessSplash) window.ChessSplash.skip(); };
  async function boot() {
    if (tg) {
      tg.ready();
      tg.expand();
      applyFullscreen();
      try { tg.onEvent('fullscreenFailed', (e) => { if (e && e.error === 'UNSUPPORTED') return; console.warn('fullscreen', e); }); } catch (e) { /* нет */ }
      try { tg.setHeaderColor('#211F2F'); tg.setBackgroundColor('#211F2F'); tg.setBottomBarColor && tg.setBottomBarColor('#211F2F'); } catch (e) { /* старый клиент */ }
      try { tg.disableVerticalSwipes && tg.disableVerticalSwipes(); } catch (e) { /* нет */ }
      tg.BackButton.onClick(() => { if (!$('sheetWrap').hidden) closeSheet(); else if (state.screen === 'search') $('searchCancel').click(); else go(state.screen === 'game' ? (gv.queue ? 'coach' : 'games') : state.screen === 'train' ? 'coach' : 'lobby'); });
      if (tg.CloudStorage) {
        tg.CloudStorage.getItem(PREFS_KEY, (err, val) => {
          if (!err && val) { Object.assign(prefs, safeJson(val)); localStorage.setItem(PREFS_KEY, JSON.stringify(prefs)); applyFullscreen(); }
        });
      }
    }
    if (!tg || !tg.initData) { go('outside'); $('menuBtn').hidden = true; $('balanceChip').hidden = true; return; }
    renderLobby();
    go('lobby');
    const me = await loadMe();
    if (!me) return;
    if (me.ban) skipSplash();
    if (me.ban) toast(me.ban_kind === 'cheat' ? 'Аккаунт заблокирован за нечестную игру' : 'Доступ к играм ограничен');
    // Вернулись в приложение во время поиска — продолжаем с того же места
    const st = await api('/api/app/search/status');
    if (st.ok && (st.state === 'queued' || st.state === 'found')) { skipSplash(); state.searchStarted = Date.now(); go('search'); applyStatus(st); }
    const startParam = tg.initDataUnsafe && tg.initDataUnsafe.start_param;
    // Экран из ссылки: t.me/бот?startapp=wallet или кнопка бота …/app#admin
    const target = startParam || location.hash.slice(1);
    if (target === 'report') { go('profile'); reportSheet(); return; }
    if (target === 'tournaments') { go('tournaments'); return; }
    const tm = /^tournament-(\d+)$/.exec(target || '');
    if (tm) { state.tour = +tm[1]; go('tournament'); return; }
    const gm = /^game-([\w-]{1,64})$/.exec(target || '');
    if (gm) { state.game = gm[1]; state.gameAsk = true; go('game'); return; }
    const sm = /^support-(\d{1,9})$/.exec(target || '');
    if (sm) { go('support'); threadSheet(+sm[1]); return; }
    const cm = /^complain-([\w-]{1,64})$/.exec(target || '');
    if (cm) { go('support'); reportGame(cm[1]); return; }
    const am = /^admin-(support|reports)$/.exec(target || '');
    if (am && me.is_admin) { adm.tab = am[1]; go('admin'); return; }
    const deep = { support: 'support', top: 'top', games: 'games', puzzles: 'puzzles', coach: 'coach', wallet: 'wallet', profile: 'profile', style: 'style', bot: 'lobby:1', invite: 'lobby:2',
      admin: me.is_admin ? 'admin' : '' }[target];
    if (deep && state.screen === 'lobby') { const [sc, m] = deep.split(':'); if (m) setMode(+m); go(sc); }
  }
  boot();
})();
