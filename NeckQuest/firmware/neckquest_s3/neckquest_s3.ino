/*
 * NeckQuest: ESP32-S3-N16R8 firmware
 *
 * What it does:
 *   Core 0: one shared set of 1–4 ADC1 channels → RMS → ring buffer
 *   Core 1: HTTP server, status page, live data, CSV download, start/stop recording
 *
 * The device is a streamer + Holter recorder. A single channel selection is the
 * source of truth for live view, recording, history, diagnostics, and the server.
 *
 * Endpoints:
 *   GET  /          plain status page (device info + live state + API list)
 *   GET  /live      JSON: selected channels + RMS + waveform samples
 *   GET  /adc_pins  JSON: safe selectable ADC GPIO list + excluded pins + config
 *   GET  /adc_scan  JSON: raw scan of safe GPIOs (mean/stddev/min/max); pauses live ADC task
 *   POST /cmd       {"cmd":"start"|"stop"|"set_channels", "channels":[...], "record_on_boot":bool}
 *   GET  /device    JSON: device id, ip, mac (for subnet auto-discovery)
 *   GET  /led       JSON: led_enabled, state
 *   POST /led       {"enabled":true/false}: toggle onboard RGB LED
 *   GET  /status    JSON: uptime, NTP time, recording, config, storage
 *   GET  /session/download   CSV: millis_ms, unix_sec, count, gpio0,rms0,...gpio3,rms3
 *   GET  /session/records    JSON: paginated records
 *   GET  /session/report     JSON: record_count, session_s, free_bytes, total_bytes
 *   DELETE /session clear all stored data
 *   GET  /files / DELETE /files   LittleFS storage management
 *
 * Partition scheme required: 16M Flash (3MB APP / 9.9MB LITTLEFS)
 */

#include <Arduino.h>
#include <WiFi.h>
#include <ESPmDNS.h>
#include <esp_sntp.h>
#include <LittleFS.h>
#include <Preferences.h>
#include <WebServer.h>
#include <limits.h>
#include "lib/ArduinoJson/ArduinoJson.h"

#include "config.h"
#include "emg.h"
#include "holter.h"
#include "web_welcome.h"

// ── ADC GPIO list ─────────────────────────────────────────────────────────────
// Safe set = ADC1 only, excluding GPIO3 because it is an ESP32-S3 strapping pin.
static const int ADC_SAFE_PINS[ADC_SAFE_COUNT] = {1, 2, 4, 5, 6, 7, 8, 9, 10};

// Per-pin quality ratings based on ESP32-S3 TRM and community measurements.
// GPIO1/2 (ADC1 CH0/1) have a high noise floor and pick up PMU switching noise;
// multiple forum reports confirm they are unsuitable for µV-level biosignals while
// WiFi is active. GPIO4/6 are acceptable but noisier than the upper channels.
// GPIO9/10 are the quietest ADC1 channels on this board (self-test verified).
struct PinQuality { int gpio; const char* q; const char* note; };
static const PinQuality PIN_QUALITY[] = {
    { 1, "noisy", "ADC1 CH0: high noise floor; PMU/regulator coupling confirmed in community; not suitable for EMG while WiFi is on" },
    { 2, "noisy", "ADC1 CH1: same noise issues as GPIO1; high baseline; avoid for precision bio-signals" },
    { 4, "fair",  "ADC1 CH3: acceptable; slightly elevated noise vs. GPIO5/7-10 in practice" },
    { 5, "good",  "ADC1 CH4: quiet backup channel; solid for EMG" },
    { 6, "fair",  "ADC1 CH5: acceptable; some crosstalk at higher sample rates reported" },
    { 7, "good",  "ADC1 CH6: quiet backup channel; solid for EMG" },
    { 8, "good",  "ADC1 CH7: quiet; validated as EMG recording channel in this project" },
    { 9, "best",  "ADC1 CH8: quietest ADC1 channel; self-test winner; use for EMG" },
    {10, "best",  "ADC1 CH9: quietest ADC1 channel; self-test winner; use for EMG" },
};
static const int PIN_QUALITY_COUNT = (int)(sizeof(PIN_QUALITY) / sizeof(PIN_QUALITY[0]));

static const PinQuality* pinQualityFor(int pin) {
    for (int i = 0; i < PIN_QUALITY_COUNT; i++)
        if (PIN_QUALITY[i].gpio == pin) return &PIN_QUALITY[i];
    return nullptr;
}

static bool isSafeAdcPin(int pin) {
    for (int i = 0; i < ADC_SAFE_COUNT; i++) {
        if (ADC_SAFE_PINS[i] == pin) return true;
    }
    return false;
}

static int safeIndexForPin(int pin) {
    for (int i = 0; i < ADC_SAFE_COUNT; i++) {
        if (ADC_SAFE_PINS[i] == pin) return i;
    }
    return -1;
}

static int adcUnitForPin(int pin) { return pin <= 10 ? 1 : 2; }
static int adcChannelForPin(int pin) { return pin <= 10 ? pin - 1 : pin - 11; }

