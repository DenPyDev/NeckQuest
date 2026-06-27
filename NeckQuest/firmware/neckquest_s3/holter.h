#pragma once
#include <Arduino.h>
#include <FS.h>
#include <functional>
#include "config.h"

// ─────────────────────────────────────────────────────────────────────────────
// Rolling, delta-compressed Holter store
// ─────────────────────────────────────────────────────────────────────────────
// Data is written as a ring of segment files under HOLTER_DIR. Each segment
// starts with an 18-byte header describing the channel configuration and the
// segment's start time. The body is a stream of records that store ONLY the
// per-channel RMS values, delta-compressed:
//
//   * channel config + start time live ONCE in the header (not per record);
//   * the first record stores absolute values, every later record stores the
//     difference from the previous measurement per channel;
//   * each difference is zig-zag + varint encoded, so slow-changing EMG RMS
//     usually packs into a single byte per channel.
//
// This is lossless (full uint16 resolution is preserved) and turns a 20-byte
// raw record into ~1–2 bytes per channel. Per-record timestamps are
// reconstructed from the header + record index at the fixed LOG_RATE_HZ cadence.
//
// When free flash runs low the OLDEST segment is deleted, so recording can run
// indefinitely without ever filling the flash, and writes spread across many
// files instead of hammering one region.

struct __attribute__((packed)) HolterSegHeader {
    char     magic[4];                 // "NQH2"
    uint8_t  channel_count;            // 1..ADC_MAX_SLOTS
    uint8_t  gpio[ADC_MAX_SLOTS];      // selected GPIO per channel
    uint8_t  log_rate_hz;              // record cadence (LOG_RATE_HZ)
    uint32_t start_unix;               // unix_sec of first record (0 if NTP not synced)
    uint32_t start_millis;             // millis() of first record
};
static_assert(sizeof(HolterSegHeader) == 18, "HolterSegHeader must be 18 bytes");

// One decoded record handed to consumers (CSV / JSON). Timestamps reconstructed.
struct HolterRow {
    uint32_t millis_ms;
    uint32_t unix_sec;
    uint8_t  count;
    uint8_t  gpio[ADC_MAX_SLOTS];
    float    rms[ADC_MAX_SLOTS];       // 0.0–1.0
};

class HolterLog {
public:
    bool   begin();
    void   append(const float rms[ADC_MAX_SLOTS], const int pins[ADC_MAX_SLOTS], int count, uint32_t unix_sec);
    long   recordCount() const;        // total decoded records across all segments
    size_t freeBytes() const;          // free flash on the LittleFS partition
    size_t totalBytes() const;         // total flash on the LittleFS partition
    size_t usedBytes() const;          // bytes used by Holter segments only
    bool   clear();                    // delete every segment

    // Visit decoded rows in chronological order, starting at global index
    // `offset`, for up to `maxRows` rows. `fn` returns false to stop early.
    // Returns the number of rows visited.
    long   forEachRow(long offset, long maxRows,
                      const std::function<bool(const HolterRow&)>& fn) const;

private:
    bool     _mounted     = false;
    uint32_t _activeIndex = 0;                 // current segment number (0 = none this boot)
    int      _activeChannels = 0;              // channel_count of the active segment
    long     _activeCount = 0;                 // records written to the active segment
    uint16_t _prev[ADC_MAX_SLOTS] = {0};       // previous measurement (delta baseline)

    // Persistent write handle, kept open between append() calls to avoid
    // the overhead of 2 LittleFS open/close ops per 100 ms record.
    File     _activeFile;
    uint32_t _activeSizeBytes = 0;  // bytes in active segment (avoids re-open for size check)

    // Cache of record counts for sealed segments (indices are never reused).
    mutable uint32_t _cacheIdx[HOLTER_MAX_SEGMENTS];
    mutable long     _cacheCnt[HOLTER_MAX_SEGMENTS];
    mutable int      _cacheN = 0;

    int      _listSegments(uint32_t out[HOLTER_MAX_SEGMENTS]) const;  // sorted ascending, returns n
    String   _segPath(uint32_t index) const;
    void     _evictUntilFree(size_t needFree);
    uint32_t _nextIndex() const;
    long     _countSegment(uint32_t index, HolterSegHeader& hdrOut) const;   // decode-count body
    long     _recordsIn(uint32_t index) const;                              // cached count
};
