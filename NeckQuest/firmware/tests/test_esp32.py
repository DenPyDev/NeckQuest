"""
NeckQuest ESP32-S3 Integration Tests
=====================================
Run against a live device already connected to WiFi.

Usage:
    ./run.sh                          # device at default IP
    NECKQUEST_IP=192.168.1.5 ./run.sh # custom IP

Contract under test: the ADC channel is FIXED to GPIO10 (left upper trapezius).
Live view, recording, and CSV export all read the same single `channels` list;
the device is the single source of truth and runtime channel selection is
disabled (`set_channels` is always rejected).
"""
import io
import csv
import os
import time

import pytest
import requests


ESP32_IP     = os.getenv("NECKQUEST_IP", "192.168.1.8")
BASE_URL     = f"http://{ESP32_IP}"
HTTP_TIMEOUT = 10

SAFE_PINS    = {1, 2, 4, 5, 6, 7, 8, 9, 10}
MAX_CHANNELS = 4
SAMPLE_RATE  = 500
LOG_RATE     = 10
FIXED_CHANNEL    = 10        # config.h ADC_CHANNEL_DEFAULT_0, COUNT=1 (fixed)
DEFAULT_CHANNELS = [FIXED_CHANNEL]


def get(path, **kw):
    kw.setdefault("timeout", HTTP_TIMEOUT)
    return requests.get(f"{BASE_URL}{path}", **kw)

def post(path, **kw):
    kw.setdefault("timeout", HTTP_TIMEOUT)
    return requests.post(f"{BASE_URL}{path}", **kw)

def delete(path, **kw):
    kw.setdefault("timeout", HTTP_TIMEOUT)
    return requests.delete(f"{BASE_URL}{path}", **kw)

def set_channels(channels, record_on_boot=True):
    """Helper: attempt to set the channel list. The channel is FIXED to GPIO10,
    so the device always rejects this with ok:false. Returns the response."""
    r = post("/cmd", json={
        "cmd": "set_channels",
        "channels": channels,
        "record_on_boot": record_on_boot,
    })
    assert r.json().get("ok") is False, \
        f"set_channels should be rejected (channel is fixed): {r.json()}"
    time.sleep(0.3)
    return r


# ── 1. Connectivity ───────────────────────────────────────────────────────────

def test_device_reachable():
    """GET /status returns 200 with all required fields (retries 30 s for post-flash boot)."""
    for _ in range(15):
        try:
            r = requests.get(f"{BASE_URL}/status", timeout=2)
            if r.status_code == 200:
                break
        except Exception:
            time.sleep(2)
    r = get("/status")
    assert r.status_code == 200
    d = r.json()
    for field in ("uptime_ms", "unix_sec", "ntp_synced", "wifi_ip",
                  "recording", "record_count", "free_bytes", "total_bytes"):
        assert field in d, f"Missing field in /status: {field}"
    assert d["uptime_ms"] > 0

def test_root_serves_status_page():
    """GET / returns the embedded device status page (text/html mentioning NeckQuest)."""
    r = get("/")
    assert r.status_code == 200
    assert "text/html" in r.headers.get("Content-Type", "")
    assert b"NeckQuest" in r.content or b"neckquest" in r.content.lower()

def test_404_unknown_path():
    """GET on an unknown path returns HTTP 404."""
    r = get("/this_endpoint_does_not_exist_xyz")
    assert r.status_code == 404


# ── 2. Timestamps / NTP ───────────────────────────────────────────────────────

def test_uptime_increases():
    """uptime_ms grows between two /status calls."""
    t1 = get("/status").json()["uptime_ms"]
    time.sleep(1)
    t2 = get("/status").json()["uptime_ms"]
    assert t2 > t1

def test_unix_sec_field():
    """unix_sec is 0 before NTP or a valid timestamp after sync."""
    d = get("/status").json()
    assert "unix_sec" in d
    if d.get("ntp_synced"):
        assert d["unix_sec"] > 1_577_836_800, f"unix_sec looks wrong: {d['unix_sec']}"

