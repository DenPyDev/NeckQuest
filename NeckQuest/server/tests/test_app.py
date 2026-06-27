"""Contract tests for the server-local HTTP API (server/app.py).

Offline, no device, no running server. Drives the aiohttp app in-process with
TestServer/TestClient and asserts the documented wire shapes so a contract change
fails loudly. Routes that proxy to the device are only checked for their
no-device behaviour (503), since there is no hardware in CI.
"""
import asyncio
import pickle
import time

import aiohttp
from aiohttp.test_utils import TestClient, TestServer

import app
import ml


def _run(coro):
    return asyncio.run(coro)


async def _client(with_lifecycle: bool = False) -> tuple:
    """Build a TestClient for the app. If with_lifecycle, wire up the same
    session + background-task startup/cleanup that main() installs."""
    application = app.make_app()
    if with_lifecycle:
        async def startup(_):
            app._http = aiohttp.ClientSession()
            app._spawn(app._classify_poll_loop())

        async def cleanup(_):
            for t in list(app._bg_tasks):
                t.cancel()
            if app._bg_tasks:
                await asyncio.gather(*app._bg_tasks, return_exceptions=True)
            if app._http is not None:
                await app._http.close()
                app._http = None

        application.on_startup.append(startup)
        application.on_cleanup.append(cleanup)
    client = TestClient(TestServer(application))
    await client.start_server()
    return client


def test_version_json_shape():
    async def go():
        client = await _client()
        try:
            r = await client.get('/version.json')
            assert r.status == 200
            d = await r.json()
            assert set(d) >= {'web', 'fw'}
            assert isinstance(d['web'], str) and isinstance(d['fw'], str)
        finally:
            await client.close()
    _run(go())


def test_version_text_shape():
    async def go():
        client = await _client()
        try:
            r = await client.get('/v')
            assert r.status == 200
            assert r.content_type == 'text/plain'
            t = await r.text()
            assert t.startswith('ui ') and ' fw ' in t
        finally:
            await client.close()
    _run(go())


def test_device_status_shape_no_device():
    async def go():
        client = await _client()
        try:
            r = await client.get('/device/status')
            assert r.status == 200
            d = await r.json()
            assert set(d) == {'connected', 'ip'}
            assert d['connected'] is False
            assert d['ip'] is None
        finally:
            await client.close()
    _run(go())


def test_classify_status_shape():
    async def go():
        client = await _client()
        try:
            r = await client.get('/classify/status')
            assert r.status == 200
            d = await r.json()
            # documented classify state keys consumed by classify.html
            assert set(d) >= {
                'label_L', 'has_model', 'gpio_L', 'cal_active',
                'cal_label', 'cal_label_L', 'cal_samples', 'model_info',
            }
            assert isinstance(d['has_model'], bool)
            assert isinstance(d['cal_active'], bool)
        finally:
            await client.close()
    _run(go())


def test_proxy_returns_503_without_device():
    async def go():
        client = await _client()
        try:
            # no device discovered → any proxied path must fail closed, not 500
            r = await client.get('/status')
            assert r.status == 503
        finally:
            await client.close()
    _run(go())


def test_reconnect_without_device_reports_failure():
    async def go():
        client = await _client(with_lifecycle=True)
        try:
            # force the scan to find nothing rather than hitting the real LAN
            async def _none():
                return None
            orig = app.find_device
            app.find_device = _none
            try:
                r = await client.post('/reconnect', json={})
                assert r.status == 503
                d = await r.json()
                assert d['ok'] is False
            finally:
                app.find_device = orig
        finally:
            await client.close()
    _run(go())


def test_dataset_delete_missing_returns_404():
    async def go():
        client = await _client()
        try:
            r = await client.delete('/classify/datasets/does-not-exist-xyz')
            assert r.status == 404
            d = await r.json()
            assert d['ok'] is False
        finally:
            await client.close()
    _run(go())


def test_dataset_delete_removes_file():
    async def go():
        ml.DATASETS_DIR.mkdir(exist_ok=True)
        name = 'test_delete_roundtrip'
        path = ml.DATASETS_DIR / f'{name}.pkl'
        with open(path, 'wb') as f:
            pickle.dump({'X': [], 'y': []}, f)
        assert path.exists()
        client = await _client()
        try:
            r = await client.delete(f'/classify/datasets/{name}')
            assert r.status == 200
            d = await r.json()
            assert d['ok'] is True and d['deleted'] == name
            assert not path.exists()
        finally:
            if path.exists():
                path.unlink()
            await client.close()
    _run(go())


def test_device_status_window_tolerates_recent_exchange():
    """A successful exchange within the 6 s window keeps the device 'connected'
    even when the most recent read was a few seconds ago (single-core delay)."""
    async def go():
        client = await _client()
        orig_ip, orig_ok = app._device_ip, app._live_last_ok
        try:
            app._device_ip = '10.0.0.5'
            app._live_last_ok = time.monotonic() - 3.0  # within 6 s window
            r = await client.get('/device/status')
            d = await r.json()
            assert d['connected'] is True

            app._live_last_ok = time.monotonic() - 30.0  # stale
            r = await client.get('/device/status')
            d = await r.json()
            assert d['connected'] is False
        finally:
            app._device_ip, app._live_last_ok = orig_ip, orig_ok
            await client.close()
    _run(go())


def test_lifecycle_creates_and_tears_down_session_and_tasks():
    async def go():
        assert app._http is None
        client = await _client(with_lifecycle=True)
        assert app._http is not None
        assert len(app._bg_tasks) >= 1   # classify poll loop spawned
        await client.close()             # triggers on_cleanup
        assert app._http is None
        assert len(app._bg_tasks) == 0
    _run(go())
