"""
NeckQuest Python proxy server.

Scans 192.168.1.1-20 for the ESP32 device, then proxies all HTTP
requests from the browser to the device. Serves the same two HTML
pages as the device (welcome.html at /, index.html at /app).

Usage:
  python app.py                  auto-scan and connect
  python app.py --ip 192.168.1.8  skip scan, use this IP
  python app.py --port 8080
"""

import argparse
import asyncio
import json
import time
from pathlib import Path

import aiohttp
from aiohttp import web, WSMsgType

from ml import ClassifyEngine

WIFI_SUBNET     = "192.168.1"
WIFI_SCAN_RANGE = range(1, 21)   # .1 through .20 inclusive
WIFI_TIMEOUT    = 1.5            # per-host timeout; all probed concurrently → full scan ≤ 1.5 s

WEB_DIR      = Path(__file__).parent / "web"
_VERSION_FILE = Path(__file__).parent / "version.json"
_device_ip = None
_classify  = ClassifyEngine()
_live_cache: dict = {}   # last parsed /live JSON, shared between proxy and classify loop
_live_last_ok: float = 0.0  # time.monotonic() of last successful /live read (device reachability)

# One app-lifetime HTTP session reused by every outbound call (proxy, scan, loops)
# instead of a fresh session per request. Created in on_startup, closed in on_cleanup.
_http: aiohttp.ClientSession | None = None
# Background loop tasks, tracked so on_cleanup can cancel them at shutdown.
_bg_tasks: set = set()

# version.json is read once and cached; never changes at runtime.
_version_cache: dict | None = None

# WebSocket broadcast state
_ws_clients: set = set()
_ws_loop_running: bool = False


def _version() -> dict:
    global _version_cache
    if _version_cache is None:
        _version_cache = json.loads(_VERSION_FILE.read_text())
    return _version_cache


def _spawn(coro) -> "asyncio.Task":
    """Start a background task and track it so it can be cancelled on cleanup."""
    t = asyncio.ensure_future(coro)
    _bg_tasks.add(t)
    t.add_done_callback(_bg_tasks.discard)
    return t


# ── Device discovery ──────────────────────────────────────────────────────────

async def find_device() -> str | None:
    """Probe .1-.20 concurrently (~1.5 s max). Prints live progress."""
    candidates = [f"{WIFI_SUBNET}.{i}" for i in WIFI_SCAN_RANGE]
    lo, hi = WIFI_SCAN_RANGE.start, WIFI_SCAN_RANGE.stop - 1
    print(f"[scan] {WIFI_SUBNET}.{lo}–{hi}  ", end="", flush=True)

    found_ip: list = []   # mutable so inner coroutine can write to it

    async def try_ip(session, ip):
        try:
            timeout = aiohttp.ClientTimeout(total=WIFI_TIMEOUT)
            async with session.get(f"http://{ip}/device", timeout=timeout) as r:
                if r.status == 200:
                    d = await r.json(content_type=None)
                    if d.get("device") == "neckquest":
                        found_ip.append(ip)
                        print(f"\r[scan] ✓ {ip} ({d.get('device','?')} v{d.get('version','?')})   ")
                        return ip
        except Exception:
            pass
        print("·", end="", flush=True)
        return None

    if _http is not None:
        results = await asyncio.gather(*[try_ip(_http, ip) for ip in candidates])
    else:
        async with aiohttp.ClientSession() as session:
            results = await asyncio.gather(*[try_ip(session, ip) for ip in candidates])

    found = next((r for r in results if r), None)
    if not found:
        print(f"\r[scan] no NeckQuest device on {WIFI_SUBNET}.{lo}–{hi}   ")
    return found


# ── Raw download (ESP32 sends chunked without final empty chunk) ──────────────

