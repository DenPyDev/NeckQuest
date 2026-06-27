#include "holter.h"
#include <LittleFS.h>

static const char* MAGIC = "NQH2";

// ── Varint + zig-zag helpers ──────────────────────────────────────────────────

static inline uint32_t zigzag(int32_t v) { return ((uint32_t)v << 1) ^ (uint32_t)(v >> 31); }
static inline int32_t  unzigzag(uint32_t z) { return (int32_t)(z >> 1) ^ -(int32_t)(z & 1); }

// Append LEB128 varint to a byte buffer; returns new write pointer.
static uint8_t* putVarint(uint8_t* p, uint32_t v) {
    while (v >= 0x80) { *p++ = (uint8_t)(v | 0x80); v >>= 7; }
    *p++ = (uint8_t)v;
    return p;
}

// Read one LEB128 varint from a file. Returns false on EOF / malformed.
static bool getVarint(File& f, uint32_t& out) {
    uint32_t v = 0; int shift = 0;
    for (int i = 0; i < 5; i++) {
        int b = f.read();
        if (b < 0) return false;
        v |= (uint32_t)(b & 0x7F) << shift;
        if (!(b & 0x80)) { out = v; return true; }
        shift += 7;
    }
    return false;
}

// ── Mount ───────────────────────────────────────────────────────────────────

bool HolterLog::begin() {
    if (!LittleFS.begin(false)) {
        Serial.println("[Holter] LittleFS mount failed, formatting...");
        LittleFS.format();
        if (!LittleFS.begin(false)) {
            Serial.println("[Holter] LittleFS mount failed after format");
            return false;
        }
    }
    if (!LittleFS.exists(HOLTER_DIR)) LittleFS.mkdir(HOLTER_DIR);
    _mounted = true;
    Serial.printf("[Holter] mounted, total=%u free=%u used(segments)=%u\n",
        (unsigned)LittleFS.totalBytes(), (unsigned)freeBytes(), (unsigned)usedBytes());
    return true;
}

// ── Segment helpers ───────────────────────────────────────────────────────────

String HolterLog::_segPath(uint32_t index) const {
    char buf[40];
    snprintf(buf, sizeof(buf), "%s/%06u.nqh", HOLTER_DIR, (unsigned)index);
    return String(buf);
}

int HolterLog::_listSegments(uint32_t out[HOLTER_MAX_SEGMENTS]) const {
    int n = 0;
    File dir = LittleFS.open(HOLTER_DIR);
    if (!dir) return 0;
    File e = dir.openNextFile();
    while (e && n < HOLTER_MAX_SEGMENTS) {
        if (!e.isDirectory()) {
            String name = String(e.name());
            int slash = name.lastIndexOf('/');
            if (slash >= 0) name = name.substring(slash + 1);
            if (name.endsWith(".nqh")) {
                uint32_t idx = (uint32_t)strtoul(name.c_str(), nullptr, 10);
                if (idx > 0) out[n++] = idx;
            }
        }
        e.close();
        e = dir.openNextFile();
    }
    dir.close();
    for (int i = 1; i < n; i++) {            // insertion sort ascending (n is small)
        uint32_t k = out[i];
        int j = i - 1;
        while (j >= 0 && out[j] > k) { out[j + 1] = out[j]; j--; }
        out[j + 1] = k;
    }
    return n;
}

uint32_t HolterLog::_nextIndex() const {
    uint32_t segs[HOLTER_MAX_SEGMENTS];
    int n = _listSegments(segs);
    return n ? segs[n - 1] + 1 : 1;
}

// Decode a segment's body to count complete records. Fills hdrOut.
long HolterLog::_countSegment(uint32_t index, HolterSegHeader& hdrOut) const {
    File f = LittleFS.open(_segPath(index), "r");
    if (!f) return 0;
    if (f.readBytes((char*)&hdrOut, sizeof(hdrOut)) != sizeof(hdrOut) ||
        memcmp(hdrOut.magic, MAGIC, 4) != 0 ||
        hdrOut.channel_count < 1 || hdrOut.channel_count > ADC_MAX_SLOTS) {
        f.close();
        return 0;
    }
    long recs = 0;
    uint32_t z;
    while (true) {
        bool complete = true;
        for (int i = 0; i < hdrOut.channel_count; i++) {
            if (!getVarint(f, z)) { complete = false; break; }
        }
        if (!complete) break;
        recs++;
    }
    f.close();
    return recs;
}