// ── Globals ───────────────────────────────────────────────────────────────────

static EMGChannel  emg[ADC_SAFE_COUNT];
static HolterLog   holter;
static WebServer   server(80);

static SemaphoreHandle_t snapMutex;
static SemaphoreHandle_t cfgMutex;
static SemaphoreHandle_t holterMutex;  // guards all HolterLog read/write operations

// Persisted runtime config: ONE shared channel selection drives everything.
static volatile int  gChannelCount = ADC_CHANNEL_DEFAULT_COUNT;
static volatile int  gChannelPins[ADC_MAX_SLOTS] = {
    ADC_CHANNEL_DEFAULT_0, 0, 0, 0
};
static volatile bool gRecordOnBoot = ADC_RECORD_ON_BOOT;
static volatile bool gRecording    = ADC_RECORD_ON_BOOT;

// Latest sampled state, drives /live, /status, and Holter logging.
static float snapRms[ADC_MAX_SLOTS] = {};
static int   snapPins[ADC_MAX_SLOTS] = {
    ADC_CHANNEL_DEFAULT_0, 0, 0, 0
};
static int   snapCount = ADC_CHANNEL_DEFAULT_COUNT;
static bool  snapRecording = ADC_RECORD_ON_BOOT;
static bool  snapRecordOnBoot = ADC_RECORD_ON_BOOT;

// Ring buffer: filtered channel samples for /live endpoint. Only slots
// 0..channel_count-1 are meaningful; inactive slots are zero-filled.
static float ring[ADC_MAX_SLOTS][LIVE_RING_N];
static volatile int ringHead = 0;
static volatile int ringTail = 0;

static volatile bool gAdcScanActive = false;

// ── RGB LED state machine ─────────────────────────────────────────────────────
// Board: YD-ESP32-23 — WS2812 NeoPixel on GPIO48 (LED_RGB_PIN in config.h)
//
// State     Colour / pattern              Meaning
// --------  ----------------------------  ------------------------------------
// BOOT      Yellow blink (1 Hz)           Connecting to WiFi
// IDLE      Dim white solid               Ready, nothing active
// RECORDING Green blink (2 Hz)            Holter recording active (green only)
// STREAMING Blue blink (2 Hz)             Browser live stream, not recording
// ERROR     Red rapid blink (5 Hz)        WiFi lost or critical fault
//
enum class LedState : uint8_t { BOOT, IDLE, RECORDING, STREAMING, ERROR_WIFI };

static volatile LedState gLedState  = LedState::BOOT;
static volatile bool     gLedEnabled = true;   // POST /led {"enabled":false} turns off
static volatile uint32_t gLastLiveMs = 0;      // updated by /live handler

// ── NTP time
static uint32_t gNtpBase   = 0;
static uint32_t gNtpMillis = 0;
static bool     gNtpSynced = false;

// ── Time ──────────────────────────────────────────────────────────────────────

static uint32_t currentUnixSec() {
    if (!gNtpSynced) return 0;
    return gNtpBase + (millis() - gNtpMillis) / 1000;
}

static void ntpCallback(struct timeval* tv) {
    gNtpBase   = (uint32_t)tv->tv_sec;
    gNtpMillis = millis();
    gNtpSynced = true;
    Serial.printf("[NTP] Synced: unix=%lu\n", (unsigned long)gNtpBase);
}

// ── WiFi: non-blocking connect + auto-recovery ─────────────────────────────────
// The device must be reachable whenever WiFi is up, at boot or after any later
// outage. We never block the main flow on the link: the HTTP server starts
// unconditionally and these handlers (re)announce mDNS and restart SNTP each time
// an IP is acquired, so discovery + time keep working across reconnects.

static void startMdns() {
    MDNS.end();   // safe even if not started; required before re-begin after reconnect
    if (MDNS.begin(MDNS_NAME)) {
        MDNS.addService("http", "tcp", 80);   // so http://<name>.local is browsable
        Serial.printf("[mDNS] http://%s.local\n", MDNS_NAME);
    } else {
        Serial.println("[mDNS] responder start failed");
    }
}

static void onWiFiEvent(WiFiEvent_t event, WiFiEventInfo_t info) {
    switch (event) {
        case ARDUINO_EVENT_WIFI_STA_GOT_IP:
        case ARDUINO_EVENT_WIFI_STA_GOT_IP6:
            Serial.printf("\n[WiFi] connected, IP: %s\n",
                          WiFi.localIP().toString().c_str());
            startMdns();
            configTime(0, 0, NTP_SERVER);   // (re)start SNTP now that we have a network
            break;
        case ARDUINO_EVENT_WIFI_STA_DISCONNECTED:
            Serial.println("[WiFi] link down, auto-reconnecting in background");
            break;
        default:
            break;
    }
}

// ── Config helpers ────────────────────────────────────────────────────────────

