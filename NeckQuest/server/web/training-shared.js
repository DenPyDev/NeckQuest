/* NeckQuest shared training/runtime helpers — used by both Live-Classify and Holter.
 *
 * Exposes window.NQ with three pieces:
 *   NQ.sound        — audio cues for training phases / completion
 *   NQ.LivePreview  — reusable live EMG waveform fed from the /ws stream
 *   NQ.device       — device-reachability polling + offline nav banner + click guards
 *
 * Plain script (no modules). Safe to include on every page.
 */
(function () {
'use strict';

const NQ = (window.NQ = window.NQ || {});

function css(v) {
  return getComputedStyle(document.documentElement).getPropertyValue(v).trim();
}

// ── Audio feedback (shared with Live-Classify) ───────────────────────────────
let _ac = null;
function _getAC() {
  if (!_ac) _ac = new (window.AudioContext || window.webkitAudioContext)();
  if (_ac.state === 'suspended') _ac.resume();
  return _ac;
}
function _beep(ac, freq, t, dur = 0.13, vol = 0.28) {
  const osc = ac.createOscillator();
  const env = ac.createGain();
  osc.connect(env); env.connect(ac.destination);
  osc.type = 'sine';
  osc.frequency.value = freq;
  env.gain.setValueAtTime(0, t);
  env.gain.linearRampToValueAtTime(vol, t + 0.012);
  env.gain.linearRampToValueAtTime(0,   t + dur);
  osc.start(t); osc.stop(t + dur + 0.02);
}
NQ.sound = {
  // Create/resume the AudioContext during a user gesture so later beeps play.
  unlock() { try { _getAC(); } catch (_) {} },
  phase(typeKey) {
    try {
      const ac = _getAC();
      const t  = ac.currentTime + 0.04;
      const g  = 0.50;
      if (typeKey === 'contract') {
        _beep(ac, 330, t,        0.13, g);
        _beep(ac, 440, t + 0.20, 0.13, g);
        _beep(ac, 550, t + 0.40, 0.18, g);
      } else if (typeKey === 'relax') {
        _beep(ac, 550, t,        0.13, g);
        _beep(ac, 440, t + 0.20, 0.13, g);
        _beep(ac, 330, t + 0.40, 0.18, g);
      } else {
        _beep(ac, 390, t, 0.08, 0.24);
      }
    } catch (_) {}
  },
  complete(ok) {
    try {
      const ac = _getAC();
      const t  = ac.currentTime + 0.04;
      if (ok) {
        _beep(ac, 392, t,        0.18, 0.55);  // G4
        _beep(ac, 523, t + 0.22, 0.18, 0.55);  // C5
        _beep(ac, 784, t + 0.44, 0.30, 0.55);  // G5, held
      } else {
        _beep(ac, 440, t,        0.18, 0.45);
        _beep(ac, 220, t + 0.25, 0.25, 0.45);
      }
    } catch (_) {}
  },
};

// ── Live EMG preview (channel 0) — adapted from /live's drawSignal ───────────
// Self-contained: own WS, own ring buffer, own rAF loop. Used by Holter's
// calibration panel so it shows the same incoming-signal view as Live-Classify.
const SAMPLE_RATE = 500;
const DISPLAY_S   = 4;
const N           = SAMPLE_RATE * DISPLAY_S;   // 2000 samples
const TAXIS       = 15;

NQ.LivePreview = function (canvasEl, opts) {
  opts = opts || {};
  const ctx     = canvasEl.getContext('2d');
  const rmsBar  = opts.rmsBarEl || null;   // .style.width set 0–100%
  const stateEl = opts.stateEl  || null;   // optional text label
  const colorVar = opts.color   || '--pri';

  const buf  = new Float32Array(N);
  let head   = 0, filled = 0, lastT = null;
  const queue = [];
  const gapMarkers = [];
  let ws = null, wsReconnect = null, raf = null, active = false;
  let rmsMax = 0.01, lastRms = 0, tint = null;

  function resize() {
    const r = canvasEl.parentElement.getBoundingClientRect();
    canvasEl.width  = Math.max(1, Math.round(r.width));
    canvasEl.height = Math.max(1, Math.round(r.height));
  }
  window.addEventListener('resize', resize);

  function openWs() {
    if (ws) ws.close();
    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    ws = new WebSocket(`${proto}//${location.host}/ws`);
    ws.binaryType = 'arraybuffer';
    ws.onmessage = e => {
      try {
        const text = typeof e.data === 'string' ? e.data : new TextDecoder().decode(e.data);
        const j = JSON.parse(text);
        for (const s of (j.samples || [])) queue.push(s.v && s.v.length ? s.v[0] : 0);
      } catch (_) {}
    };
    ws.onclose = () => { if (active) wsReconnect = setTimeout(openWs, 1200); };
    ws.onerror = () => ws && ws.close();
  }

  function draw() {
    const W = ctx.canvas.width, H = ctx.canvas.height;
    const SH = H - TAXIS;
    ctx.clearRect(0, 0, W, H);

    if (tint === 'relax')    { ctx.fillStyle = 'rgba(76,175,80,.08)'; ctx.fillRect(0, 0, W, SH); }
    if (tint === 'contract') { ctx.fillStyle = 'rgba(244,67,54,.08)'; ctx.fillRect(0, 0, W, SH); }

    // Time grid
    const filledS = filled / SAMPLE_RATE;
    ctx.save();
    ctx.font = `9px 'Roboto Mono', monospace`;
    ctx.textBaseline = 'bottom';
    for (let s = 1; s <= DISPLAY_S; s++) {
      if (s > filledS + 0.05) continue;
      const x = Math.round(W * (1 - s / DISPLAY_S));
      ctx.globalAlpha = 0.28; ctx.strokeStyle = css('--out-v'); ctx.lineWidth = 1;
      ctx.setLineDash([2, 4]);
      ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, SH); ctx.stroke();
      ctx.setLineDash([]);
      ctx.globalAlpha = 0.55; ctx.fillStyle = css('--out'); ctx.textAlign = 'center';
      ctx.fillText(`-${s}s`, x, H);
    }
    ctx.globalAlpha = 0.55; ctx.fillStyle = css('--out'); ctx.textAlign = 'right';
    ctx.fillText('now', W - 2, H);
    ctx.globalAlpha = 1;
    ctx.restore();

    // Center line
    ctx.strokeStyle = css('--out-v'); ctx.lineWidth = 1; ctx.setLineDash([]);
    ctx.beginPath(); ctx.moveTo(0, SH / 2); ctx.lineTo(W, SH / 2); ctx.stroke();

    const n = filled;
    if (n < 2) { if (stateEl) stateEl.textContent = ''; return; }

    ctx.strokeStyle = css(colorVar); ctx.lineWidth = 1.5;
    ctx.beginPath();
    for (let i = 0; i < n; i++) {
      const x = W * (1 - (n - 1 - i) / N);
      const v = Math.max(-1, Math.min(1, buf[(head - n + i + N * 4) % N]));
      const y = SH - ((v + 1) / 2) * SH;
      i === 0 ? ctx.moveTo(x, y) : ctx.lineTo(x, y);
    }
    ctx.stroke();

    // Gap markers (stop→start boundaries)
    for (const gh of gapMarkers) {
      const back = (head - gh + N * 4) % N;
      if (back === 0 || back > n) continue;
      const gx = Math.round(W * (1 - back / N));
      ctx.save();
      ctx.strokeStyle = 'rgba(255,255,255,0.7)'; ctx.lineWidth = 1.5;
      ctx.setLineDash([4, 4]);
      ctx.beginPath(); ctx.moveTo(gx, 0); ctx.lineTo(gx, SH); ctx.stroke();
      ctx.restore();
    }

    // RMS over last 100 samples
    const rn = Math.min(100, n);
    let s2 = 0;
    for (let i = 0; i < rn; i++) s2 += buf[(head - rn + i + N * 4) % N] ** 2;
    lastRms = Math.sqrt(s2 / rn);
    rmsMax = Math.max(rmsMax, lastRms);
    if (rmsBar) rmsBar.style.width = Math.min(100, lastRms / rmsMax * 100) + '%';
  }

  function frame(now) {
    if (!active) return;
    if (lastT === null) lastT = now;
    const dt = Math.min(now - lastT, 80);
    lastT = now;
    const want   = Math.round(SAMPLE_RATE * dt / 1000);
    const actual = Math.min(want, queue.length);
    for (let j = 0; j < actual; j++) {
      buf[head] = queue.shift() || 0;
      head = (head + 1) % N;
      if (filled < N) filled++;
    }
    if (queue.length > 50) queue.splice(0, queue.length - 25);
    draw();
    raf = requestAnimationFrame(frame);
  }

  return {
    start() {
      if (active) return;
      active = true;
      if (filled > 0) { gapMarkers.push(head); if (gapMarkers.length > 30) gapMarkers.shift(); }
      resize();
      openWs();
      lastT = null;
      raf = requestAnimationFrame(frame);
    },
    stop() {
      active = false;
      if (raf) { cancelAnimationFrame(raf); raf = null; }
      clearTimeout(wsReconnect);
      if (ws) { ws.close(); ws = null; }
    },
    setLabelTint(label) { tint = label; },
    rms() { return lastRms; },
  };
};

// ── Device reachability + offline nav banner ─────────────────────────────────
NQ.device = (function () {
  let online = null;            // null = unknown until first poll
  let banner = null;

  function ensureBanner() {
    if (banner) return banner;
    const nav = document.querySelector('.nav');
    banner = document.createElement('div');
    banner.className = 'nq-offline-banner hidden';
    banner.innerHTML =
      '<span class="icon">wifi_off</span>' +
      '<span>Device offline — connect the device to continue. Recording, calibration and ' +
      'live classification are disabled until it reconnects.</span>';
    if (nav && nav.parentNode) nav.parentNode.insertBefore(banner, nav.nextSibling);
    else document.body.insertBefore(banner, document.body.firstChild);
    return banner;
  }

  function render() {
    ensureBanner();
    const off = online === false;
    document.body.classList.toggle('nq-offline', off);
    banner.classList.toggle('hidden', !off);
  }

  async function poll() {
    let connected = false;
    try {
      const r = await fetch('/device/status', { cache: 'no-store' });
      const j = await r.json();
      connected = !!j.connected;
    } catch (_) { connected = false; }
    if (connected !== online) {
      online = connected;
      render();
      window.dispatchEvent(new CustomEvent('nq-device', { detail: { online } }));
    }
  }

  document.addEventListener('DOMContentLoaded', () => { ensureBanner(); render(); });
  poll();
  setInterval(poll, 2500);

  return {
    get online() { return online !== false; },   // treat unknown as online (avoids startup flicker)
    /* Returns true if an action may proceed; otherwise surfaces the offline banner. */
    requireOnline() {
      if (online === false) { ensureBanner(); render(); return false; }
      return true;
    },
  };
})();

})();
