#include "emg.h"
#include <math.h>
#include <string.h>

// Generic ADC slot processing. The GPIO is selected in neckquest_s3.ino;
// this class only converts raw ADC samples into centred waveform + rolling RMS.

EMGChannel::EMGChannel(float sample_rate) : _fs(sample_rate) {}

void EMGChannel::reset() {
    memset(_sq_buf, 0, sizeof(_sq_buf));
    _sq_head = 0;
    _sq_sum = 0.0;
    _rms = 0.0f;
    _filtered = 0.0f;
}

float EMGChannel::push(int raw) {
    // Centre at ADC midpoint so both channels share the same zero reference
    float x = (float)raw - ADC_MIDPOINT;

    // Oscilloscope display: centred, normalised to ±1
    _filtered = x / (ADC_MAX * 0.5f);

    float rect = fabsf(x);

    double old_sq = _sq_buf[_sq_head];
    double new_sq = (double)rect * rect;
    _sq_buf[_sq_head] = (float)new_sq;
    _sq_head = (_sq_head + 1) % RMS_WINDOW_N;
    _sq_sum += new_sq - old_sq;
    if (_sq_sum < 0.0) _sq_sum = 0.0;

    // Normalise to 0–1 relative to half ADC range
    _rms = sqrtf((float)(_sq_sum / RMS_WINDOW_N)) / (ADC_MAX * 0.5f);

    return _filtered;
}
