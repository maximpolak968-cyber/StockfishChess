/* Заставка «Последний ход»: 3D-финал партии Морфи (Париж, 1858) — 16.Фb8+ К:b8 17.Лd8×.
   Полный ролик при каждом входе в приложение, касание закрывает. Под ним приложение
   загружается как обычно. Не мешает игре: нет при возврате из партии и пока партия идёт.
   Телефон не успевает — та же сцена с упрощённой графикой. Фигура без 3D остаётся только
   на случай, когда 3D невозможно: нет WebGL или библиотека не скачалась. */
(() => {
  'use strict';
  const LIB = 'https://cdnjs.cloudflare.com/ajax/libs/three.js/r128/three.min.js';
  const SRI = 'sha512-dLxUelApnYxpLt6K2iomGngnHO83iUvZytA3YjDUCjT0HDOHKXnVYdf3hU4JjM8uEhxf9nD1/ey98U3t2vZ0qQ==';
  const WAIT_LIB_MS = 6000, GAME_MS = 10 * 60e3, END = 4.3;
  const tg = window.Telegram && window.Telegram.WebApp;
  const get = (k) => { try { return localStorage.getItem(k); } catch (e) { return null; } };
  const put = (k, v) => { try { localStorage.setItem(k, v); } catch (e) { /* нет места или запрещено */ } };

  let root = null, timer = 0, raf = 0, G = null, over = true;
  const api = window.ChessSplash = { mode: 'none', skip: () => finish(true) };

  function wanted() {
    if (!tg || !tg.initData) return false;
    if (document.referrer.startsWith(location.origin + '/')) return false;   // со страницы партии или условий
    return Date.now() - (+get('in_game') || 0) > GAME_MS;
  }
  if (!wanted()) return;
  try { ['splash_day', 'splash_snap', 'splash_lite'].forEach((k) => localStorage.removeItem(k)); } catch (e) { /* от первой версии */ }

  const buzz = (kind) => {
    try { if ((JSON.parse(get('chess_prefs')) || {}).haptics !== false) tg.HapticFeedback.impactOccurred(kind); } catch (e) { /* нет вибрации */ }
  };

  over = false;
  root = document.createElement('div');
  root.className = 'splash wait'; root.setAttribute('aria-hidden', 'true');
  root.innerHTML = '<div class="sp-pic"><img class="sp-king" src="/web/static/img/wK.svg" alt=""></div><div class="sp-top"></div><div class="sp-flash"></div>'
    + `<div class="sp-word"><b>${[...'Шахматы'].map((c, i) => `<i style="--i:${i}">${c}</i>`).join('')}</b><span></span></div><div class="sp-skip">Нажмите, чтобы пропустить</div>`;
  document.body.appendChild(root);
  const el = (c) => root.querySelector(c), pic = el('.sp-pic'), flash = el('.sp-flash');
  root.addEventListener('click', () => finish(true));   // именно click: касание не провалится в кнопку под заставкой
  const after = (ms, f) => { clearTimeout(timer); timer = setTimeout(f, ms); };

  function finish(fast) {
    if (over) return;
    over = true; clearTimeout(timer); cancelAnimationFrame(raf);
    root.classList.add('out'); if (fast) root.classList.add('fast');
    setTimeout(() => {
      root.remove();
      if (G) { try { G.r.dispose(); G.r.forceContextLoss(); } catch (e) { /* уже освобождено */ } G = null; }
    }, fast ? 180 : 420);
  }

  // Пока качается библиотека, на экране дышит король; касание работает сразу
  api.mode = 'wait';
  const lib = document.createElement('script');
  lib.src = LIB; lib.integrity = SRI; lib.crossOrigin = 'anonymous';
  lib.onload = () => { if (!over && api.mode === 'wait') play3d(); };
  lib.onerror = () => { if (!over && api.mode === 'wait') lite(); };
  document.head.appendChild(lib);
  after(WAIT_LIB_MS, lite);

  function lite() {
    api.mode = 'lite'; root.className = 'splash lite named';
    after(1400, () => finish());
  }

  function simplify() {
    G.r.setPixelRatio(1); G.r.setSize(innerWidth, innerHeight);
    put('splash_low', Date.now());
  }
  function play3d() {
    clearTimeout(timer);
    try { G = build(); if (Date.now() - (+get('splash_low') || 0) < 30 * 864e5) simplify(); pose(0); } catch (e) { console.warn('splash', e); G = null; return lite(); }
    api.mode = 'full';
    pic.innerHTML = ''; pic.appendChild(G.r.domElement); root.className = 'splash full';
    let t = 0, last = 0, frames = 0, slow = 0, b1 = false, b2 = false;
    after(9000, () => finish());   // страховка: кадры могут встать
    const step = (now) => {
      if (over) return;
      const dt = last ? Math.min(0.1, (now - last) / 1000) : 0; last = now; t += dt;
      if (++frames > 3 && dt > 0.05 && ++slow === 8) simplify();
      pose(Math.min(t, END));
      if (t > 1.62 && !b1) { b1 = true; buzz('light'); }
      if (t > 2.3 && !b2) { b2 = true; buzz('heavy'); }
      if (t > 2.9) root.classList.add('named');
      if (t >= END) return finish();
      raf = requestAnimationFrame(step);
    };
    raf = requestAnimationFrame(step);
  }

  // ---- сцена
  const PI = Math.PI, cl = (x) => Math.max(0, Math.min(1, x)), seg = (t, a, b) => cl((t - a) / (b - a)), mix = (a, b, k) => a + (b - a) * k;
  const outc = (x) => 1 - Math.pow(1 - x, 3), io = (x) => (x < 0.5 ? 4 * x * x * x : 1 - Math.pow(-2 * x + 2, 3) / 2);
function build() {
  const T = window.THREE, W = innerWidth, H = innerHeight, r=new T.WebGLRenderer({antialias:true,alpha:false});
    r.setPixelRatio(Math.min(devicePixelRatio || 1, 2, 1600 / Math.max(W, H)));
    r.setSize(W, H);
    r.shadowMap.enabled=true;
    r.shadowMap.type=T.PCFSoftShadowMap;
    r.outputEncoding=T.sRGBEncoding;
    r.toneMapping=T.ACESFilmicToneMapping;
    r.toneMappingExposure=.95;
 const s=new T.Scene();s.background=new T.Color('#100f20');s.fog=new T.Fog('#100f20',13,27);
    const cam=new T.PerspectiveCamera(46,W/H,.1,60);
 s.add(new T.HemisphereLight('#b9b4ff','#1a1830',.4));
    const k=new T.SpotLight('#fff1d8',1.25,40,.62,.6,1);
    k.position.set(-6,11,5);
    k.target.position.set(0,0,-1);
    k.castShadow=true;
    k.shadow.mapSize.set(1024,1024);
    k.shadow.bias=-.0006;
    k.shadow.radius=4;
    s.add(k,k.target);
 const rim=new T.DirectionalLight('#8d82ff',.8);
    rim.position.set(6,4,-9);
    s.add(rim);
    const gold=new T.PointLight('#f2cf63',0,7);
    s.add(gold);
 const M=(c,o)=>new T.MeshPhysicalMaterial({color:c,roughness:.34,metalness:.05,clearcoat:.7,clearcoatRoughness:.25,...o}),wm=M('#efeafc'),bm=M('#171329',{roughness:.25,metalness:.25}),l=M('#b5aee0',{roughness:.55,clearcoat:.25}),d=M('#39326f',{roughness:.5,clearcoat:.25});
 const bx=new T.BoxGeometry(.985,.2,.985);for(let i=0;i<64;i++){const m=new T.Mesh(bx,(i%8+(i>>3))%2?d:l);
    m.position.set(i%8-3.5,-.1,(i>>3)-3.5);
    m.receiveShadow=true;
    s.add(m)}
 const ed=new T.Mesh(new T.BoxGeometry(8.7,.34,8.7),M('#231f3c'));
    ed.position.y=-.2;
    ed.receiveShadow=true;
    s.add(ed);
 const lathe=p=>new T.LatheGeometry(p.map(q=>new T.Vector2(...q)),40),base=h=>[[0,0],[.35,0],[.37,.05],[.36,.11],[.29,.15],[.27,.22],[.17,h*.42],[.13,h*.72],[.14,h*.78],[.24,h*.8],[.24,h*.84],[.15,h*.87]];
 const sph=(r,y,sy=1)=>{const g=new T.SphereGeometry(r,28,20);g.scale(1,sy,1);g.translate(0,y,0);return g},box=(a,b,c,y,x=0,z=0)=>{const g=new T.BoxGeometry(a,b,c);g.translate(x,y,z);return g};
 const kn=new T.Shape();[[-.2,.2],[-.17,.5],[-.04,.68],[-.2,.66],[-.33,.56],[-.42,.64],[-.38,.8],[-.2,1],[-.12,1.16],[-.06,1.3],[.02,1.17],[.17,1.07],[.27,.86],[.3,.55],[.24,.2]].forEach(([x,y],i)=>i?kn.lineTo(x,y):kn.moveTo(x,y));
 const kg=new T.ExtrudeGeometry(kn,{depth:.13,bevelEnabled:true,bevelThickness:.07,bevelSize:.05,bevelSegments:5,curveSegments:8});
    kg.translate(0,0,-.065);
 const F={p:[lathe([[0,0],[.3,0],[.32,.05],[.3,.1],[.22,.15],[.13,.36],[.11,.5],[.19,.53],[.19,.56],[.08,.59]]),sph(.17,.7)],
 r:[lathe([[0,0],[.35,0],[.37,.05],[.35,.12],[.27,.17],[.21,.4],[.19,.68],[.27,.73],[.27,.93],[.18,.93],[.18,.85],[0,.85]]),...[0,1,2,3,4,5].map(i=>{const g=box(.11,.1,.08,.97,.225);g.rotateY(i*PI/3);return g})],
 n:[lathe([[0,0],[.35,0],[.37,.05],[.35,.12],[.28,.17],[.27,.23],[0,.24]]),kg],
 b:[lathe(base(1.1)),sph(.18,1.12,1.35),sph(.055,1.4)],
 q:[lathe([...base(1.35),[.17,1.28],[.27,1.5],[.2,1.5],[.1,1.46],[0,1.47]]),sph(.08,1.55),...Array.from({length:9},(_,i)=>{const g=sph(.042,1.52);g.translate(Math.cos(i*PI/4.5)*.24,0,Math.sin(i*PI/4.5)*.24);return g})],
 k:[lathe([...base(1.45),[.16,1.35],[.25,1.6],[.2,1.64],[0,1.7]]),box(.075,.3,.075,1.83),box(.22,.075,.075,1.86)]};
 const P={};'4kb1r/p2n1ppp/4q3/4p1B1/4P3/1Q6/PPP2PPP/2KR4'.split('/').forEach((row,z)=>{let x=0;for(const ch of row){if(+ch){x+=+ch;continue}const w=ch<'a',g=new T.Group(),inner=new T.Group();F[ch.toLowerCase()].forEach(o=>{const m=new T.Mesh(o,w?wm:bm);
    m.castShadow=m.receiveShadow=true;inner.add(m)});g.add(inner);g.position.set(x-3.5,0,z-3.5);if(ch==='n'||ch==='N')inner.rotation.y=w?PI/2:-.5;
    s.add(g);P[ch+x+z]={g,inner};x++}});
 return {r,s,cam,gold,Q:P.Q15,N:P.n31,R:P.R37,K:P.k40}}
  function pose(t) {
 const{cam,gold,Q,N,R,K}=G,q=io(seg(t,.5,1)),n=io(seg(t,1.25,1.65)),r=seg(t,1.95,2.3)**2.2;
 Q.g.position.set(-2.5,0,mix(1.5,-3.5,q));
    const off=seg(t,1.56,2.3);
    Q.g.position.x-=off*5;
    Q.g.position.y=off*2.4-off*off*5;
    Q.g.position.z-=off*1.5;
    Q.g.rotation.z=off*5;
    Q.g.visible=off<1;
 N.g.position.set(mix(-.5,-2.5,n),Math.sin(n*PI)*1.3,mix(-2.5,-3.5,n));
    R.g.position.set(-.5,0,mix(3.5,-3.5,r));
 const f=seg(t,2.5,3.05),fa=f<.72?(f/.72)**2:1-Math.sin((f-.72)/.28*PI)*.06;
    K.g.rotation.y=-.35;
    K.inner.position.z=.34;
    K.inner.rotation.x=0;
    const a=fa*(PI/2-.1),y=.34;
    K.inner.position.set(0,Math.sin(a)*y*.95,y-Math.cos(a)*y);
    K.inner.rotation.x=a;
 const im=seg(t,2.28,2.75),sh=im>0?(1-im)**2*.14:0;
    gold.position.set(-.5,.7,-2.9);
    gold.intensity=im>0?6*(1-im)+1:0;
 const A=[[-6.5,8.5,10.5],[-5.2,5.4,4.6],[-4.6,4,3.4],[-4.9,2.1,.9]],B=[[-.6,0,-.4],[-1.6,.2,-2.5],[-.7,.4,-2.7],[-.05,.75,-2.75]],u=[io(seg(t,0,1.15)),io(seg(t,1.2,2.15)),outc(seg(t,2.2,4.2))];
 const v=S=>{let p=S[0];u.forEach((k,i)=>p=p.map((x,j)=>mix(x,S[i+1][j],k)));return p},p=v(A),b=v(B);
    cam.position.set(p[0]+Math.sin(t*91)*sh,p[1]+Math.sin(t*77)*sh,p[2]);
    cam.lookAt(...b);
    G.r.render(G.s,cam);flash.style.opacity=im>0?.5*(1-im)**3:0;
  }
})();
