#pragma once

// ─────────────────────────────────────────────────────────────────────────────
// WiFi: THE ONLY THING YOU NEED TO CHANGE TO USE THIS FIRMWARE
// ─────────────────────────────────────────────────────────────────────────────
//
// The device runs DHCP. Put your SSID/PASSWORD in secrets.h (see below) and it
// will connect to your network and announce itself at http://neckquest.local
//
// Credentials are NOT stored here. Copy secrets.example.h → secrets.h and edit
// that (gitignored) file:   cp secrets.example.h secrets.h
//
// If your router supports MAC reservations, reserve 192.168.1.8 for
// MAC 98:A3:16:E7:A6:90 so the device always gets the same IP.
// Without a reservation you can still find it via:
//   - http://neckquest.local          (mDNS, works on most systems)
//   - Scan 192.168.1.1–30 via /device (see tests/scan.py or README)
//
// WiFi credentials live in secrets.h (gitignored) so they are never committed.
// Copy secrets.example.h → secrets.h and set your network. If secrets.h is
// missing the build STILL succeeds with the placeholders below; the device just
// won't join WiFi until you provide real credentials.
#if defined(__has_include)
#  if __has_include("secrets.h")
#    include "secrets.h"
#  endif
#endif
#ifndef WIFI_SSID
#  define WIFI_SSID      "CHANGE_ME_SSID"
#endif
#ifndef WIFI_PASSWORD
#  define WIFI_PASSWORD  "CHANGE_ME_PASSWORD"
#endif
#define STATIC_IP       ""          // empty = DHCP; set "x.x.x.x" only if needed
#define STATIC_GATEWAY  "192.168.1.1"
#define STATIC_SUBNET   "255.255.255.0"
#define MDNS_NAME       "neckquest"
#define NTP_SERVER      "pool.ntp.org"

// Boot WiFi connect is NON-BLOCKING: setup() waits at most this long purely for
// tidy boot logs, then starts the HTTP server anyway and keeps retrying the WiFi
// connection in the background. The device therefore never hangs unreachable;
// it becomes available the moment WiFi associates, now or later.
#define WIFI_CONNECT_TIMEOUT_MS  20000
// Background reconnect nudge interval (loop()) when the link is down.
#define WIFI_RETRY_INTERVAL_MS   5000

// ─────────────────────────────────────────────────────────────────────────────
// ADC channels: safe ESP32-S3 diagnostic/recording set
// ─────────────────────────────────────────────────────────────────────────────
//
// ESP32-S3 has ADC1 on GPIO1–GPIO10 and ADC2 on GPIO11–GPIO20.
// This firmware intentionally exposes ONLY the safe ADC1 set below.
//
// Excluded on purpose:
//   GPIO3      - ADC1-capable, but it is an ESP32-S3 strapping pin.
//                A permanently attached sensor/bias network can affect boot/JTAG mode.
//   GPIO11-18  - ADC2; shared with WiFi, unstable while WiFi is running.
//   GPIO19/20  - ADC2 plus native USB D-/D+ on this board.
//
// Safe selectable pins used by the UI/API:
//   GPIO1, GPIO2, GPIO4, GPIO5, GPIO6, GPIO7, GPIO8, GPIO9, GPIO10
//
// ADC-noise rules (see README "ADC noise notes" for the full explanation):
//   • A floating ADC pin is an antenna, not a "zero": always bias every channel
//     to mid-supply through a 10k/10k divider (+ optional 10–100 nF to GND).
//   • Keep EMG on ADC1 only; process every channel identically; no per-channel
//     "magic correction" until wiring/bias is fixed.
//   • Never treat a floating-pin reading as proof a GPIO is good or bad.
//   • /adc_scan pauses taskADC so the two cores don't analogRead() at once.
//
#define ADC_MAX_SLOTS   4
#define ADC_SAFE_COUNT  9

// ─────────────────────────────────────────────────────────────────────────────
// Fixed ADC channel: not runtime-configurable
// ─────────────────────────────────────────────────────────────────────────────
// GPIO10 = left upper trapezius (Advancer Technologies Muscle Sensor V3 output)
// Chosen as the active channel because it is the quietest ADC1 pin on this board,
// rated ★ best in the /adc_pins quality table (self-test: lowest baseline noise).
// Single-channel recording; the multi-slot infrastructure is retained for future expansion.
#define ADC_CHANNEL_DEFAULT_COUNT 1
#define ADC_CHANNEL_DEFAULT_0   10
#define ADC_RECORD_ON_BOOT      false  // user starts recording manually via Holter UI