def test_ntp_time_in_year_2026():
    """NTP-synced unix_sec is within a sane recent range (guards a wrong clock)."""
    d = get("/status").json()
    if not d.get("ntp_synced"):
        pytest.skip("NTP not yet synced")
    ts = d["unix_sec"]
    JAN_2026 = 1_735_689_600
    JAN_2028 = 1_861_920_000
    assert JAN_2026 <= ts <= JAN_2028, \
        f"unix_sec={ts} is outside 2026-2028 range: wrong clock?"

def test_session_elapsed_cannot_exceed_uptime():
    """session_s (record_count/10) must be ≤ device uptime_s + small margin."""
    d = get("/status").json()
    session_s = get("/session/report").json().get("session_s", 0)
    uptime_s  = d["uptime_ms"] / 1000.0
    assert session_s <= uptime_s + 10, \
        f"session_s={session_s} > uptime={uptime_s:.1f}s; clock or record-count bug"

def test_csv_unix_sec_values_plausible():
    """unix_sec column in CSV rows is either 0 (no NTP) or a plausible 2026 timestamp."""
    rows = list(csv.DictReader(io.StringIO(get("/session/download").text)))
    if not rows:
        pytest.skip("No rows")
    for row in rows[:10]:
        ts = int(row["unix_sec"])
        assert ts == 0 or ts > 1_735_689_600, \
            f"unix_sec={ts} is neither 0 nor a valid 2026+ timestamp"


# ── 3. Recording accumulation ─────────────────────────────────────────────────

def test_recording_on_by_default():
    """Device starts recording; /status reports recording=true."""
    post("/cmd", json={"cmd": "start"})
    d = get("/status").json()
    assert d.get("recording") is True

def test_records_accumulate():
    """After clearing, records appear within 2 s at 10 Hz log rate."""
    post("/cmd", json={"cmd": "start"})
    delete("/session")
    time.sleep(2)
    d = get("/session/report").json()
    assert d.get("record_count", 0) > 0, "No records after 2s: check ADC task"

def test_session_report_fields():
    """GET /session/report has all required fields incl. the shared config."""
    d = get("/session/report").json()
    for field in ("record_count", "session_s", "free_bytes", "total_bytes", "config"):
        assert field in d, f"Missing field: {field}"

def test_total_bytes_large():
    """LittleFS partition must be > 5 MB (requires custom partitions.csv)."""
    d = get("/status").json()
    total = d.get("total_bytes", 0)
    assert total > 5_000_000, (
        f"total_bytes={total}: flash with flash.sh (uses custom partitions.csv "
        f"with spiffs subtype). The Arduino IDE '16M' menu option uses FAT and "
        f"is incompatible with LittleFS."
    )


# ── 4. Shared channel config object ───────────────────────────────────────────

def test_status_config_object():
    """/status embeds the single shared channel config with valid values."""
    d = get("/status").json()
    cfg = d.get("config", {})
    for field in ("channel_count", "channels", "record_on_boot", "recording"):
        assert field in cfg, f"Missing field in /status.config: {field}"
    assert 1 <= cfg["channel_count"] <= MAX_CHANNELS
    assert len(cfg["channels"]) == cfg["channel_count"], \
        "channels length != channel_count"
    for g in cfg["channels"]:
        assert g in SAFE_PINS, f"channel GPIO{g} not in safe ADC1 set {sorted(SAFE_PINS)}"
    assert isinstance(cfg["record_on_boot"], bool)
    assert isinstance(cfg["recording"], bool)

def test_channel_is_fixed_gpio10():
    """The single channel is fixed to GPIO10 in /status.config and /live."""
    cfg = get("/status").json()["config"]
    assert cfg["channels"] == [FIXED_CHANNEL], f"channels not fixed: {cfg['channels']}"
    assert cfg["channel_count"] == 1

    live = get("/live").json()
    assert [ch["gpio"] for ch in live["channels"]] == [FIXED_CHANNEL]

def test_set_channels_is_rejected():
    """set_channels is disabled (channel is fixed); it returns ok:false and the
    active channel stays GPIO10."""
    r = post("/cmd", json={"cmd": "set_channels", "channels": [9, 10]})
    body = r.json()
    assert body.get("ok") is False, "set_channels must be rejected (fixed channel)"
    assert "error" in body, "rejected set_channels should explain why"
    assert get("/status").json()["config"]["channels"] == [FIXED_CHANNEL], \
        "channel must remain GPIO10 after a rejected set_channels"

