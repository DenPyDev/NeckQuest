/* NeckQuest interactive demo logic — runs entirely in the browser.
   No device, no server: the EMG signal is synthesized so the recognition
   logic (rolling RMS vs. a personal threshold) can be shown live. */
(function () {
  'use strict';

  // ── tab switching ─────────────────────────────────────────────────────────
  var tabs = Array.prototype.slice.call(document.querySelectorAll('.tab'));
  var panels = Array.prototype.slice.call(document.querySelectorAll('.panel'));
  tabs.forEach(function (t) {
    t.addEventListener('click', function () {
      tabs.forEach(function (x) { x.classList.remove('active'); });
      panels.forEach(function (p) { p.classList.remove('active'); });
      t.classList.add('active');
      var p = document.getElementById(t.dataset.panel);
      if (p) p.classList.add('active');
    });
  });

  // ── shared helpers ─────────────────────────────────────────────────────────
  function fitCanvas(cv) {
    var dpr = window.devicePixelRatio || 1;
    var w = cv.clientWidth, h = cv.clientHeight;
    cv.width = Math.round(w * dpr);
    cv.height = Math.round(h * dpr);
    var ctx = cv.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    return ctx;
  }

  // ══════════════════════════════════════════════════════════════════════════
  //  LIVE CLASSIFY
  // ══════════════════════════════════════════════════════════════════════════
  var LIVE_THR = 0.22;       // normalized RMS threshold (rest vs tense)
  var cv = document.getElementById('live-scope');
  var ctx = fitCanvas(cv);
  window.addEventListener('resize', function () { ctx = fitCanvas(cv); });

  var N = 480;                       // samples shown across the scope
  var sig = new Float32Array(N);     // rolling raw-ish EMG (centred ±1)
  var amp = 0.05, targetAmp = 0.05;  // current / target envelope
  var mode = 'relax';                // 'relax' | 'tense'
  var auto = true;
  var autoT = 0;
  var phase = 0;

  var elState = document.getElementById('live-state');
  var elMain  = document.getElementById('live-main');
  var elSub   = document.getElementById('live-sub');
  var elRms   = document.getElementById('ro-rms');
  var elCls   = document.getElementById('ro-class');
  var elConf  = document.getElementById('ro-conf');
  var elAcc   = document.getElementById('live-acc');

  function setMode(m) {
    mode = m;
    targetAmp = (m === 'tense') ? 0.55 : 0.05;
    document.getElementById('btn-relax').classList.toggle('is-on', m === 'relax');
    document.getElementById('btn-tense').classList.toggle('is-on', m === 'tense');
  }

  document.getElementById('btn-relax').addEventListener('click', function () {
    auto = false; document.getElementById('btn-auto').classList.remove('is-on'); setMode('relax');
  });
  document.getElementById('btn-tense').addEventListener('click', function () {
    auto = false; document.getElementById('btn-auto').classList.remove('is-on'); setMode('tense');
  });
  document.getElementById('btn-auto').addEventListener('click', function () {
    auto = !auto;
    this.classList.toggle('is-on', auto);
  });
  document.getElementById('btn-auto').classList.add('is-on');

  function rmsOf(arr, from) {
    var s = 0, n = 0;
    for (var i = from; i < arr.length; i++) { s += arr[i] * arr[i]; n++; }
    return Math.sqrt(s / Math.max(1, n));
  }

  function drawLive(dt) {
    // auto cycle relax <-> tense
    if (auto) {
      autoT += dt;
      if (autoT > 3800) { autoT = 0; setMode(mode === 'relax' ? 'tense' : 'relax'); }
    }
    // ease envelope toward target, push a few new samples
    amp += (targetAmp - amp) * Math.min(1, dt / 350);
    var push = 8;
    for (var k = 0; k < push; k++) {
      sig.copyWithin(0, 1);
      phase += 0.45;
      // EMG-like: band-ish noise modulated by the envelope
      var v = (Math.random() * 2 - 1) * 0.8 + Math.sin(phase * 3.1) * 0.2;
      sig[N - 1] = v * amp;
    }

    var rms = rmsOf(sig, N - 100);     // 100-sample window, like the firmware
    var isTense = rms > LIVE_THR;
    var dist = Math.abs(rms - LIVE_THR);
    var conf = Math.max(0.5, Math.min(0.99, 0.5 + dist * 2.4));

    // banner
    elState.className = 'state ' + (isTense ? 'tense' : 'relaxed');
    elMain.textContent = isTense ? 'TENSE' : 'RELAXED';
    elSub.textContent = isTense ? 'Left trapezius contracted' : 'Left trapezius at rest — good posture';
    elAcc.innerHTML = '<b>' + Math.round(conf * 100) + '%</b>confidence';
    elRms.textContent = rms.toFixed(3);
    elCls.textContent = isTense ? 'CONTRACT' : 'RELAX';
    elCls.className = 'val ' + (isTense ? 'tense' : 'relax');
    elConf.textContent = Math.round(conf * 100) + '%';

    // draw waveform
    var w = cv.clientWidth, h = cv.clientHeight, mid = h / 2;
    ctx.clearRect(0, 0, w, h);
    // threshold band (mirror of ±thr around centre)
    ctx.fillStyle = 'rgba(121,215,212,0.06)';
    ctx.fillRect(0, mid - LIVE_THR * mid, w, LIVE_THR * mid * 2);
    ctx.strokeStyle = 'rgba(121,215,212,0.5)';
    ctx.setLineDash([5, 4]); ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(0, mid - LIVE_THR * mid); ctx.lineTo(w, mid - LIVE_THR * mid); ctx.stroke();
    ctx.beginPath(); ctx.moveTo(0, mid + LIVE_THR * mid); ctx.lineTo(w, mid + LIVE_THR * mid); ctx.stroke();
    ctx.setLineDash([]);
    // signal
    ctx.strokeStyle = isTense ? '#FFB4AB' : '#79D7D4';
    ctx.lineWidth = 1.2;
    ctx.beginPath();
    for (var i = 0; i < N; i++) {
      var x = i / (N - 1) * w;
      var y = mid - sig[i] * mid;
      if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    }
    ctx.stroke();
  }

  setMode('relax');

  // ══════════════════════════════════════════════════════════════════════════
  //  HOLTER TIMELINE  (static synthetic session, live threshold)
  // ══════════════════════════════════════════════════════════════════════════
  var H = 600;                        // records
  var hrms = new Float32Array(H);
  (function buildSession() {
    // a believable workday-in-miniature: rest gaps, tense episodes, drift
    var base = 0.16, t = 0;
    for (var i = 0; i < H; i++) {
      t = i / H;
      var slow = 0.05 * Math.sin(t * Math.PI * 5) + 0.04 * Math.sin(t * Math.PI * 13);
      var v = base + slow;
      // a few sustained tense episodes (no-rest periods)
      if ((i > 60 && i < 130) || (i > 250 && i < 300) || (i > 430 && i < 470)) v += 0.18;
      // brief genuine rest gaps
      if ((i > 150 && i < 200) || (i > 330 && i < 380)) v -= 0.06;
      v += (Math.random() - 0.5) * 0.03;
      hrms[i] = Math.max(0.04, Math.min(0.95, v));
    }
  })();

  var hcv = document.getElementById('holter-scope');
  var hctx = fitCanvas(hcv);
  window.addEventListener('resize', function () { hctx = fitCanvas(hcv); drawHolter(); });
  var thrInput = document.getElementById('holter-thr');
  var SESSION_S = 8 * 3600;           // pretend this maps to an 8h workday

  function drawHolter() {
    var thr = parseFloat(thrInput.value);
    document.getElementById('holter-thr-val').textContent = thr.toFixed(3);

    var w = hcv.clientWidth, h = hcv.clientHeight;
    hctx.clearRect(0, 0, w, h);

    // scale
    var lo = 0.04, hi = 0.95;
    function yOf(v) { return h - (v - lo) / (hi - lo) * h; }

    // shaded background per record (tense=red, relax=green)
    var nTense = 0;
    for (var i = 0; i < H; i++) {
      var x = i / H * w, bw = w / H + 1;
      var tense = hrms[i] > thr;
      if (tense) nTense++;
      hctx.fillStyle = tense ? 'rgba(244,67,54,0.22)' : 'rgba(102,187,106,0.18)';
      hctx.fillRect(x, 0, bw, h);
    }
    // threshold line
    hctx.strokeStyle = 'rgba(121,215,212,0.8)';
    hctx.setLineDash([6, 4]); hctx.lineWidth = 1;
    hctx.beginPath(); hctx.moveTo(0, yOf(thr)); hctx.lineTo(w, yOf(thr)); hctx.stroke();
    hctx.setLineDash([]);
    // RMS trace
    hctx.strokeStyle = '#79D7D4'; hctx.lineWidth = 1.3;
    hctx.beginPath();
    for (var j = 0; j < H; j++) {
      var xx = j / (H - 1) * w, yy = yOf(hrms[j]);
      if (j === 0) hctx.moveTo(xx, yy); else hctx.lineTo(xx, yy);
    }
    hctx.stroke();

    // stats
    var pTense = Math.round(nTense / H * 100);
    var pRelax = 100 - pTense;
    document.getElementById('h-tense').textContent = pTense + '%';
    document.getElementById('h-relax').textContent = pRelax + '%';
    document.getElementById('h-thr').textContent = thr.toFixed(3);
    function fmt(sec){var m=Math.round(sec/60);if(m<60)return m+'m';return Math.floor(m/60)+'h '+(m%60)+'m';}
    document.getElementById('h-tense-time').textContent = fmt(SESSION_S * pTense / 100);
    document.getElementById('h-relax-time').textContent = fmt(SESSION_S * pRelax / 100);
  }
  thrInput.addEventListener('input', drawHolter);
  drawHolter();

  // ── single animation loop for the live scope ───────────────────────────────
  var last = performance.now();
  function frame(now) {
    var dt = Math.min(60, now - last); last = now;
    if (document.getElementById('panel-live').classList.contains('active')) drawLive(dt);
    requestAnimationFrame(frame);
  }
  requestAnimationFrame(frame);
})();
