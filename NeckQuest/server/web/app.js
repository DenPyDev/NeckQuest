(() => {
  const MAX         = 1;
  const SAMPLE_RATE = 500;   // Hz — matches firmware SAMPLE_RATE_HZ
  const DISPLAY_S   = 4;     // seconds of history shown
  const N           = SAMPLE_RATE * DISPLAY_S;   // 2000 slots
  const COLORS      = ['--pri'];
  const CH_LABELS   = ['LEFT TRAP · GPIO10'];

  function css(v) { return getComputedStyle(document.documentElement).getPropertyValue(v).trim(); }

  // ── Sample buffers ────────────────────────────────────────────────────────
  const bufs       = Array.from({ length: MAX }, () => new Float32Array(N));
  let   head       = 0;    // next write position
  let   filled     = 0;    // how many slots actually contain data (0…N)
  const queue      = [];   // incoming samples waiting to be drained into bufs
  let   lastT      = null; // last requestAnimationFrame timestamp
  const gapMarkers = [];   // head values recorded at each stream stop→start boundary

  // ── DOM refs ──────────────────────────────────────────────────────────────
  const charts     = document.getElementById('charts');
  const recDot     = document.getElementById('rec-dot');
  const recLbl     = document.getElementById('rec-lbl');
  const btnLive    = document.getElementById('btn-live');
  const btnLiveLbl = document.getElementById('btn-live-lbl');
  const btnStopRec = document.getElementById('btn-stop-rec');
  const recBanner  = document.getElementById('rec-banner');
  const storageInfo = document.getElementById('storage-info');
  const btnDl    = document.getElementById('btn-dl');
  const btnClear = document.getElementById('btn-clear');
  const btnScan  = document.getElementById('btn-scan');

  // ── Chart cards (identical to classify) ──────────────────────────────────
  charts.style.gridTemplateRows = `repeat(${MAX}, 1fr)`;
  const chartUi = [];
  for (let i = 0; i < MAX; i++) {
    const col  = `var(${COLORS[i]})`;
    const card = document.createElement('div');
    card.className = 'chart-card';
    card.innerHTML =
      `<canvas></canvas>` +
      `<span class="ch-lbl" style="color:${col}">${CH_LABELS[i]}</span>` +
      `<span class="ch-rms">—</span>`;
    charts.appendChild(card);
    chartUi.push({
      canvas: card.querySelector('canvas'),
      ctx:    card.querySelector('canvas').getContext('2d'),
      rms:    card.querySelector('.ch-rms'),
      color:  css(COLORS[i]),
    });
  }

  function resize() {
    chartUi.forEach(ch => {
      const r = ch.canvas.parentElement.getBoundingClientRect();
      ch.canvas.width  = Math.max(1, Math.round(r.width));
      ch.canvas.height = Math.max(1, Math.round(r.height));
    });
  }
  window.addEventListener('resize', resize);
  resize();

  // ── Draw one channel ──────────────────────────────────────────────────────
  const TAXIS = 15;  // px reserved at bottom for time labels

  function drawSignal(ch, buf) {
    const { ctx } = ch;
    const W = ctx.canvas.width, H = ctx.canvas.height;
    const SH = H - TAXIS;  // signal area height

    ctx.clearRect(0, 0, W, H);
    ctx.save();

    // ── Time grid + labels ──────────────────────────────────────────────────
    const filledS = filled / SAMPLE_RATE;
    ctx.font = `9px 'Roboto Mono', monospace`;
    ctx.textBaseline = 'bottom';

    for (let s = 1; s <= DISPLAY_S; s++) {
      if (s > filledS + 0.05) continue;   // not yet filled this far back
      const x = Math.round(W * (1 - s / DISPLAY_S));

      ctx.globalAlpha = 0.28;
      ctx.strokeStyle = css('--out-v');
      ctx.lineWidth = 1;
      ctx.setLineDash([2, 4]);
      ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, SH); ctx.stroke();
      ctx.setLineDash([]);

      ctx.globalAlpha = 0.55;
      ctx.fillStyle = css('--out');
      ctx.textAlign = 'center';
      ctx.fillText(`-${s}s`, x, H);
    }
    // "now" at right edge
    ctx.globalAlpha = 0.55;
    ctx.fillStyle = css('--out');
    ctx.textAlign = 'right';
    ctx.fillText('now', W - 2, H);

    ctx.globalAlpha = 1;
    ctx.restore();

    // ── Center line ─────────────────────────────────────────────────────────
    ctx.strokeStyle = css('--out-v');
    ctx.lineWidth = 1;
    ctx.setLineDash([]);
    ctx.beginPath(); ctx.moveTo(0, SH / 2); ctx.lineTo(W, SH / 2); ctx.stroke();

    // ── Signal — right-aligned so newest is always at x=W ──────────────────
    const n = filled;
    if (n < 2) return;

    ctx.strokeStyle = ch.color;
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    for (let i = 0; i < n; i++) {
      const x = W * (1 - (n - 1 - i) / N);
      const v = Math.max(-1, Math.min(1, buf[(head - n + i + N * 4) % N]));
      const y = SH - ((v + 1) / 2) * SH;
      i === 0 ? ctx.moveTo(x, y) : ctx.lineTo(x, y);
    }
    ctx.stroke();

    // ── Gap markers — visible stripe at each stop→start boundary ─────────────
    for (const gh of gapMarkers) {
      const back = (head - gh + N * 4) % N;
      if (back === 0 || back > n) continue;
      const gx = Math.round(W * (1 - back / N));
      ctx.save();
      // coloured stripe
      ctx.fillStyle = 'rgba(255,255,255,0.10)';
      ctx.fillRect(gx - 1, 0, 3, SH);
      // bright dashed line
      ctx.globalAlpha = 0.9;
      ctx.strokeStyle = 'rgba(255,255,255,0.85)';
      ctx.lineWidth = 1.5;
      ctx.setLineDash([4, 4]);
      ctx.beginPath(); ctx.moveTo(gx, 0); ctx.lineTo(gx, SH); ctx.stroke();
      ctx.setLineDash([]);
      // label with dark pill background
      ctx.globalAlpha = 1;
      const LW = 26, LH = 13;
      ctx.fillStyle = 'rgba(0,0,0,0.60)';
      ctx.fillRect(gx - LW / 2, 4, LW, LH);
      ctx.fillStyle = 'rgba(255,255,255,0.95)';
      ctx.font = `bold 8px 'Roboto Mono', monospace`;
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText('GAP', gx, 4 + LH / 2);
      ctx.restore();
    }

    // ── RMS label ───────────────────────────────────────────────────────────
    const rn = Math.min(100, n);
    let s2 = 0;
    for (let i = 0; i < rn; i++) s2 += buf[(head - rn + i + N * 4) % N] ** 2;
    ch.rms.textContent = Math.sqrt(s2 / rn).toFixed(4);
  }

  // ── Animation loop — drains queue at real sample rate ─────────────────────
  function frame(now) {
    if (lastT === null) lastT = now;
    const dt = Math.min(now - lastT, 80);   // cap at 80 ms to survive tab-hide
    lastT = now;

    // Drain exactly as many samples as real time demands
    const want   = Math.round(SAMPLE_RATE * dt / 1000);
    const actual = Math.min(want, queue.length);
    for (let j = 0; j < actual; j++) {
      const v = queue.shift();
      for (let i = 0; i < MAX; i++) bufs[i][head] = v[i] || 0;
      head = (head + 1) % N;
      if (filled < N) filled++;
    }
    // Device sends full ring buffer on every poll — drop excess to stay real-time
    if (queue.length > 50) queue.splice(0, queue.length - 25);

    chartUi.forEach((ch, i) => drawSignal(ch, bufs[i]));
    requestAnimationFrame(frame);
  }
  requestAnimationFrame(frame);

  // ── WebSocket ─────────────────────────────────────────────────────────────
  let ws = null;
  let liveActive = false;
  let reconnTimer = null;

  function wsUrl() {
    const p = location.protocol === 'https:' ? 'wss:' : 'ws:';
    return `${p}//${location.host}/ws`;
  }

  function startLive() {
    if (window.NQ && NQ.device && !NQ.device.requireOnline()) return;
    liveActive = true;
    // Mark gap boundary if we already have buffered data from a previous session
    if (filled > 0) {
      gapMarkers.push(head);
      if (gapMarkers.length > 30) gapMarkers.shift();
    }
    updateLiveBtn(true);
    recDot.className = 'rec-dot off';
    recLbl.textContent = 'connecting…';
    openWs();
  }

  function stopLive() {
    liveActive = false;
    updateLiveBtn(false);
    clearTimeout(reconnTimer);
    if (ws) { ws.close(); ws = null; }
    recDot.className = 'rec-dot off';
    recLbl.textContent = 'stopped';
    recBanner.classList.add('hidden');
  }

  function openWs() {
    if (ws) ws.close();
    ws = new WebSocket(wsUrl());
    ws.binaryType = 'arraybuffer';

    ws.onopen = () => {
      recDot.className = 'rec-dot on';
      recLbl.textContent = 'live';
    };

    ws.onmessage = e => {
      const text = typeof e.data === 'string' ? e.data : new TextDecoder().decode(e.data);
      const d = JSON.parse(text);

      // Enqueue samples — drained smoothly in frame()
      for (const s of (d.samples || [])) queue.push(s.v || []);

      // Recording status
      recBanner.classList.toggle('hidden', !d.recording);
    };

    ws.onclose = () => {
      recDot.className = 'rec-dot off';
      if (liveActive) {
        recLbl.textContent = 'reconnecting…';
        reconnTimer = setTimeout(openWs, 1200);
      }
    };

    ws.onerror = () => ws.close();
  }

  function updateLiveBtn(active) {
    btnLive.className = 'btn-fill' + (active ? ' stop' : '');
    btnLive.querySelector('.icon').textContent = active ? 'stop' : 'play_arrow';
    btnLiveLbl.textContent = active ? 'Stop Live' : 'Start Live';
  }

  btnLive.addEventListener('click', () => {
    if (liveActive) stopLive(); else startLive();
  });

  // ── Recording banner ──────────────────────────────────────────────────────
  async function sendCmd(payload) {
    try {
      await fetch('/cmd', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
    } catch (_) {}
  }

  btnStopRec.addEventListener('click', async () => {
    await sendCmd({ cmd: 'stop' });
    recBanner.classList.add('hidden');
  });

  // ── Storage / buttons ─────────────────────────────────────────────────────
  async function updateStorage() {
    try {
      const d = await fetch('/status').then(r => r.json());
      storageInfo.textContent =
        `${(d.record_count || 0).toLocaleString()} records · ${(d.free_bytes / 1048576).toFixed(1)} MB free`;
    } catch (_) {}
  }
  updateStorage();
  setInterval(updateStorage, 5000);

  btnDl.addEventListener('click', () => {
    const a = document.createElement('a');
    a.href = '/session/download'; a.download = 'neckquest_adc.csv'; a.click();
  });
  btnScan.addEventListener('click',  () => window.open('/adc_scan', '_blank'));
  btnClear.addEventListener('click', async () => {
    if (!confirm('Delete all stored ADC data?')) return;
    await fetch('/session', { method: 'DELETE' }).catch(() => {});
    const ico = btnClear.querySelector('.icon');
    ico.textContent = 'check';
    setTimeout(() => { ico.textContent = 'delete_sweep'; }, 1500);
    updateStorage();
  });
})();