def test_adc_pins_reports_fixed_channel():
    """/adc_pins advertises the fixed-channel contract."""
    d = get("/adc_pins").json()
    assert d.get("fixed_channels") is True, "/adc_pins should report fixed_channels"
    assert d["config"]["channels"] == [FIXED_CHANNEL]


# ── 5. Start / Stop ───────────────────────────────────────────────────────────

def test_stop_recording():
    """POST /cmd stop halts accumulation."""
    post("/cmd", json={"cmd": "stop"})
    time.sleep(0.3)
    n1 = get("/session/report").json().get("record_count", 0)
    time.sleep(1.5)
    n2 = get("/session/report").json().get("record_count", 0)
    assert n2 == n1, f"Records grew while stopped: {n1} → {n2}"

def test_start_recording():
    """POST /cmd start resumes accumulation."""
    post("/cmd", json={"cmd": "start"})
    time.sleep(0.3)
    n1 = get("/session/report").json().get("record_count", 0)
    time.sleep(1.5)
    n2 = get("/session/report").json().get("record_count", 0)
    assert n2 > n1, f"Records did not grow after start: {n1} → {n2}"


# ── 6. /session/report detailed ───────────────────────────────────────────────

def test_session_report_session_s_formula():
    """session_s == record_count // 10 (LOG_RATE_HZ = 10 Hz)."""
    d = get("/session/report").json()
    rc = d["record_count"]
    ss = d["session_s"]
    assert ss == rc // LOG_RATE, f"session_s={ss} != record_count//10={rc // LOG_RATE}"

def test_session_delete_returns_deleted_count():
    """DELETE /session returns deleted_records matching count before deletion."""
    post("/cmd", json={"cmd": "start"})
    time.sleep(1.5)
    n_before = get("/session/report").json()["record_count"]
    r = delete("/session")
    d = r.json()
    assert d.get("ok") is True
    assert "deleted_records" in d, "Missing deleted_records in DELETE /session response"
    assert abs(d["deleted_records"] - n_before) <= 2, \
        f"deleted_records={d['deleted_records']} diverges from n_before={n_before} by >2"


# ── 7. CSV download ───────────────────────────────────────────────────────────

CSV_COLUMNS = {"millis_ms", "unix_sec", "count",
               "gpio0", "rms0", "gpio1", "rms1",
               "gpio2", "rms2", "gpio3", "rms3"}

def test_download_content_type():
    """GET /session/download returns CSV content type."""
    r = get("/session/download")
    assert r.status_code == 200
    ct = r.headers.get("Content-Type", "")
    assert "text/csv" in ct or "application/octet-stream" in ct

def test_csv_columns():
    """CSV always has 11 columns: 3 meta + 4 fixed gpio/rms slot pairs."""
    time.sleep(1)
    rows = list(csv.DictReader(io.StringIO(get("/session/download").text)))
    assert len(rows) > 0, "CSV is empty"
    assert set(rows[0].keys()) == CSV_COLUMNS

def test_csv_millis_monotonic():
    """millis_ms column is monotonically non-decreasing."""
    rows = list(csv.DictReader(io.StringIO(get("/session/download").text)))
    if len(rows) < 2:
        pytest.skip("Not enough rows")
    ms = [int(row["millis_ms"]) for row in rows]
    for i, (a, b) in enumerate(zip(ms, ms[1:])):
        assert b >= a, f"millis_ms went backwards at row {i}: {a} → {b}"

def test_csv_rms_values_valid():
    """rms0..rms3 are floats in range [0, 1]."""
    rows = list(csv.DictReader(io.StringIO(get("/session/download").text)))
    if not rows:
        pytest.skip("No rows")
    for row in rows[:20]:
        for col in ("rms0", "rms1", "rms2", "rms3"):
            v = float(row[col])
            assert 0.0 <= v <= 1.0, f"{col}={v} out of range [0,1]"