static void getConfigCopy(int& count, int pins[ADC_MAX_SLOTS],
                          bool& recordOnBoot, bool& recordingNow) {
    xSemaphoreTake(cfgMutex, portMAX_DELAY);
    count = gChannelCount;
    for (int i = 0; i < ADC_MAX_SLOTS; i++) pins[i] = gChannelPins[i];
    recordOnBoot = gRecordOnBoot;
    recordingNow = gRecording;
    xSemaphoreGive(cfgMutex);
}

static void loadConfigFromNvs() {
    // Channel is fixed: GPIO10 (left upper trapezius).
    // Recording NEVER auto-resumes: the device always boots IDLE so it can never
    // log uncalibrated data. Recording is started only at runtime, by the Holter
    // UI, and only after a calibration passes. Clear any legacy "rob" NVS key
    // left by older firmware that persisted record-on-boot.
    Preferences prefs;
    if (prefs.begin("nq", false)) {
        if (prefs.isKey("rob")) prefs.remove("rob");
        prefs.end();
    }
    xSemaphoreTake(cfgMutex, portMAX_DELAY);
    gChannelCount   = ADC_CHANNEL_DEFAULT_COUNT;
    gChannelPins[0] = ADC_CHANNEL_DEFAULT_0;
    gRecordOnBoot   = false;
    xSemaphoreGive(cfgMutex);
    gRecording = false;
    Serial.printf("[Config] GPIO%d (left upper trapezius) · boots idle (no auto-record)\n",
        ADC_CHANNEL_DEFAULT_0);
}

static void addConfigJson(JsonObject parent) {
    int count, pins[ADC_MAX_SLOTS];
    bool recordOnBoot, recordingNow;
    getConfigCopy(count, pins, recordOnBoot, recordingNow);

    parent["channel_count"] = count;
    JsonArray cp = parent["channels"].to<JsonArray>();
    for (int i = 0; i < count; i++) cp.add(pins[i]);

    parent["record_on_boot"] = recordOnBoot;
    parent["recording"] = recordingNow;
}

// ── LED ───────────────────────────────────────────────────────────────────────

static void ledUpdateState() {
    if (WiFi.status() != WL_CONNECTED) {
        gLedState = LedState::ERROR_WIFI;
    } else if (gRecording) {
        gLedState = LedState::RECORDING;   // headline state, always visible while logging
    } else if ((millis() - gLastLiveMs) < 500) {
        gLedState = LedState::STREAMING;
    } else {
        gLedState = LedState::IDLE;
    }
}

static void ledTick() {
    if (!gLedEnabled) {
        rgbLedWrite(LED_RGB_PIN, 0, 0, 0);
        return;
    }
    uint32_t t = millis();
    switch (gLedState) {
        case LedState::BOOT: {
            bool on = (t / 500) & 1;
            rgbLedWrite(LED_RGB_PIN, on ? 22 : 0, on ? 15 : 0, 0);
            break;
        }
        case LedState::IDLE: {
            rgbLedWrite(LED_RGB_PIN, 8, 8, 8);
            break;
        }
        case LedState::RECORDING: {
            // Green 2 Hz blink. ALWAYS green-only while recording. Recording takes
            // precedence over live streaming; blue is reserved for the STREAMING
            // (not-recording) state so the two are never shown at once.
            bool on = (t / 250) & 1;
            rgbLedWrite(LED_RGB_PIN, 0, on ? 12 : 0, 0);
            break;
        }
        case LedState::STREAMING: {
            bool on = (t / 250) & 1;
            rgbLedWrite(LED_RGB_PIN, 0, 0, on ? 12 : 0);
            break;
        }
        case LedState::ERROR_WIFI: {
            bool on = (t / 100) & 1;
            rgbLedWrite(LED_RGB_PIN, on ? 28 : 0, 0, 0);
            break;
        }
    }
}

// ── ADC loop — Core 0 ─────────────────────────────────────────────────────────

static void taskADC(void*) {
    int lastMuxPin = -1;

    for (;;) {
        if (gAdcScanActive) {
            vTaskDelay(1);
            continue;
        }

        uint32_t t0 = micros();

        int count, pins[ADC_MAX_SLOTS];
        bool recordOnBoot, recordingNow;
        getConfigCopy(count, pins, recordOnBoot, recordingNow);

        float chFiltered[ADC_MAX_SLOTS] = {};
        float chRms[ADC_MAX_SLOTS] = {};

        for (int i = 0; i < count; i++) {
            int pin = pins[i];
            int idx = safeIndexForPin(pin);
            if (idx < 0) continue;
            if (lastMuxPin != pin) {
                pinMode(pin, INPUT);
                for (int k = 0; k < ADC_MUX_DUMMY_READS; k++) analogRead(pin);
                lastMuxPin = pin;
            }
            chFiltered[i] = emg[idx].push(analogRead(pin));
            chRms[i] = emg[idx].rms();
        }

        if (xSemaphoreTake(snapMutex, 0) == pdTRUE) {
            snapCount = count;
            for (int i = 0; i < ADC_MAX_SLOTS; i++) {
                snapPins[i] = pins[i];
                snapRms[i] = chRms[i];
            }
            snapRecording = recordingNow;
            snapRecordOnBoot = recordOnBoot;
            xSemaphoreGive(snapMutex);
        }

        // Fill ring buffer (SPSC: Core 0 owns ringHead, Core 1 owns ringTail).
        // On overflow the producer silently overwrites the oldest slot; the
        // consumer (buildLiveJSON) detects a lap and resets its tail to head.
        for (int i = 0; i < ADC_MAX_SLOTS; i++) {
            ring[i][ringHead] = (i < count) ? chFiltered[i] : 0.0f;
        }
        ringHead = (ringHead + 1) % LIVE_RING_N;
        // Never touch ringTail from Core 0; only Core 1 advances it.

        // Always block for at least one FreeRTOS tick so IDLE0 can run and feed the
        // Task Watchdog. Without this, delayMicroseconds() busy-waits starve IDLE0
        // → WDT fires → crash loop. vTaskDelay(1) adds ~1 ms overhead, which is
        // fine for 500 Hz target (2 ms period) while keeping Core 0 stable.
        vTaskDelay(1);
        uint32_t elapsed = micros() - t0;
        if (SAMPLE_US > elapsed) delayMicroseconds(SAMPLE_US - elapsed);
    }
}