async def _raw_get(ip: str, path: str) -> tuple[int, dict, bytes]:
    """HTTP/1.1 GET via raw asyncio socket; reads until TCP close (ignores chunked framing)."""
    reader, writer = await asyncio.open_connection(ip, 80)
    req = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {ip}\r\n"
        f"Connection: close\r\n"
        f"\r\n"
    )
    writer.write(req.encode())
    await writer.drain()

    raw = await asyncio.wait_for(reader.read(-1), timeout=30)
    writer.close()
    try:
        await writer.wait_closed()
    except Exception:
        pass

    sep = raw.find(b"\r\n\r\n")
    if sep == -1:
        return 502, {}, raw

    head_bytes = raw[:sep]
    body_raw   = raw[sep + 4:]

    lines = head_bytes.split(b"\r\n")
    status_line = lines[0].decode(errors="replace")
    try:
        status = int(status_line.split()[1])
    except (IndexError, ValueError):
        status = 200

    hdrs: dict[str, str] = {}
    for line in lines[1:]:
        if b":" in line:
            k, _, v = line.partition(b":")
            hdrs[k.strip().decode()] = v.strip().decode()

    te = hdrs.get("Transfer-Encoding", "").lower()
    if "chunked" in te:
        body = _decode_chunked(body_raw)
    else:
        body = body_raw

    return status, hdrs, body


def _decode_chunked(data: bytes) -> bytes:
    """Best-effort chunked decoder; stops at EOF even without the final 0-chunk."""
    out = bytearray()
    i = 0
    while i < len(data):
        end = data.find(b"\r\n", i)
        if end == -1:
            break
        try:
            size = int(data[i:end], 16)
        except ValueError:
            break
        if size == 0:
            break
        i = end + 2
        out += data[i:i + size]
        i += size + 2  # skip trailing \r\n
    return bytes(out)


async def download_proxy(request: web.Request) -> web.Response:
    """Special handler for /session/download, works around ESP32 chunked-encoding bug."""
    if not _device_ip:
        return web.Response(status=503, text="Device not found.")
    global _live_last_ok
    try:
        status, hdrs, body = await _raw_get(_device_ip, request.path_qs)
        _live_last_ok = time.monotonic()   # CSV download proves the device is alive
        out_hdrs = {k: v for k, v in hdrs.items()
                    if k.lower() not in {"transfer-encoding", "connection", "content-length"}}
        out_hdrs["Content-Length"] = str(len(body))
        return web.Response(status=status, body=body, headers=out_hdrs)
    except Exception as e:
        return web.Response(status=502, text=str(e))


# ── Proxy ─────────────────────────────────────────────────────────────────────

async def proxy(request: web.Request) -> web.StreamResponse:
    if not _device_ip:
        return web.Response(
            status=503,
            text="Device not found. Specify --ip or check WiFi, then restart.")

    url    = f"http://{_device_ip}{request.path_qs}"
    method = request.method
    body   = await request.read()
    skip   = {"host", "content-length", "transfer-encoding", "connection"}
    hdrs   = {k: v for k, v in request.headers.items() if k.lower() not in skip}

    if _http is None:
        return web.Response(status=503, text="Server starting up.")
    global _live_cache, _live_last_ok
    try:
        timeout = aiohttp.ClientTimeout(total=30)
        async with _http.request(method, url, data=body or None,
                                 headers=hdrs, timeout=timeout) as resp:
            # Any successful exchange with the device proves it is reachable; refresh
            # liveness so heavy endpoints (CSV download, records paging) that briefly
            # starve /live on the device's single HTTP core don't trip a false offline.
            _live_last_ok = time.monotonic()
            # Pass Content-Disposition through for CSV downloads
            out_hdrs = {}
            for k, v in resp.headers.items():
                if k.lower() not in {"transfer-encoding", "connection"}:
                    out_hdrs[k] = v
            content = await resp.read()
            # cache /live responses so classify loop can read without extra HTTP call
            if request.path == '/live' and resp.status == 200:
                try:
                    _live_cache = json.loads(content)
                except Exception:
                    pass
            return web.Response(status=resp.status, body=content, headers=out_hdrs)
    except Exception as e:
        return web.Response(status=502, text=str(e))


# ── WebSocket push loop ───────────────────────────────────────────────────────

