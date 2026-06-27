#pragma once
// Device status page: the ONLY page the firmware serves.
// Rich UIs (live scope, holter, classify) live on the server, not here.
// This page makes the device's current state obvious and lists its HTTP API.

static const char WEB_WELCOME[] = R"WELCOMEEOF(
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>NeckQuest Device</title>
<style>
:root{
  --bg:#141218; --card:#211F26; --card2:#2B2930;
  --on:#E6E1E5; --on-var:#CAC4D0; --outline:#49454F;
  --pri:#79D7D4; --warn:#EFC070; --rec:#FFB4AB;
}
*,*::before,*::after{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--on);font-family:system-ui,sans-serif;
  min-height:100dvh;display:flex;flex-direction:column;align-items:center;padding:28px 18px 40px}
h1{font-size:1.5rem;font-weight:700;letter-spacing:.14em;color:var(--pri);margin-bottom:4px}
.sub{font-size:.78rem;color:var(--on-var);margin-bottom:26px;text-align:center}
.card{width:100%;max-width:440px;background:var(--card);border:1px solid var(--outline);
  border-radius:14px;padding:18px 20px;margin-bottom:14px}
.card-title{font-size:.6rem;text-transform:uppercase;letter-spacing:.14em;color:var(--pri);
  font-weight:600;margin-bottom:12px}

/* Big state banner */
.state{display:flex;align-items:center;gap:14px;width:100%;max-width:440px;
  border-radius:14px;padding:20px 22px;margin-bottom:14px;border:1px solid var(--outline)}