long HolterLog::_recordsIn(uint32_t index) const {
    if (index == _activeIndex) return _activeCount;
    for (int i = 0; i < _cacheN; i++) if (_cacheIdx[i] == index) return _cacheCnt[i];
    HolterSegHeader hdr;
    long c = _countSegment(index, hdr);
    if (_cacheN < HOLTER_MAX_SEGMENTS) { _cacheIdx[_cacheN] = index; _cacheCnt[_cacheN] = c; _cacheN++; }
    return c;
}

void HolterLog::_evictUntilFree(size_t needFree) {
    uint32_t segs[HOLTER_MAX_SEGMENTS];
    while (freeBytes() < needFree) {
        int n = _listSegments(segs);
        int victim = -1;
        for (int i = 0; i < n; i++) if (segs[i] != _activeIndex) { victim = i; break; }
        if (victim < 0) break;             // only the active segment remains
        LittleFS.remove(_segPath(segs[victim]));
        Serial.printf("[Holter] evicted oldest segment %06u to free space\n",
                      (unsigned)segs[victim]);
    }
}

// ── Append ────────────────────────────────────────────────────────────────────

void HolterLog::append(const float rms[ADC_MAX_SLOTS], const int pins[ADC_MAX_SLOTS],
                       int count, uint32_t unix_sec) {
    if (!_mounted) return;
    if (count < 1) count = 1;
    if (count > ADC_MAX_SLOTS) count = ADC_MAX_SLOTS;

    bool needNew = (_activeIndex == 0) || (_activeChannels != count);
    if (!needNew) {
        if (!_activeFile || _activeSizeBytes >= HOLTER_SEG_MAX_BYTES) needNew = true;
    }

    if (needNew) {
        if (_activeFile) _activeFile.close();
        _evictUntilFree((size_t)HOLTER_SEG_MAX_BYTES + HOLTER_MIN_FREE_BYTES);
        _activeIndex    = _nextIndex();
        _activeChannels = count;
        _activeCount    = 0;
        _activeSizeBytes = 0;
        for (int i = 0; i < ADC_MAX_SLOTS; i++) _prev[i] = 0;   // reset delta baseline

        HolterSegHeader hdr{};
        memcpy(hdr.magic, MAGIC, 4);
        hdr.channel_count = (uint8_t)count;
        for (int i = 0; i < ADC_MAX_SLOTS; i++)
            hdr.gpio[i] = (uint8_t)((i < count) ? pins[i] : 0);
        hdr.log_rate_hz  = (uint8_t)LOG_RATE_HZ;
        hdr.start_unix   = unix_sec;
        hdr.start_millis = (uint32_t)millis();

        {
            File f = LittleFS.open(_segPath(_activeIndex), "w", true);
            if (!f) { Serial.println("[Holter] segment create failed"); _activeIndex = 0; return; }
            f.write((const uint8_t*)&hdr, sizeof(hdr));
            f.close();
        }
        _activeSizeBytes = sizeof(HolterSegHeader);
        // Open once in append mode; handle stays open for all subsequent records.
        _activeFile = LittleFS.open(_segPath(_activeIndex), "a");
        if (!_activeFile) { Serial.println("[Holter] segment open for append failed"); _activeIndex = 0; return; }
    } else if (freeBytes() < HOLTER_MIN_FREE_BYTES) {
        _evictUntilFree(HOLTER_MIN_FREE_BYTES);
    }

    // Encode per-channel zig-zag varint deltas from the previous measurement.
    uint8_t buf[ADC_MAX_SLOTS * 5];
    uint8_t* p = buf;
    for (int i = 0; i < count; i++) {
        float v = rms[i];
        if (v < 0.0f) v = 0.0f;
        if (v > 1.0f) v = 1.0f;
        uint16_t cur = (uint16_t)(v * 10000.0f);
        int32_t delta = (int32_t)cur - (int32_t)_prev[i];
        p = putVarint(p, zigzag(delta));
        _prev[i] = cur;
    }

    if (!_activeFile) {
        _activeFile = LittleFS.open(_segPath(_activeIndex), "a");
        if (!_activeFile) { Serial.println("[Holter] append open failed"); return; }
    }
    size_t nb = (size_t)(p - buf);
    _activeFile.write(buf, nb);
    _activeFile.flush();   // commit to LittleFS page cache; avoids data loss on power cut
    _activeSizeBytes += nb;
    _activeCount++;
}