async def _ws_push_loop():
    """Poll /live from device at 20 Hz and broadcast to all connected WS clients.

    Keeps running as long as there are WS clients. The classify poll loop reads
    _live_cache independently; it never stops, so samples keep flowing to the
    classifier even if the WS reconnects.
    """
    global _ws_loop_running, _live_cache, _ws_clients, _live_last_ok
    timeout = aiohttp.ClientTimeout(total=1.0)
    try:
        while True:
            if not _ws_clients:
                break
            if _device_ip and _http is not None:
                try:
                    async with _http.get(
                        f'http://{_device_ip}/live', timeout=timeout
                    ) as r:
                        if r.status == 200:
                            body = await r.read()
                            try:
                                _live_cache = json.loads(body)
                                _live_last_ok = time.monotonic()
                            except Exception:
                                pass
                            text = body.decode('utf-8', errors='replace')
                            dead = set()
                            for ws in list(_ws_clients):
                                try:
                                    await ws.send_str(text)
                                except Exception:
                                    dead.add(ws)
                            _ws_clients -= dead
                except Exception:
                    pass
            await asyncio.sleep(0.05)   # 20 Hz
    finally:
        _ws_loop_running = False


async def ws_handler(request: web.Request) -> web.WebSocketResponse:
    """Browser connects here; receives /live JSON frames pushed at 20 Hz."""
    global _ws_loop_running
    ws = web.WebSocketResponse(heartbeat=15)
    await ws.prepare(request)
    _ws_clients.add(ws)
    if not _ws_loop_running:
        _ws_loop_running = True
        _spawn(_ws_push_loop())
    try:
        async for msg in ws:
            if msg.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                break
    except Exception:
        pass
    finally:
        _ws_clients.discard(ws)
    return ws


# ── Classify routes ───────────────────────────────────────────────────────────

async def reconnect(request: web.Request) -> web.Response:
    """POST /reconnect: re-scan for device without restarting the server."""
    global _device_ip
    ip = None
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass
    if body.get('ip'):
        ip = body['ip']
    else:
        ip = await find_device()
    _device_ip = ip
    if ip:
        return web.json_response({'ok': True, 'ip': ip})
    return web.json_response({'ok': False, 'error': 'device not found'}, status=503)


async def version(request: web.Request) -> web.Response:
    return web.json_response(_version())


async def version_text(request: web.Request) -> web.Response:
    d = _version()
    return web.Response(text=f"ui {d['web']}  fw {d['fw']}\n", content_type='text/plain')


async def device_status(request: web.Request) -> web.Response:
    """Lightweight device-reachability probe for the UI nav.

    'connected' reflects whether ANY device exchange succeeded recently: the WS
    push loop, the classify poll loop, and every proxied request refresh
    _live_last_ok, so this adds no extra load on the device. The 6 s window is
    generous on purpose: the device serves HTTP on a single core, so a heavy
    request (CSV download, records paging) can briefly delay the next /live read
    without the device actually being offline.
    """
    connected = _device_ip is not None and (time.monotonic() - _live_last_ok) < 6.0
    return web.json_response({'connected': connected, 'ip': _device_ip})


async def classify_status(request: web.Request) -> web.Response:
    return web.json_response(_classify.state())


async def classify_cal(request: web.Request) -> web.Response:
    body = await request.json()
    action = body.get('action', '')
    if action == 'start':
        _classify.cal_start()
    elif action == 'label':
        label_L = body.get('label_L') or body.get('label', 'relax')
        _classify.cal_label(label_L)
    elif action == 'stop':
        ds_name, ds_count = _classify.cal_stop()
        return web.json_response({'ok': True, 'dataset': ds_name, 'samples': ds_count})
    else:
        return web.json_response({'ok': False, 'error': 'unknown action'}, status=400)
    return web.json_response({'ok': True})


async def classify_train(request: web.Request) -> web.Response:
    save_model = True
    try:
        body = await request.json()
        save_model = bool(body.get('save', True))
    except Exception:
        pass
    loop = asyncio.get_event_loop()
    try:
        result = await loop.run_in_executor(None, _classify.train, save_model)
        return web.json_response({'ok': True, 'result': result})
    except Exception as e:
        return web.json_response({'ok': False, 'error': str(e)}, status=500)