.state-dot{width:16px;height:16px;border-radius:50%;flex-shrink:0;background:var(--on-var)}
.state-text{display:flex;flex-direction:column;gap:2px}
.state-main{font-size:1.15rem;font-weight:700;letter-spacing:.04em}
.state-sub{font-size:.74rem;color:var(--on-var);font-family:ui-monospace,monospace}
.state.rec{background:#3a1c1a;border-color:var(--rec)} .state.rec .state-dot{background:var(--rec)} .state.rec .state-main{color:var(--rec)}
.state.idle{background:#1f2e1d;border-color:var(--pri)} .state.idle .state-dot{background:var(--pri)} .state.idle .state-main{color:var(--pri)}
.state.off{background:var(--card)} .state.off .state-main{color:var(--on-var)}

.grid{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.item{display:flex;flex-direction:column;gap:2px}
.lbl{font-size:.55rem;text-transform:uppercase;letter-spacing:.08em;color:var(--on-var)}
.val{font-size:.86rem;font-weight:500;font-family:ui-monospace,monospace}
.val.ok{color:var(--pri)} .val.warn{color:var(--warn)}

.api{display:flex;flex-direction:column;gap:6px}
.api a{display:flex;justify-content:space-between;align-items:baseline;gap:10px;
  padding:9px 12px;border-radius:9px;background:var(--card2);border:1px solid var(--outline);
  text-decoration:none;color:var(--on)}
.api a:hover{border-color:var(--pri)}
.api .m{font-family:ui-monospace,monospace;font-size:.8rem;color:var(--pri)}
.api .d{font-size:.66rem;color:var(--on-var);text-align:right}

.actions{display:flex;gap:8px;flex-wrap:wrap;margin-top:6px}
.btn{display:inline-flex;align-items:center;padding:8px 16px;border-radius:18px;border:none;
  font:.8rem/1 system-ui;font-weight:500;cursor:pointer;text-decoration:none}
.btn-pri{background:var(--pri);color:#003736} .btn-del{background:#93000A;color:#FFDAD6}
.footer{margin-top:24px;font-size:.62rem;color:var(--outline);text-align:center;line-height:1.6}
</style>
</head>
<body>

<h1>NECKQUEST</h1>
<div class="sub">ESP32-S3 EMG streamer &amp; Holter recorder | device API host</div>

<!-- Live state banner -->
<div class="state off" id="state">
  <span class="state-dot"></span>
  <div class="state-text">
    <span class="state-main" id="state-main">CONNECTING…</span>
    <span class="state-sub" id="state-sub">contacting device</span>
  </div>
  <!-- Always-available emergency stop, shown only while recording. -->
  <button id="m-stop" class="btn btn-del" style="display:none;margin-left:auto">Stop Recording</button>
</div>

<!-- Device info -->
<div class="card">
  <div class="card-title">Device</div>
  <div class="grid">
    <div class="item"><span class="lbl">IP address</span><span class="val" id="s-ip">…</span></div>
    <div class="item"><span class="lbl">Uptime</span><span class="val" id="s-uptime">…</span></div>
    <div class="item"><span class="lbl">NTP time</span><span class="val" id="s-ntp">…</span></div>
    <div class="item"><span class="lbl">Channels</span><span class="val" id="s-ch">…</span></div>
    <div class="item"><span class="lbl">Holter records</span><span class="val" id="s-recs">…</span></div>
    <div class="item"><span class="lbl">Flash free</span><span class="val" id="s-free">…</span></div>
  </div>
  <div class="actions">
    <a href="/session/download" download="neckquest.csv" class="btn btn-pri">Download CSV</a>
    <button id="m-clear" class="btn btn-del">Clear data</button>
  </div>
</div>

<!-- HTTP API -->
<div class="card">
  <div class="card-title">HTTP API</div>
  <div class="api">
    <a href="/status"><span class="m">GET /status</span><span class="d">uptime, NTP, flash, recording, config</span></a>
    <a href="/live"><span class="m">GET /live</span><span class="d">current samples + per-channel RMS</span></a>
    <a href="/adc_pins"><span class="m">GET /adc_pins</span><span class="d">ADC1 pin quality info · fixed channel: GPIO10 (left trapezius)</span></a>
    <a href="/session/records"><span class="m">GET /session/records</span><span class="d">Holter record metadata</span></a>
    <a href="/session/report"><span class="m">GET /session/report</span><span class="d">session analysis (JSON)</span></a>
    <a href="/session/download"><span class="m">GET /session/download</span><span class="d">full Holter log as CSV</span></a>
    <a href="/files"><span class="m">GET /files</span><span class="d">LittleFS file list + usage</span></a>
  </div>
</div>

<div class="footer">
  NeckQuest · ESP32-S3-N16R8 · http://neckquest.local<br>
  POST /cmd {"cmd":"start"|"stop"} · channel fixed: GPIO10 (left upper trapezius)
</div>

<script>
(function(){
  function fmtUptime(ms){const s=Math.floor(ms/1000);if(s<60)return s+'s';
    const m=Math.floor(s/60),sec=s%60;if(m<60)return m+'m '+String(sec).padStart(2,'0')+'s';
    const h=Math.floor(m/60),min=m%60;return h+'h '+String(min).padStart(2,'0')+'m';}
  function fmtBytes(b){if(b>1048576)return(b/1048576).toFixed(1)+' MB';
    if(b>1024)return(b/1024).toFixed(0)+' KB';return b+' B';}
  function fmtUnix(u){return u?new Date(u*1000).toISOString().replace('T',' ').slice(0,19)+' UTC':'not synced';}

  async function refresh(){
    try{
      const d=await fetch('/status').then(r=>{if(!r.ok)throw 0;return r.json();});
      const cfg=d.config||{};
      const rec=!!d.recording;
      const banner=document.getElementById('state');
      banner.className='state '+(rec?'rec':'idle');
      document.getElementById('m-stop').style.display=rec?'inline-flex':'none';
      document.getElementById('state-main').textContent=rec?'RECORDING':'IDLE';
      document.getElementById('state-sub').textContent=
        (rec?'logging to flash @10 Hz · ':'not logging · ')+'GPIO10 · LEFT TRAP';
      document.getElementById('s-ip').textContent=d.wifi_ip||location.hostname;
      document.getElementById('s-uptime').textContent=fmtUptime(d.uptime_ms||0);
      const ntp=document.getElementById('s-ntp');
      ntp.textContent=fmtUnix(d.unix_sec);ntp.className='val '+(d.ntp_synced?'ok':'warn');
      document.getElementById('s-ch').textContent='GPIO10 · LEFT TRAP';
      document.getElementById('s-recs').textContent=(d.record_count||0).toLocaleString();
      document.getElementById('s-free').textContent=fmtBytes(d.free_bytes||0);
    }catch(_){
      const banner=document.getElementById('state');banner.className='state off';
      document.getElementById('m-stop').style.display='none';
      document.getElementById('state-main').textContent='OFFLINE';
      document.getElementById('state-sub').textContent='device not reachable';
      document.getElementById('s-ip').textContent='offline';
    }
  }
  document.getElementById('m-stop').addEventListener('click',async()=>{
    try{await fetch('/cmd',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({cmd:'stop'})});refresh();}
    catch(_){alert('Stop failed: device offline?');}
  });
  document.getElementById('m-clear').addEventListener('click',async()=>{
    if(!confirm('Delete ALL recorded data in LittleFS? This cannot be undone.'))return;
    try{const d=await fetch('/session',{method:'DELETE'}).then(r=>r.json());
      alert('Cleared.');refresh();}catch(_){alert('Clear failed: device offline?');}
  });
  refresh();
  setInterval(refresh,3000);
})();
</script>
</body>
</html>

)WELCOMEEOF";