// ── Live JSON ─────────────────────────────────────────────────────────────────

static String buildLiveJSON() {
    float rms[ADC_MAX_SLOTS];
    int pins[ADC_MAX_SLOTS];
    int count;
    bool rec, recordOnBoot;

    xSemaphoreTake(snapMutex, portMAX_DELAY);
    count = snapCount;
    for (int i = 0; i < ADC_MAX_SLOTS; i++) {
        rms[i] = snapRms[i];
        pins[i] = snapPins[i];
    }
    rec = snapRecording;
    recordOnBoot = snapRecordOnBoot;
    xSemaphoreGive(snapMutex);

    JsonDocument doc;
    doc["recording"] = rec;
    doc["record_on_boot"] = recordOnBoot;
    doc["sample_rate_hz"] = SAMPLE_RATE_HZ;
    doc["channel_count"] = count;

    JsonArray channels = doc["channels"].to<JsonArray>();
    for (int i = 0; i < count; i++) {
        int pin = pins[i];
        JsonObject ch = channels.add<JsonObject>();
        ch["slot"] = i;
        ch["gpio"] = pin;
        ch["name"] = String("GPIO") + String(pin);
        ch["adc"] = String("ADC") + String(adcUnitForPin(pin));
        ch["adc_ch"] = adcChannelForPin(pin);
        ch["rms"] = roundf(rms[i] * 10000.f) / 10000.f;
    }

    JsonObject cfg = doc["config"].to<JsonObject>();
    addConfigJson(cfg);

    JsonArray samples = doc["samples"].to<JsonArray>();
    // Snapshot both pointers; ringHead is written only by Core 0 (volatile read
    // is sufficient for a single aligned int on Xtensa LX7).
    int head = ringHead;
    int tail = ringTail;
    // Lap detection: if the producer has overwritten more than half the ring
    // since we last consumed, we've been lapped; jump tail to a recent position
    // so we always show fresh data instead of confused old data.
    int available = (head - tail + LIVE_RING_N) % LIVE_RING_N;
    if (available > LIVE_RING_N - 4) tail = head;
    int n = 0;
    while (tail != head && n < LIVE_SAMPLES_PER_FRAME * 2) {
        JsonObject s = samples.add<JsonObject>();
        JsonArray v = s["v"].to<JsonArray>();
        for (int i = 0; i < count; i++) {
            v.add(roundf(ring[i][tail] * 1000.f) / 1000.f);
        }
        tail = (tail + 1) % LIVE_RING_N;
        n++;
    }
    ringTail = tail;  // Core 1 is the sole writer of ringTail

    String out; serializeJson(doc, out); return out;
}

// ── HTTP ──────────────────────────────────────────────────────────────────────

static void addCORS() {
    server.sendHeader("Access-Control-Allow-Origin", "*");
    server.sendHeader("Cache-Control", "no-cache");
}

static void sendJson(const JsonDocument& doc) {
    String out; serializeJson(doc, out);
    server.send(200, "application/json", out);
}