def test_csv_gpio_columns_match_channels():
    """The single active gpio slot in the CSV is the fixed channel, GPIO10."""
    delete("/session")
    post("/cmd", json={"cmd": "start"})
    time.sleep(1.5)
    rows = list(csv.DictReader(io.StringIO(get("/session/download").text)))
    assert rows, "No CSV rows to verify gpio columns"
    for row in rows[:20]:
        assert int(row["gpio0"]) == FIXED_CHANNEL, f"gpio0={row['gpio0']} != {FIXED_CHANNEL}"

def test_csv_inactive_slots_are_zero():
    """Slots beyond the single active channel have gpio=0 and rms=0.0000."""
    delete("/session")
    post("/cmd", json={"cmd": "start"})
    time.sleep(1.5)
    rows = list(csv.DictReader(io.StringIO(get("/session/download").text)))
    assert rows, "No rows"
    for row in rows[:20]:
        for slot in (1, 2, 3):
            assert int(row[f"gpio{slot}"]) == 0, f"inactive gpio{slot} should be 0"
            assert float(row[f"rms{slot}"]) == pytest.approx(0.0, abs=1e-6), \
                f"inactive rms{slot} should be 0.0"

def test_csv_count_column_matches_channel_count():
    """count column in every row equals the configured channel_count."""
    cc = get("/status").json()["config"]["channel_count"]
    rows = list(csv.DictReader(io.StringIO(get("/session/download").text)))
    if not rows:
        pytest.skip("No rows")
    for row in rows[:20]:
        assert int(row["count"]) == cc, \
            f"count={row['count']} != channel_count={cc}"


# ── 8. /session/records (paginated JSON) ──────────────────────────────────────

def test_session_records_structure():
    """GET /session/records returns total, offset, and rows[] with gpio/rms arrays."""
    post("/cmd", json={"cmd": "start"})
    time.sleep(1)
    d = get("/session/records?offset=0&count=50").json()
    for field in ("total", "offset", "rows"):
        assert field in d, f"Missing '{field}' in /session/records"
    assert isinstance(d["rows"], list)
    if d["rows"]:
        row = d["rows"][0]
        for field in ("ms", "unix", "gpio", "rms"):
            assert field in row, f"Missing '{field}' in record row"
        assert len(row["gpio"]) == MAX_CHANNELS
        assert len(row["rms"]) == MAX_CHANNELS

def test_session_records_count_limit():
    """count is clamped to at most 1000 rows per page."""
    d = get("/session/records?offset=0&count=99999").json()
    assert len(d["rows"]) <= 1000


# ── 9. Delete ─────────────────────────────────────────────────────────────────

def test_delete_clears_data():
    """DELETE /session resets record count to near-zero."""
    post("/cmd", json={"cmd": "start"})
    time.sleep(1)
    r = delete("/session")
    assert r.status_code == 200
    assert r.json().get("ok") is True
    report = get("/session/report").json()
    assert report.get("record_count", 999) < 10


# ── 10. Live endpoint ─────────────────────────────────────────────────────────

def test_live_structure():
    """GET /live returns recording, shared channels, samples, and embedded config."""
    d = get("/live").json()
    assert "recording" in d
    assert "channels"  in d
    assert "samples"   in d
    assert "config"    in d
    assert isinstance(d["channels"], list)
    assert 1 <= len(d["channels"]) <= MAX_CHANNELS
    assert isinstance(d["samples"], list)
    for ch in d["channels"]:
        assert {"slot", "gpio", "name", "adc", "adc_ch", "rms"}.issubset(ch.keys())
        assert ch["gpio"] in SAFE_PINS

def test_live_channel_count_matches_channels():
    """/live channel_count equals len(channels)."""
    d = get("/live").json()
    assert d.get("channel_count") == len(d.get("channels", [])), \
        f"channel_count={d.get('channel_count')} != len(channels)={len(d.get('channels', []))}"

def test_live_no_legacy_dual_pin_fields():
    """The old dual stream/record contract is gone; these fields must NOT appear."""
    d = get("/live").json()
    for stale in ("recording_channels", "rms_L", "rms_R", "stream_count", "stream_pins"):
        assert stale not in d, f"Stale field '{stale}' still present in /live"