async def classify_reset(request: web.Request) -> web.Response:
    _classify.reset()
    return web.json_response({'ok': True})


async def classify_list_models(request: web.Request) -> web.Response:
    return web.json_response({'models': _classify.list_models()})


async def classify_save_model(request: web.Request) -> web.Response:
    body = await request.json()
    name = body.get('name', '').strip()
    if not name:
        return web.json_response({'ok': False, 'error': 'name required'}, status=400)
    try:
        saved = _classify.save_as(name)
        return web.json_response({'ok': True, 'name': saved})
    except Exception as e:
        return web.json_response({'ok': False, 'error': str(e)}, status=400)


async def classify_load_model(request: web.Request) -> web.Response:
    body = await request.json()
    name = body.get('name', '').strip()
    try:
        _classify.load_named(name)
        return web.json_response({'ok': True, 'state': _classify.state()})
    except FileNotFoundError:
        return web.json_response({'ok': False, 'error': f'model "{name}" not found'}, status=404)
    except Exception as e:
        return web.json_response({'ok': False, 'error': str(e)}, status=500)


async def classify_list_datasets(request: web.Request) -> web.Response:
    return web.json_response({'datasets': _classify.list_datasets()})


async def classify_delete_dataset(request: web.Request) -> web.Response:
    name = request.match_info.get('name', '').strip()
    if not name:
        return web.json_response({'ok': False, 'error': 'name required'}, status=400)
    removed = _classify.delete_dataset(name)
    if not removed:
        return web.json_response({'ok': False, 'error': f'dataset "{name}" not found'}, status=404)
    return web.json_response({'ok': True, 'deleted': name})


async def classify_train_from_dataset(request: web.Request) -> web.Response:
    body = await request.json()
    name = body.get('name', '').strip()
    if not name:
        return web.json_response({'ok': False, 'error': 'name required'}, status=400)
    loop = asyncio.get_event_loop()
    try:
        result = await loop.run_in_executor(None, _classify.train_from_dataset, name)
        return web.json_response({'ok': True, 'result': result})
    except FileNotFoundError:
        return web.json_response({'ok': False, 'error': f'dataset "{name}" not found'}, status=404)
    except Exception as e:
        return web.json_response({'ok': False, 'error': str(e)}, status=500)


async def _classify_poll_loop():
    """Background task: feed ClassifyEngine with live samples.

    Primary source: _live_cache, populated by the WS push loop at 20 Hz.
    Fallback: direct /live poll when no WS clients are connected (e.g. tab closed
    and reopened, or classify screen open without a WS connection).
    """
    global _live_cache, _live_last_ok
    last_seen: dict = {}
    fallback_timeout = aiohttp.ClientTimeout(total=1.0)
    while True:
        await asyncio.sleep(0.08)

        j = _live_cache
        if j is last_seen or not j:
            # Cache is stale, fetch directly if no WS loop is covering us
            if _device_ip and not _ws_clients and _http is not None:
                try:
                    async with _http.get(
                        f'http://{_device_ip}/live', timeout=fallback_timeout
                    ) as r:
                        if r.status == 200:
                            j = await r.json(content_type=None)
                            _live_cache = j
                            _live_last_ok = time.monotonic()
                except Exception:
                    pass
            if not j or j is last_seen:
                continue

        last_seen = j
        try:
            samps = j.get('samples', [])
            n = j.get('channel_count', 0)
            if n < 1 or not samps:
                continue
            ch0 = [x['v'][0] for x in samps if len(x.get('v', [])) > 0]
            gpios = [c.get('gpio', 0) for c in j.get('channels', [])]
            _classify.push(ch0, gpios)
        except Exception:
            pass


# ── Static HTML ───────────────────────────────────────────────────────────────

_CACHE_BUST_SCRIPT = b"""<script>
(function(){if(window.caches)caches.keys().then(function(k){k.forEach(function(n){caches.delete(n)});});})();
</script>
"""