static void setupRoutes() {

    // Device status page (single embedded page; rich UIs live on the server)
    server.on("/", HTTP_GET, [] { server.send(200, "text/html", WEB_WELCOME); });

    // GET /live: polled by browser every 100 ms
    server.on("/live", HTTP_GET, []() {
        gLastLiveMs = millis();  // marks "streaming" state for LED
        addCORS();
        server.send(200, "application/json", buildLiveJSON());
    });

    // GET /adc_pins: safe list that the browser can select.
    server.on("/adc_pins", HTTP_GET, []() {
        addCORS();
        JsonDocument doc;
        JsonArray arr = doc["pins"].to<JsonArray>();
        for (int i = 0; i < ADC_SAFE_COUNT; i++) {
            int pin = ADC_SAFE_PINS[i];
            JsonObject o = arr.add<JsonObject>();
            o["gpio"] = pin;
            o["name"] = String("GPIO") + String(pin);
            o["adc"] = String("ADC") + String(adcUnitForPin(pin));
            o["adc_ch"] = adcChannelForPin(pin);
            const PinQuality* pq = pinQualityFor(pin);
            o["quality"] = pq ? pq->q : "ok";
            o["note"]    = pq ? pq->note : "safe ADC1";
        }

        JsonArray excluded = doc["excluded"].to<JsonArray>();
        {
            JsonObject o = excluded.add<JsonObject>();
            o["gpio"] = 3;
            o["reason"] = "ESP32-S3 strapping pin; avoid for permanent sensor/bias connection";
        }
        {
            JsonObject o = excluded.add<JsonObject>();
            o["gpio_range"] = "GPIO11-GPIO18";
            o["reason"] = "ADC2; shared with WiFi, not stable for WiFi live mode";
        }
        {
            JsonObject o = excluded.add<JsonObject>();
            o["gpio_range"] = "GPIO19-GPIO20";
            o["reason"] = "ADC2 plus native USB D-/D+ on this board";
        }

        doc["max_channels"] = ADC_MAX_SLOTS;
        doc["fixed_channels"] = true;
        JsonObject cfg = doc["config"].to<JsonObject>();
        addConfigJson(cfg);
        doc["note"] = "Channel is FIXED: GPIO10 (left upper trapezius). This list is informational only, runtime selection is disabled.";
        sendJson(doc);
    });

    // POST /cmd:
    //   {"cmd":"start"}
    //   {"cmd":"stop"}
    //   {"cmd":"set_channels",...}  (rejected: channel is fixed)
    server.on("/cmd", HTTP_POST, []() {
        JsonDocument doc;
        if (deserializeJson(doc, server.arg("plain")) != DeserializationError::Ok) {
            server.send(400, "application/json", "{\"error\":\"bad json\"}");
            return;
        }
        const char* cmd = doc["cmd"] | "";
        JsonDocument resp;
        if (strcmp(cmd, "start") == 0) {
            // Recording is runtime-only and must never auto-resume on boot: the
            // Holter UI only sends "start" AFTER a calibration passes, so an
            // uncalibrated boot must stay idle. We deliberately do NOT persist
            // record-on-boot here (see loadConfigFromNvs).
            xSemaphoreTake(cfgMutex, portMAX_DELAY);
            gRecording = true;
            xSemaphoreGive(cfgMutex);
            resp["ok"] = true;
        } else if (strcmp(cmd, "stop") == 0) {
            xSemaphoreTake(cfgMutex, portMAX_DELAY);
            gRecording = false;
            xSemaphoreGive(cfgMutex);
            resp["ok"] = true;
        } else if (strcmp(cmd, "set_channels") == 0) {
            resp["ok"] = false;
            resp["error"] = "channel is fixed: GPIO10 (left upper trapezius), no runtime selection";
            JsonObject cfg = resp["config"].to<JsonObject>();
            addConfigJson(cfg);
        } else {
            resp["ok"] = false;
            resp["error"] = "unknown cmd";
        }
        sendJson(resp);
    });

    server.on("/status", HTTP_GET, []() {
        JsonDocument doc;
        doc["uptime_ms"]    = millis();
        doc["unix_sec"]     = currentUnixSec();
        doc["ntp_synced"]   = gNtpSynced;
        doc["wifi_ip"]      = WiFi.localIP().toString();
        doc["recording"]    = (bool)gRecording;
        xSemaphoreTake(holterMutex, portMAX_DELAY);
        doc["record_count"] = holter.recordCount();
        doc["free_bytes"]   = (uint32_t)holter.freeBytes();
        doc["total_bytes"]  = (uint32_t)holter.totalBytes();
        xSemaphoreGive(holterMutex);
        JsonObject cfg = doc["config"].to<JsonObject>();
        addConfigJson(cfg);
        sendJson(doc);
    });

    // GET /session/report
    server.on("/session/report", HTTP_GET, []() {
        xSemaphoreTake(holterMutex, portMAX_DELAY);
        long n          = holter.recordCount();
        uint32_t freeB  = (uint32_t)holter.freeBytes();
        uint32_t totalB = (uint32_t)holter.totalBytes();
        xSemaphoreGive(holterMutex);
        JsonDocument doc;
        doc["record_count"] = (int)n;
        doc["session_s"]    = (int)(n / LOG_RATE_HZ);
        doc["free_bytes"]   = freeB;
        doc["total_bytes"]  = totalB;
        JsonObject cfg = doc["config"].to<JsonObject>();
        addConfigJson(cfg);
        sendJson(doc);
    });

    // GET /session/download: full session as CSV.
    // Columns: millis_ms, unix_sec, count, gpio0, rms0, ... gpio3, rms3
    server.on("/session/download", HTTP_GET, []() {
        addCORS();
        server.sendHeader("Content-Disposition", "attachment; filename=neckquest_session.csv");
        server.setContentLength(CONTENT_LENGTH_UNKNOWN);
        server.send(200, "text/csv", "");

        String header = "millis_ms,unix_sec,count";
        for (int i = 0; i < ADC_MAX_SLOTS; i++) {
            header += ",gpio" + String(i) + ",rms" + String(i);
        }
        header += "\n";
        server.sendContent(header);

        String chunk;
        int rows = 0;
        xSemaphoreTake(holterMutex, portMAX_DELAY);
        holter.forEachRow(0, LONG_MAX, [&](const HolterRow& r) -> bool {
            chunk += String((unsigned long)r.millis_ms);
            chunk += ",";
            chunk += String((unsigned long)r.unix_sec);
            chunk += ",";
            chunk += String((unsigned)r.count);
            for (int i = 0; i < ADC_MAX_SLOTS; i++) {
                chunk += "," + String((unsigned)r.gpio[i]);
                chunk += "," + String(r.rms[i], 4);
            }
            chunk += "\n";
            if (++rows >= 128) {
                xSemaphoreGive(holterMutex);   // yield to taskHolter between chunks
                server.sendContent(chunk);
                chunk = "";
                rows = 0;
                xSemaphoreTake(holterMutex, portMAX_DELAY);
            }
            return true;
        });
        xSemaphoreGive(holterMutex);
        if (chunk.length()) server.sendContent(chunk);
        server.sendContent("");               // terminate chunked stream
    });

    // GET /session/records?offset=N&count=M: paginated JSON (avoids chunked-encoding bug)
    // Returns: {"total":N,"offset":N,"rows":[{"ms":N,"unix":N,"gpio":[...],"rms":[...]},...]}
    server.on("/session/records", HTTP_GET, []() {
        xSemaphoreTake(holterMutex, portMAX_DELAY);
        long total = holter.recordCount();
        xSemaphoreGive(holterMutex);
        long offset = server.hasArg("offset") ? server.arg("offset").toInt() : 0;
        int  count  = server.hasArg("count")  ? server.arg("count").toInt()  : 200;
        if (offset < 0) offset = 0;
        if (count  < 1) count  = 1;
        if (count  > 1000) count = 1000;

        JsonDocument doc;
        doc["total"]  = (int)total;
        doc["offset"] = (int)offset;
        JsonArray rows = doc["rows"].to<JsonArray>();

        xSemaphoreTake(holterMutex, portMAX_DELAY);
        holter.forEachRow(offset, count, [&](const HolterRow& rec) -> bool {
            JsonObject row = rows.add<JsonObject>();
            row["ms"]   = (unsigned long)rec.millis_ms;
            row["unix"] = (unsigned long)rec.unix_sec;
            JsonArray g = row["gpio"].to<JsonArray>();
            JsonArray r = row["rms"].to<JsonArray>();
            for (int i = 0; i < ADC_MAX_SLOTS; i++) {
                g.add((unsigned)rec.gpio[i]);
                r.add(rec.rms[i]);
            }
            return true;
        });
        xSemaphoreGive(holterMutex);
        sendJson(doc);
    });

    server.on("/session", HTTP_DELETE, []() {
        xSemaphoreTake(holterMutex, portMAX_DELAY);
        long before = holter.recordCount();
        holter.clear();
        xSemaphoreGive(holterMutex);
        JsonDocument doc;
        doc["ok"]              = true;
        doc["deleted_records"] = (int)before;
        sendJson(doc);
    });

    // GET /adc_scan: read all safe ADC pins, report mean+stddev.
    // The live ADC task is paused during the scan so analogRead() calls do not
    // race each other across cores.
    server.on("/adc_scan", HTTP_GET, []() {
        const int SAMPLES = 200;
        gAdcScanActive = true;
        delay(5);

        JsonDocument doc;
        JsonArray arr = doc["pins"].to<JsonArray>();

        for (int i = 0; i < ADC_SAFE_COUNT; i++) {
            int pin = ADC_SAFE_PINS[i];
            pinMode(pin, INPUT);
            for (int k = 0; k < 20; k++) { analogRead(pin); delayMicroseconds(100); }

            double sum = 0, sum2 = 0;
            int mn = ADC_MAX, mx = 0;
            for (int k = 0; k < SAMPLES; k++) {
                int v = analogRead(pin);
                sum  += v;
                sum2 += (double)v * v;
                if (v < mn) mn = v;
                if (v > mx) mx = v;
                delayMicroseconds(200);
            }
            double mean   = sum / SAMPLES;
            double var    = sum2 / SAMPLES - mean * mean;
            double stddev = sqrt(var > 0 ? var : 0);

            JsonObject o = arr.add<JsonObject>();
            o["gpio"]   = pin;
            o["adc"]    = String("ADC") + String(adcUnitForPin(pin));
            o["adc_ch"] = adcChannelForPin(pin);
            o["mean"]   = (int)round(mean);
            o["stddev"] = round(stddev * 10) / 10.0;
            o["min"]    = mn;
            o["max"]    = mx;
        }
        doc["note"] = "Inputs floating show antenna/noise behaviour. For real comparison use 10k/10k bias or sensor output.";
        gAdcScanActive = false;
        sendJson(doc);
    });

    // GET /files: list all LittleFS files with size and record metadata
    server.on("/files", HTTP_GET, []() {
        addCORS();
        JsonDocument doc;
        doc["total_bytes"] = (uint32_t)LittleFS.totalBytes();
        doc["used_bytes"]  = (uint32_t)LittleFS.usedBytes();
        doc["free_bytes"]  = (uint32_t)(LittleFS.totalBytes() - LittleFS.usedBytes());
        JsonArray files = doc["files"].to<JsonArray>();

        // The Holter store is many rotating segments; report it as one entry.
        xSemaphoreTake(holterMutex, portMAX_DELAY);
        uint32_t hUsed = (uint32_t)holter.usedBytes();
        long     hRecs = holter.recordCount();
        xSemaphoreGive(holterMutex);
        JsonObject ho = files.add<JsonObject>();
        ho["name"]     = HOLTER_DIR;
        ho["size"]     = hUsed;
        ho["records"]  = hRecs;
        ho["download"] = "/session/download";

        File root = LittleFS.open("/");
        if (root) {
            File entry = root.openNextFile();
            while (entry) {
                String name = String(entry.name());
                if (!name.startsWith("/")) name = "/" + name;
                if (!entry.isDirectory() && name != String(HOLTER_DIR)) {
                    JsonObject fo = files.add<JsonObject>();
                    fo["name"] = name;
                    fo["size"] = (uint32_t)entry.size();
                }
                entry.close();
                entry = root.openNextFile();
            }
            root.close();
        }
        sendJson(doc);
    });

    // DELETE /files?name=/path: delete one file
    // DELETE /files: delete ALL files in LittleFS
    server.on("/files", HTTP_DELETE, []() {
        addCORS();
        String param = server.arg("name");
        JsonDocument doc;
        if (!param.isEmpty()) {
            if (!param.startsWith("/")) param = "/" + param;
            bool ok = LittleFS.remove(param);
            doc["ok"]   = ok;
            doc["name"] = param;
        } else {
            // Collect names first to avoid modifying the directory during iteration
            String names[64];
            int nc = 0;
            File root = LittleFS.open("/");
            if (root) {
                File entry = root.openNextFile();
                while (entry && nc < 64) {
                    String n = String(entry.name());
                    if (!n.startsWith("/")) n = "/" + n;
                    names[nc++] = n;
                    entry.close();
                    entry = root.openNextFile();
                }
                root.close();
            }
            int deleted = 0;
            for (int i = 0; i < nc; i++) if (LittleFS.remove(names[i])) deleted++;
            xSemaphoreTake(holterMutex, portMAX_DELAY);
            holter.clear();              // also wipe the rolling Holter segments
            xSemaphoreGive(holterMutex);
            doc["ok"]            = true;
            doc["deleted_files"] = deleted;
        }
        sendJson(doc);
    });

    // GET /led: returns LED enabled state and current mode
    server.on("/led", HTTP_GET, []() {
        addCORS();
        static const char* names[] = {"boot","idle","recording","streaming","error_wifi"};
        JsonDocument doc;
        doc["led_enabled"] = (bool)gLedEnabled;
        doc["state"]       = names[(int)gLedState];
        sendJson(doc);
    });

    // POST /led: {"enabled":true} or {"enabled":false}
    server.on("/led", HTTP_POST, []() {
        JsonDocument doc;
        if (deserializeJson(doc, server.arg("plain")) != DeserializationError::Ok) {
            server.send(400, "application/json", "{\"error\":\"bad json\"}");
            return;
        }
        if (doc["enabled"].is<bool>()) gLedEnabled = doc["enabled"].as<bool>();
        JsonDocument resp;
        resp["led_enabled"] = (bool)gLedEnabled;
        sendJson(resp);
    });

    // GET /device: device discovery endpoint.
    server.on("/device", HTTP_GET, []() {
        addCORS();
        JsonDocument doc;
        doc["device"]  = "neckquest";
        doc["version"] = "1.2-adc-universal";
        doc["ip"]      = WiFi.localIP().toString();
        doc["mac"]     = WiFi.macAddress();
        doc["uptime_ms"] = millis();
        sendJson(doc);
    });

    server.onNotFound([]() { server.send(404, "text/plain", "Not found"); });
}

