/* Звуки партии. Файлов нет: стук фигуры и сигналы синтезируются в браузере (Web Audio),
   поэтому ничего не скачивается и звучит без задержки. Выключаются в профиле («Звуки»). */
(() => {
  'use strict';
  let ctx = null, out = null, noise = null;
  const enabled = () => {
    try { return (JSON.parse(localStorage.getItem('chess_prefs')) || {}).sound !== false; } catch (e) { return true; }
  };
  function audio() {
    if (ctx) return ctx;
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) return null;
    ctx = new AC();
    out = ctx.createGain(); out.gain.value = 0.5; out.connect(ctx.destination);
    noise = ctx.createBuffer(1, Math.floor(ctx.sampleRate * 0.12), ctx.sampleRate);
    const d = noise.getChannelData(0);
    for (let i = 0; i < d.length; i++) d[i] = Math.random() * 2 - 1;
    return ctx;
  }
  // Телефоны разрешают звук только после касания — включаем на первом же
  function unlock() {
    if (!enabled()) return;
    const c = audio();
    if (c && c.state !== 'running') c.resume().catch(() => {});
  }
  ['pointerdown', 'touchend', 'keydown'].forEach((ev) => document.addEventListener(ev, unlock, { passive: true }));

  // Деревянный стук: короткий шум через фильтр и низкий «корпус» доски
  function knock(t, freq, vol) {
    const n = ctx.createBufferSource(), f = ctx.createBiquadFilter(), g = ctx.createGain();
    n.buffer = noise; f.type = 'bandpass'; f.frequency.value = freq * 6; f.Q.value = 1.1;
    g.gain.setValueAtTime(vol, t); g.gain.exponentialRampToValueAtTime(0.001, t + 0.05);
    n.connect(f); f.connect(g); g.connect(out); n.start(t); n.stop(t + 0.1);
    tone(t, freq, vol * 0.9, 0.09, 'sine', freq * 0.6);
  }
  function tone(t, freq, vol, len, type, slide) {
    const o = ctx.createOscillator(), g = ctx.createGain();
    o.type = type || 'sine'; o.frequency.setValueAtTime(freq, t);
    if (slide) o.frequency.exponentialRampToValueAtTime(slide, t + len);
    g.gain.setValueAtTime(0.0001, t); g.gain.exponentialRampToValueAtTime(vol, t + 0.006);
    g.gain.exponentialRampToValueAtTime(0.0001, t + len);
    o.connect(g); g.connect(out); o.start(t); o.stop(t + len + 0.02);
  }
  const KINDS = {
    move: (t) => knock(t, 210, 0.8),
    capture: (t) => { knock(t, 300, 0.9); knock(t + 0.055, 170, 0.9); },
    check: (t) => { knock(t, 230, 0.8); tone(t + 0.05, 880, 0.22, 0.16, 'triangle'); },
    start: (t) => { tone(t, 523, 0.2, 0.18, 'triangle'); tone(t + 0.12, 784, 0.2, 0.25, 'triangle'); },
    win: (t) => [523, 659, 784, 1047].forEach((f, i) => tone(t + i * 0.1, f, 0.24, 0.35, 'triangle')),
    loss: (t) => [392, 330, 262].forEach((f, i) => tone(t + i * 0.15, f, 0.22, 0.4, 'triangle')),
    draw: (t) => [440, 440].forEach((f, i) => tone(t + i * 0.18, f, 0.2, 0.25, 'triangle')),
    low: (t) => [0, 0.14, 0.28].forEach((d) => tone(t + d, 988, 0.22, 0.08, 'square')),
    good: (t) => { tone(t, 659, 0.2, 0.14, 'triangle'); tone(t + 0.09, 988, 0.2, 0.22, 'triangle'); },
    bad: (t) => tone(t, 196, 0.3, 0.22, 'triangle', 130),
  };
  function play(kind) {
    if (!KINDS[kind] || !enabled() || document.hidden) return false;
    const c = audio();
    if (!c) return false;
    if (c.state !== 'running') { c.resume().catch(() => {}); if (c.state !== 'running') return false; }
    try { KINDS[kind](c.currentTime + 0.005); } catch (e) { return false; }
    (window.__sounds = window.__sounds || []).push(kind); if (window.__sounds.length > 50) window.__sounds.shift();
    return true;
  }
  // Какой звук у хода: по позициям до и после (стало меньше фигур — взятие)
  function forMove(before, after, inCheck) {
    const count = (fen) => (String(fen).split(' ')[0].match(/[a-z]/gi) || []).length;
    play(inCheck ? 'check' : count(after) < count(before) ? 'capture' : 'move');
  }
  window.ChessSound = { play, forMove, unlock };
})();