#define ADC_BITS        12
#define ADC_MAX         4095   // 2^12 - 1
#define ADC_MIDPOINT    2048   // 2^12 / 2
#define ADC_MUX_DUMMY_READS 1  // discard after ADC mux switch to reduce channel carry-over

// ─────────────────────────────────────────────────────────────────────────────
// Sampling
// ─────────────────────────────────────────────────────────────────────────────
#define SAMPLE_RATE_HZ  500
#define SAMPLE_US       2000   // 1 000 000 / SAMPLE_RATE_HZ

// ─────────────────────────────────────────────────────────────────────────────
// EMG pipeline
// ─────────────────────────────────────────────────────────────────────────────
// No digital filters are applied. The raw ADC value is centred, rectified,
// and fed into a rolling RMS. All selected ADC pins use the same processing.
//
#define RMS_WINDOW_MS   200
#define RMS_WINDOW_N    ((int)(SAMPLE_RATE_HZ * RMS_WINDOW_MS / 1000))  // 100 samples

// ─────────────────────────────────────────────────────────────────────────────
// Storage: rolling, compressed Holter store
// ─────────────────────────────────────────────────────────────────────────────
// Records are written lossless but delta-compressed: channel config + start time
// live ONCE in each segment header; every subsequent record stores zig-zag +
// LEB128 varint deltas, so slow-varying EMG RMS packs to ~1-2 bytes per channel.
//
// Data is split into rotating segment files under HOLTER_DIR. When free flash
// drops below HOLTER_MIN_FREE_BYTES the OLDEST segment is deleted, so recording
// runs indefinitely without ever filling the flash ("overwrite death"), and
// writes spread across many files instead of hammering one region (wear-friendly).
#define LOG_RATE_HZ            10
#define HOLTER_DIR             "/holter"
#define HOLTER_SEG_MAX_BYTES   (256 * 1024)   // rotate to a fresh segment at 256 KB
#define HOLTER_MIN_FREE_BYTES  (320 * 1024)   // evict oldest segment to keep this much free
#define HOLTER_MAX_SEGMENTS    128            // upper bound for the segment index scan

// ─────────────────────────────────────────────────────────────────────────────
// Board: YD-ESP32-23 (DORHEA / VCC-GND clone of ESP32-S3-DevKitC-1)
// ─────────────────────────────────────────────────────────────────────────────
// Onboard RGB LED: WS2812 NeoPixel on GPIO48.
//   Use rgbLedWrite(LED_RGB_PIN, r, g, b), built into Arduino ESP32 core,
//   no extra library needed. Values 0–255; keep ≤ 30 to avoid eye strain.
//   GPIO48 is broken out to the P2 header (pin 16) but is already wired to
//   the LED; do not connect anything else to it.
//
// GPIO pins NOT available on this board (hardwired to flash/PSRAM):
//   GPIO26-32  - internal NOR flash (8-line Octal SPI)
//   GPIO33-37  - internal OPI PSRAM (8-line Octal SPI)
//   GPIO19/20  - ESP32-S3 native USB D-/D+ (USB-JTAG / CDC)
//   GPIO43/44  - UART0 TX/RX (also exposed on header, share with care)
//   GPIO0      - BOOT strapping button
//
// Note: this board has TWO USB-C ports:
//   Left port  - CH343P hardware USB-to-serial -> /dev/ttyUSB0 or /dev/ttyACM0
//   Right port - ESP32-S3 native USB-JTAG/CDC -> /dev/ttyACM0 (when CDCOnBoot=cdc)
//   flash.sh uses the right (native) port with CDCOnBoot=cdc.
//
#define LED_RGB_PIN  48

// ─────────────────────────────────────────────────────────────────────────────
// Live stream
// ─────────────────────────────────────────────────────────────────────────────
// Browser polls GET /live every 100 ms. Ring buffer holds ~4 frames per stream slot.
#define LIVE_SAMPLES_PER_FRAME  (SAMPLE_RATE_HZ / 10)   // 50 samples
#define LIVE_RING_N             (LIVE_SAMPLES_PER_FRAME * 4)