// ── Holter task — Core 1, priority 3 ─────────────────────────────────────────
// Writes one Holter record every (1000/LOG_RATE_HZ) ms at a fixed cadence,
// independent of how long server.handleClient() takes. holterMutex ensures
// forEachRow/clear in HTTP handlers don't race with append().

static void taskHolter(void*) {
    const TickType_t period = pdMS_TO_TICKS(1000u / LOG_RATE_HZ);
    TickType_t lastWake = xTaskGetTickCount();
    for (;;) {
        vTaskDelayUntil(&lastWake, period);
        // Prevent burst catch-up: if holterMutex blocked us for multiple periods,
        // vTaskDelayUntil accumulates debt and would fire N times in a row, writing
        // N identical snapshots (flat-line artifact in delta encoding). Reset the
        // timeline instead; we miss those records, which is far less harmful.
        if ((TickType_t)(xTaskGetTickCount() - lastWake) > period)
            lastWake = xTaskGetTickCount();
        if (!gRecording) continue;
        float rms[ADC_MAX_SLOTS];
        int   pins[ADC_MAX_SLOTS];
        int   count;
        xSemaphoreTake(snapMutex, portMAX_DELAY);
        count = snapCount;
        for (int i = 0; i < ADC_MAX_SLOTS; i++) {
            rms[i]  = snapRms[i];
            pins[i] = snapPins[i];
        }
        xSemaphoreGive(snapMutex);
        xSemaphoreTake(holterMutex, portMAX_DELAY);
        holter.append(rms, pins, count, currentUnixSec());
        xSemaphoreGive(holterMutex);
    }
}