def _file(name):
    path = WEB_DIR / name
    async def h(_):
        if path.suffix == '.html':
            body = path.read_bytes()
            body = body.replace(b'</head>', _CACHE_BUST_SCRIPT + b'</head>', 1)
            return web.Response(body=body, content_type='text/html')
        return web.FileResponse(path)
    return h


_NO_CACHE_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate",
    "Pragma": "no-cache",
    "Expires": "0",
}

@web.middleware
async def no_cache_middleware(request, handler):
    resp = await handler(request)
    resp.headers.update(_NO_CACHE_HEADERS)
    return resp


# ── Startup ───────────────────────────────────────────────────────────────────

def make_app() -> web.Application:
    app = web.Application(middlewares=[no_cache_middleware])
    app.router.add_get("/",        _file("welcome.html"))
    app.router.add_get("/live",    _file("index.html"))
    app.router.add_get("/app",     _file("index.html"))  # legacy redirect
    app.router.add_get("/app.js",  _file("app.js"))
    app.router.add_get("/training-shared.js", _file("training-shared.js"))
    app.router.add_get("/theme.css", _file("theme.css"))
    app.router.add_get("/holter",           _file("holter.html"))
    app.router.add_get("/live-classify",    _file("classify.html"))
    app.router.add_get("/classify",         _file("classify.html"))  # legacy alias
    app.router.add_get("/electrode-placement.png", _file("electrode-placement.png"))
    app.router.add_get("/version.json", version)
    app.router.add_get("/cln",  _file("cln.html"))
    app.router.add_get("/help", _file("help.html"))
    app.router.add_get("/v", version_text)
    # Device reachability status (for nav offline indicator)
    app.router.add_get("/device/status", device_status)
    # Classify API
    app.router.add_get("/classify/status",       classify_status)
    app.router.add_post("/classify/cal",         classify_cal)
    app.router.add_post("/classify/train",       classify_train)
    app.router.add_delete("/classify/model",     classify_reset)
    app.router.add_get("/classify/models",       classify_list_models)
    app.router.add_post("/classify/model/save",  classify_save_model)
    app.router.add_post("/classify/model/load",  classify_load_model)
    app.router.add_get("/classify/datasets",         classify_list_datasets)
    app.router.add_post("/classify/datasets/train",  classify_train_from_dataset)
    app.router.add_delete("/classify/datasets/{name}", classify_delete_dataset)
    # Device reconnect (re-scan without restart)
    app.router.add_post("/reconnect", reconnect)
    # WebSocket live stream
    app.router.add_get("/ws", ws_handler)
    # Special handler for broken chunked encoding on /session/download
    app.router.add_get("/session/download", download_proxy)
    app.router.add_route("*", "/{path_info:.*}", proxy)
    return app


def main():
    parser = argparse.ArgumentParser(description="NeckQuest proxy server")
    parser.add_argument("--ip",   metavar="IP",  help="Device IP (skip scan)")
    parser.add_argument("--port", metavar="PORT", type=int, default=8080)
    args = parser.parse_args()

    app = make_app()

    async def on_startup(_):
        global _device_ip, _http
        _http = aiohttp.ClientSession()
        if args.ip:
            _device_ip = args.ip
            print(f"[app] device: {_device_ip}")
        else:
            for attempt in range(3):
                if attempt:
                    print(f"[scan] retry {attempt + 1}/3 in 2 s…")
                    await asyncio.sleep(2)
                _device_ip = await find_device()
                if _device_ip:
                    break
            if not _device_ip:
                print("[app] device not found; UI still opens. POST /reconnect or restart with --ip")
        print(f"[NeckQuest] http://127.0.0.1:{args.port}")
        _spawn(_classify_poll_loop())

    async def on_cleanup(_):
        global _http
        for t in list(_bg_tasks):
            t.cancel()
        if _bg_tasks:
            await asyncio.gather(*_bg_tasks, return_exceptions=True)
        if _http is not None:
            await _http.close()
            _http = None

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    web.run_app(app, host="127.0.0.1", port=args.port, print=None)


if __name__ == "__main__":
    main()