// ── Queries ─────────────────────────────────────────────────────────────────

long HolterLog::recordCount() const {
    if (!_mounted) return 0;
    uint32_t segs[HOLTER_MAX_SEGMENTS];
    int n = _listSegments(segs);
    long total = 0;
    for (int i = 0; i < n; i++) total += _recordsIn(segs[i]);
    return total;
}

size_t HolterLog::usedBytes() const {
    if (!_mounted) return 0;
    uint32_t segs[HOLTER_MAX_SEGMENTS];
    int n = _listSegments(segs);
    size_t used = 0;
    for (int i = 0; i < n; i++) {
        File f = LittleFS.open(_segPath(segs[i]), "r");
        if (f) { used += f.size(); f.close(); }
    }
    return used;
}

size_t HolterLog::freeBytes() const {
    if (!_mounted) return 0;
    return LittleFS.totalBytes() - LittleFS.usedBytes();
}

size_t HolterLog::totalBytes() const {
    if (!_mounted) return 0;
    return LittleFS.totalBytes();
}

bool HolterLog::clear() {
    if (!_mounted) return false;
    if (_activeFile) _activeFile.close();
    _activeSizeBytes = 0;
    uint32_t segs[HOLTER_MAX_SEGMENTS];
    int n = _listSegments(segs);
    for (int i = 0; i < n; i++) LittleFS.remove(_segPath(segs[i]));
    _activeIndex = 0;
    _activeChannels = 0;
    _activeCount = 0;
    _cacheN = 0;
    return true;
}

// ── Iteration ─────────────────────────────────────────────────────────────────

long HolterLog::forEachRow(long offset, long maxRows,
                           const std::function<bool(const HolterRow&)>& fn) const {
    if (!_mounted || maxRows <= 0) return 0;
    if (offset < 0) offset = 0;

    uint32_t segs[HOLTER_MAX_SEGMENTS];
    int n = _listSegments(segs);

    long globalIdx = 0;   // index of the first record in the current segment
    long visited   = 0;

    for (int s = 0; s < n; s++) {
        long recs = _recordsIn(segs[s]);
        if (recs <= 0) continue;
        if (offset >= globalIdx + recs) { globalIdx += recs; continue; }   // skip whole segment

        File f = LittleFS.open(_segPath(segs[s]), "r");
        if (!f) { globalIdx += recs; continue; }
        HolterSegHeader hdr;
        if (f.readBytes((char*)&hdr, sizeof(hdr)) != sizeof(hdr) ||
            memcmp(hdr.magic, MAGIC, 4) != 0) { f.close(); globalIdx += recs; continue; }

        long localStart = offset - globalIdx;
        if (localStart < 0) localStart = 0;

        uint16_t prev[ADC_MAX_SLOTS] = {0};
        uint32_t z;
        for (long k = 0; k < recs; k++) {
            // decode this record's channels (maintaining the delta chain)
            bool ok = true;
            for (int i = 0; i < hdr.channel_count; i++) {
                if (!getVarint(f, z)) { ok = false; break; }
                prev[i] = (uint16_t)((int32_t)prev[i] + unzigzag(z));
            }
            if (!ok) break;
            if (k < localStart) continue;          // skip until offset, but keep prev[] current

            HolterRow row{};
            row.count     = hdr.channel_count;
            row.millis_ms = hdr.start_millis + (uint32_t)(k * 1000 / hdr.log_rate_hz);
            row.unix_sec  = hdr.start_unix ? hdr.start_unix + (uint32_t)(k / hdr.log_rate_hz) : 0;
            for (int i = 0; i < ADC_MAX_SLOTS; i++) {
                row.gpio[i] = (i < hdr.channel_count) ? hdr.gpio[i] : 0;
                row.rms[i]  = (i < hdr.channel_count) ? prev[i] / 10000.0f : 0.0f;
            }
            bool keepGoing = fn(row);
            visited++;
            if (!keepGoing || visited >= maxRows) { f.close(); return visited; }
        }
        f.close();
        globalIdx += recs;
    }
    return visited;
}