// ── LED task — Core 1, priority 5 ────────────────────────────────────────────
// Runs at a fixed 20 ms cadence (50 Hz) regardless of how long server.handleClient()
// takes. vTaskDelayUntil wakes the task at its scheduled time even if an HTTP
// handler held the CPU for hundreds of milliseconds.

static void taskLED(void*) {
    const TickType_t period = pdMS_TO_TICKS(20);
    TickType_t lastWake = xTaskGetTickCount();
    for (;;) {
        ledUpdateState();
        ledTick();
        vTaskDelayUntil(&lastWake, period);
    }
}


// ── Setup ─────────────────────────────────────────────────────────────────────

void setup() {
    Serial.begin(115200);
    delay(200);
    Serial.println("\n[NeckQuest] ESP32-S3 starting...");

    analogSetAttenuation(ADC_11db);
    analogReadResolution(ADC_BITS);

    snapMutex   = xSemaphoreCreateMutex();
    cfgMutex    = xSemaphoreCreateMutex();
    holterMutex = xSemaphoreCreateMutex();
    loadConfigFromNvs();

    for (int i = 0; i < ADC_SAFE_COUNT; i++) pinMode(ADC_SAFE_PINS[i], INPUT);

    holter.begin();

    sntp_set_time_sync_notification_cb(ntpCallback);

    WiFi.onEvent(onWiFiEvent);
    WiFi.mode(WIFI_STA);
    WiFi.setAutoReconnect(true);
    WiFi.persistent(false);   // creds are compile-time; don't wear NVS each boot

    IPAddress ip, gw, sn;
    if (strlen(STATIC_IP) > 0 &&
        ip.fromString(STATIC_IP) &&
        gw.fromString(STATIC_GATEWAY) &&
        sn.fromString(STATIC_SUBNET)) {
        WiFi.config(ip, gw, sn);
    }

    WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
    Serial.printf("[WiFi] connecting to %s (non-blocking, server starts regardless)",
                  WIFI_SSID);

    // Bounded wait, ONLY for tidy boot logs/LED. We never loop forever here, so the
    // device always reaches server.begin() and is reachable as soon as WiFi is up.
    // mDNS + NTP are (re)started by onWiFiEvent on every GOT_IP, now or later.
    uint32_t wifiStart = millis();
    while (WiFi.status() != WL_CONNECTED &&
           millis() - wifiStart < WIFI_CONNECT_TIMEOUT_MS) {
        delay(250); Serial.print('.');
        bool on = (millis() / 500) & 1;
        rgbLedWrite(LED_RGB_PIN, on ? 22 : 0, on ? 15 : 0, 0);
    }
    rgbLedWrite(LED_RGB_PIN, 0, 0, 0);
    if (WiFi.status() != WL_CONNECTED)
        Serial.printf("\n[WiFi] not up after %lu ms, continuing; retrying in background\n",
                      (unsigned long)WIFI_CONNECT_TIMEOUT_MS);

    setupRoutes();
    server.begin();
    Serial.println("[HTTP] Server on port 80");

    xTaskCreatePinnedToCore(taskADC,    "ADC",    8192, nullptr, 24, nullptr, 0);
    xTaskCreatePinnedToCore(taskHolter, "Holter", 6144, nullptr,  3, nullptr, 1);
    xTaskCreatePinnedToCore(taskLED,    "LED",    2048, nullptr,  5, nullptr, 1);
    Serial.println("[NeckQuest] Ready, ADC live/record mode started");
}

// ── Loop — Core 1 ─────────────────────────────────────────────────────────────

void loop() {
    server.handleClient();

    // Background WiFi recovery safeguard: if the link is down, nudge a reconnect
    // periodically. Belt-and-suspenders on top of WiFi.setAutoReconnect(true) so
    // the device reliably comes back online without a reboot.
    static uint32_t lastWifiCheck = 0;
    uint32_t now = millis();
    if (now - lastWifiCheck >= WIFI_RETRY_INTERVAL_MS) {
        lastWifiCheck = now;
        if (WiFi.status() != WL_CONNECTED) WiFi.reconnect();
    }
}