def test_live_samples_have_v_array():
    """Each sample in /live has v[] sized to the active channel count."""
    d = get("/live").json()
    samples = d.get("samples", [])
    if not samples:
        pytest.skip("No samples yet")
    assert "v" in samples[0]
    assert len(samples[0]["v"]) == d["channel_count"]

def test_live_delivers_fresh_samples():
    """Two consecutive /live calls deliver new samples."""
    get("/live")           # drain buffer
    time.sleep(0.2)
    d = get("/live").json()
    assert len(d.get("samples", [])) > 0

def test_live_rms_range():
    """All live channel RMS values are in [0, 1] (±0.01 tolerance for rounding)."""
    d = get("/live").json()
    for ch in d.get("channels", []):
        assert -0.01 <= ch.get("rms", -1) <= 1.01

def test_live_cmd_stop_start():
    """Stop/start via /cmd is reflected in next /live response."""
    post("/cmd", json={"cmd": "stop"})
    time.sleep(0.3)
    assert get("/live").json().get("recording") is False
    post("/cmd", json={"cmd": "start"})
    time.sleep(0.3)
    assert get("/live").json().get("recording") is True

def test_live_sample_rate_hz():
    """/live reports sample_rate_hz == 500 (SAMPLE_RATE_HZ in firmware)."""
    d = get("/live").json()
    assert d.get("sample_rate_hz") == SAMPLE_RATE, \
        f"sample_rate_hz={d.get('sample_rate_hz')} (expected {SAMPLE_RATE}"

def test_live_config_embedded():
    """/live embeds the shared config object (channel_count, channels, record_on_boot)."""
    d = get("/live").json()
    cfg = d.get("config", {})
    for field in ("channel_count", "channels", "record_on_boot"):
        assert field in cfg, f"Missing '{field}' in /live config"
    # The embedded config must agree with the top-level channel list.
    assert [c for c in cfg["channels"]] == [ch["gpio"] for ch in d["channels"]]


# ── 11. ADC pin quality annotations ──────────────────────────────────────────

def test_adc_pins_quality_field():
    """Every pin in /adc_pins has a valid quality and non-empty note."""
    valid_qualities = {"best", "good", "fair", "noisy"}
    for p in get("/adc_pins").json()["pins"]:
        assert "quality" in p, f"Missing quality for GPIO{p['gpio']}"
        assert "note"    in p, f"Missing note for GPIO{p['gpio']}"
        assert p["quality"] in valid_qualities, \
            f"GPIO{p['gpio']}: unknown quality '{p['quality']}'"
        assert len(p["note"]) > 5, \
            f"GPIO{p['gpio']}: note too short: '{p['note']}'"

def test_adc_pins_noisy_gpio1_gpio2_best_gpio9_gpio10():
    """GPIO1/2 are rated 'noisy'; GPIO9/10 are rated 'best' (verified by self-test)."""
    by_gpio = {p["gpio"]: p for p in get("/adc_pins").json()["pins"]}
    assert by_gpio[1]["quality"]  == "noisy", "GPIO1 should be rated noisy"
    assert by_gpio[2]["quality"]  == "noisy", "GPIO2 should be rated noisy"
    assert by_gpio[9]["quality"]  == "best",  "GPIO9 should be rated best"
    assert by_gpio[10]["quality"] == "best",  "GPIO10 should be rated best"

def test_adc_pins_selectable_set_and_max():
    """/adc_pins exposes exactly the safe ADC1 set and max_channels=4."""
    d = get("/adc_pins").json()
    assert d.get("max_channels") == MAX_CHANNELS
    selectable = {p["gpio"] for p in d.get("pins", [])}
    assert selectable == SAFE_PINS
    assert 3 not in selectable    # strapping pin hidden
    assert 11 not in selectable   # ADC2 hidden

def test_adc_pins_embeds_shared_config():
    """/adc_pins embeds the same shared config object the rest of the API uses."""
    cfg = get("/adc_pins").json().get("config", {})
    for field in ("channel_count", "channels", "record_on_boot"):
        assert field in cfg, f"Missing '{field}' in /adc_pins config"

