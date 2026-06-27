"""Unit tests for the offline EMG feature pipeline (server/emg.py).

These run without a device or a server, pure numpy/scipy.
"""
import numpy as np
import pytest

import emg


def test_constants():
    """Sample rate and band match the firmware contract (500 Hz, 20-240 Hz)."""
    assert emg.FS == 500
    assert emg._LOW == 20.0
    assert emg._HIGH == pytest.approx(min(240.0, 500 * 0.45))


# ── extract_features ───────────────────────────────────────────────────────────

def test_extract_features_shape_and_finite():
    """A 7-D feature vector with all-finite entries comes back for any window."""
    rng = np.random.default_rng(0)
    win = rng.normal(0, 30, 100)
    f = emg.extract_features(win)
    assert f.shape == (7,)
    assert np.all(np.isfinite(f))

def test_extract_features_zero_window():
    """An all-zero window yields zero RMS/MAV/WL and zero spectral features."""
    f = emg.extract_features(np.zeros(100))
    rms, mav, wl, zc, ssc, mdf, mnf = f
    assert rms == 0.0
    assert mav == 0.0
    assert wl == 0.0
    assert mdf == 0.0   # total power below threshold → spectral features = 0
    assert mnf == 0.0

def test_rms_scales_with_amplitude():
    """RMS of a 2× larger signal is ~2× larger."""
    base = np.sin(np.linspace(0, 8 * np.pi, 100))
    r1 = emg.extract_features(base)[0]
    r2 = emg.extract_features(2 * base)[0]
    assert r2 == pytest.approx(2 * r1, rel=1e-6)

def test_mean_frequency_tracks_input_tone():
    """A pure tone produces a mean frequency near that tone."""
    f0 = 80.0
    t = np.arange(256) / emg.FS
    tone = np.sin(2 * np.pi * f0 * t)
    mnf = emg.extract_features(tone)[6]
    assert abs(mnf - f0) < 15.0, f"MNF={mnf} far from input tone {f0} Hz"


# ── filters ─────────────────────────────────────────────────────────────────────

def test_batch_filter_removes_dc():
    """A DC offset is removed by the 20-240 Hz bandpass (zero-phase)."""
    x = np.full(1000, 100.0)
    y = emg.batch_filter(x)
    # ignore filter edge transients
    assert np.abs(y[100:-100]).max() < 1.0

def test_batch_filter_passes_inband_tone():
    """A 100 Hz tone survives the bandpass with most of its amplitude."""
    t = np.arange(1000) / emg.FS
    x = np.sin(2 * np.pi * 100 * t)
    y = emg.batch_filter(x)
    assert y[100:-100].std() > 0.5 * x.std()

def test_batch_filter_attenuates_out_of_band_tone():
    """A 5 Hz tone (below the 20 Hz cutoff) is strongly attenuated."""
    t = np.arange(2000) / emg.FS
    x = np.sin(2 * np.pi * 5 * t)
    y = emg.batch_filter(x)
    assert y[200:-200].std() < 0.3 * x.std()

def test_causal_filter_preserves_length_and_state():
    """Causal filtering returns same-length output and a reusable zi state."""
    x1 = np.random.default_rng(1).normal(0, 10, 50)
    y1, zi1 = emg.causal_filter(x1)
    assert len(y1) == len(x1)
    assert zi1 is not None
    # Feeding the next chunk with the returned state must not raise.
    x2 = np.random.default_rng(2).normal(0, 10, 50)
    y2, zi2 = emg.causal_filter(x2, zi1)
    assert len(y2) == len(x2)


# ── make_windows ─────────────────────────────────────────────────────────────────

def test_make_windows_pure_labels_only():
    """Only windows whose labels are entirely 'relax' or 'contract' are kept."""
    n = 1000
    sig = np.random.default_rng(3).normal(0, 20, n)
    labels = np.array(['relax'] * 500 + ['contract'] * 500)
    X, y = emg.make_windows(sig, labels)
    assert X.shape[1] == 7
    assert len(X) == len(y)
    assert set(np.unique(y)).issubset({'relax', 'contract'})
    # Mixed windows straddling the 500-sample boundary are discarded, so the
    # count is below the naive total of (n - win)/hop + 1.
    naive = (n - 100) // 50 + 1
    assert len(X) < naive

def test_make_windows_ignores_unknown_labels():
    """Windows labelled with anything outside the valid set are dropped."""
    sig = np.random.default_rng(4).normal(0, 20, 600)
    labels = np.array(['rest'] * 600)   # not in {'relax','contract'}
    X, y = emg.make_windows(sig, labels)
    assert len(X) == 0
    assert X.shape == (0, 7)
