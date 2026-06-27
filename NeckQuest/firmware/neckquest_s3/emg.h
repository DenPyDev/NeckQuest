#pragma once
#include <Arduino.h>
#include "config.h"

// One independent signal pipeline per ADC GPIO slot.
// No filters: centre → abs → rolling RMS → normalize.
// The live UI labels channels by GPIO number instead of left/right semantics.
class EMGChannel {
public:
    explicit EMGChannel(float sample_rate = SAMPLE_RATE_HZ);

    // Feed one 12-bit ADC sample (0–ADC_MAX). Returns centred, normalised sample (±1 range).
    float push(int raw);

    // Current rolling RMS over RMS_WINDOW_MS, normalised 0–1 relative to ADC half-range.
    float rms() const { return _rms; }

    // Clear rolling state after switching this slot to another GPIO.
    void reset();

    // Last centred+normalised sample for oscilloscope display (range ≈ -1…+1).
    float filtered() const { return _filtered; }

private:
    float _fs;

    // Rolling RMS buffer
    float  _sq_buf[RMS_WINDOW_N] = {};
    int    _sq_head = 0;
    double _sq_sum  = 0.0;
    float  _rms     = 0.0f;

    float _filtered = 0.0f;
};