def test_adc_pins_excluded_list():
    """/adc_pins excluded list documents GPIO3, ADC2 range, and USB pins."""
    exc = get("/adc_pins").json().get("excluded", [])
    assert exc, "excluded list is empty"
    assert any(e.get("gpio") == 3 for e in exc), \
        "GPIO3 (strapping pin) not in excluded list"
    all_text = " ".join(
        (e.get("reason", "") + " " + e.get("gpio_range", "")) for e in exc
    )
    assert "ADC2" in all_text or "11" in all_text, \
        "ADC2 (GPIO11-18, WiFi-shared) not explained in excluded list"
    assert "USB" in all_text or "19" in all_text, \
        "USB pins (GPIO19/20) not in excluded list"


# ── 12. ADC scan ─────────────────────────────────────────────────────────────

def test_adc_scan_structure():
    """GET /adc_scan returns a list of pin measurements with required fields."""
    r = get("/adc_scan", timeout=30)
    assert r.status_code == 200
    d = r.json()
    assert "pins" in d
    assert len(d["pins"]) > 0
    for p in d["pins"]:
        for field in ("gpio", "mean", "stddev", "min", "max"):
            assert field in p, f"Missing field '{field}' in pin entry: {p}"

def test_adc_scan_all_safe_pins_with_valid_ranges():
    """Scan covers all 9 safe ADC1 pins; values are in 12-bit range [0, 4095]."""
    r = get("/adc_scan", timeout=30)
    d = r.json()
    gpios = {p["gpio"] for p in d["pins"]}
    assert gpios == SAFE_PINS, f"Expected all safe ADC1 pins, got GPIOs: {sorted(gpios)}"
    for p in d["pins"]:
        g = p["gpio"]
        assert 0 <= p["mean"] <= 4095, f"GPIO{g} mean={p['mean']} outside 12-bit range"
        assert p["stddev"] >= 0,       f"GPIO{g} stddev={p['stddev']} < 0"
        assert 0 <= p["min"] <= p["mean"] <= p["max"] <= 4095, \
            f"GPIO{g}: min/mean/max ordering broken: {p['min']}/{p['mean']}/{p['max']}"
    assert "note" in d, "Missing note field in /adc_scan response"


# ── 13. /files storage management ────────────────────────────────────────────

def test_files_structure():
    """GET /files returns total_bytes, used_bytes, free_bytes, files[]."""
    d = get("/files").json()
    for field in ("total_bytes", "used_bytes", "free_bytes", "files"):
        assert field in d, f"Missing field '{field}' in /files"
    assert isinstance(d["files"], list)
    assert d["total_bytes"] > 5_000_000, \
        f"total_bytes={d['total_bytes']} < 5 MB; custom partition not active?"
    assert d["free_bytes"] >= 0
    assert d["used_bytes"] >= 0

def test_files_storage_math():
    """total_bytes == used_bytes + free_bytes (within one LittleFS block = 4 kB)."""
    d = get("/files").json()
    computed = d["used_bytes"] + d["free_bytes"]
    assert abs(computed - d["total_bytes"]) <= 4096, (
        f"total={d['total_bytes']} != used={d['used_bytes']} + free={d['free_bytes']} "
        f"(diff={abs(computed - d['total_bytes'])})"
    )

def test_files_holter_has_metadata():
    """The /holter store appears in /files with a records count and download link."""
    post("/cmd", json={"cmd": "start"})
    time.sleep(1.5)
    files = {f["name"]: f for f in get("/files").json()["files"]}
    assert "/holter" in files, "Holter store /holter not listed in /files"
    hf = files["/holter"]
    assert "records"  in hf, "Holter entry missing 'records' field"
    assert "download" in hf, "Holter entry missing 'download' field"
    assert hf["records"] > 0, "Holter reports 0 records while recording is on"
    assert hf["download"] == "/session/download"
    report_count = get("/session/report").json()["record_count"]
    assert abs(hf["records"] - report_count) <= 5, \
        f"files.records={hf['records']} diverges from report.record_count={report_count}"

def test_files_delete_specific_nonexistent():
    """DELETE /files?name=/nosuchfile returns ok:false (file not found)."""
    r = delete("/files", params={"name": "/nosuchfile_xyz.bin"})
    assert r.status_code == 200
    assert r.json().get("ok") is False, \
        "Expected ok:false when deleting a nonexistent file"

def test_files_delete_all():
    """DELETE /files (no name param) wipes data; reports deleted_files and clears Holter."""
    post("/cmd", json={"cmd": "start"})
    time.sleep(1.5)
    r = delete("/files")
    d = r.json()
    assert d.get("ok") is True
    assert "deleted_files" in d, "Missing deleted_files count in response"
    # Holter is cleared regardless of how many loose files existed.
    assert get("/session/report").json()["record_count"] < 10


# ── 14. /device discovery endpoint ───────────────────────────────────────────

def test_device_endpoint():
    """GET /device returns device name, version, IP, MAC, uptime; MAC is XX:XX:XX:XX:XX:XX."""
    d = get("/device").json()
    assert d.get("device") == "neckquest", \
        f"device field: expected 'neckquest', got '{d.get('device')}'"
    for field in ("version", "ip", "mac", "uptime_ms"):
        assert field in d, f"Missing field '{field}' in /device"
    assert d["uptime_ms"] > 0
    mac = d["mac"]
    parts = mac.split(":")
    assert len(parts) == 6 and all(len(p) == 2 for p in parts), \
        f"MAC format invalid: '{mac}' (expected XX:XX:XX:XX:XX:XX)"
    status_ip = get("/status").json()["wifi_ip"]
    assert d["ip"] == status_ip, \
        f"/device ip='{d['ip']}' != /status wifi_ip='{status_ip}'"


# ── 15. /led control ─────────────────────────────────────────────────────────

def test_led_get_structure():
    """GET /led returns led_enabled (bool) and state (known string)."""
    d = get("/led").json()
    assert "led_enabled" in d, "Missing led_enabled in /led"
    assert "state"       in d, "Missing state in /led"
    assert isinstance(d["led_enabled"], bool)
    valid_states = {"boot", "idle", "recording", "streaming", "error_wifi"}
    assert d["state"] in valid_states, \
        f"Unknown LED state: '{d['state']}': expected one of {valid_states}"

def test_led_toggle_enable_disable():
    """POST /led {enabled:false} turns off; {enabled:true} turns on; reflected in GET /led."""
    orig = get("/led").json()["led_enabled"]
    try:
        r = post("/led", json={"enabled": False})
        assert r.json().get("led_enabled") is False
        assert get("/led").json()["led_enabled"] is False

        r = post("/led", json={"enabled": True})
        assert r.json().get("led_enabled") is True
        assert get("/led").json()["led_enabled"] is True
    finally:
        post("/led", json={"enabled": orig})  # always restore


# ── 16. /cmd validation ───────────────────────────────────────────────────────

def test_cmd_unknown_command():
    """POST /cmd with an unrecognised cmd returns ok:false and an error field."""
    d = post("/cmd", json={"cmd": "fly_to_moon"}).json()
    assert d.get("ok") is False
    assert "error" in d, "Missing error field for unknown command"

def test_cmd_bad_json_returns_400():
    """POST /cmd with malformed JSON body returns HTTP 400."""
    r = requests.post(
        f"{BASE_URL}/cmd",
        data="not { valid } json !!!",
        headers={"Content-Type": "application/json"},
        timeout=HTTP_TIMEOUT,
    )
    assert r.status_code == 400

def test_fixed_channel_csv_consistency():
    """The fixed GPIO10 channel is consistent across /status, /live, and CSV export."""
    cfg = get("/status").json()["config"]
    assert cfg["channels"] == [FIXED_CHANNEL], f"channels not fixed: {cfg['channels']}"

    live = get("/live").json()
    assert [ch["gpio"] for ch in live["channels"]] == [FIXED_CHANNEL]

    delete("/session")
    post("/cmd", json={"cmd": "start"})
    time.sleep(1.5)
    rows = list(csv.DictReader(io.StringIO(get("/session/download").text)))
    assert rows, "No CSV rows after 1.5 s of recording"
    for row in rows[:15]:
        assert int(row["gpio0"]) == FIXED_CHANNEL, f"gpio0={row['gpio0']} != {FIXED_CHANNEL}"
