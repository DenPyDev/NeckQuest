"""EMG feature extraction for NeckQuest, left upper trapezius (single channel).
7-feature vector (RMS, MAV, WL, ZC, SSC, MDF, MNF), 200ms/50%-overlap windows.
"""
import numpy as np
from scipy import signal as sp

FS = 500  # ESP32 sample rate (Hz)

_LOW, _HIGH = 20.0, min(240.0, FS * 0.45)
_SOS = sp.butter(4, [_LOW, _HIGH], btype='band', fs=FS, output='sos')
_ZI0 = sp.sosfilt_zi(_SOS)  # shape (stages, 2)

# 50 Hz notch: narrow (Q=30) to leave nearby EMG frequencies intact
_NOTCH_B, _NOTCH_A = sp.iirnotch(50.0, 30.0, FS)
_NOTCH_ZI0 = sp.lfilter_zi(_NOTCH_B, _NOTCH_A)


def causal_filter(samples: np.ndarray, zi=None):
    """Causal streaming filter: notch 50 Hz then bandpass.

    zi is a tuple (zi_notch, zi_bp) or None.
    Returns (filtered_array, new_zi).
    """
    arr = np.asarray(samples, dtype=float)
    if zi is None:
        dc = float(arr[0]) if len(arr) else 0.0
        zi_notch = _NOTCH_ZI0 * dc
        zi_bp    = _ZI0      * dc
    else:
        zi_notch, zi_bp = zi

    arr, zi_notch = sp.lfilter(_NOTCH_B, _NOTCH_A, arr, zi=zi_notch)
    arr, zi_bp    = sp.sosfilt(_SOS, arr, zi=zi_bp)
    return arr, (zi_notch, zi_bp)


def batch_filter(samples: np.ndarray) -> np.ndarray:
    """Zero-phase filter for training data: DC removal + notch 50 Hz + bandpass.

    Does NOT normalise amplitude; the sklearn Pipeline's StandardScaler
    normalises features consistently between training and live inference.
    """
    x = np.asarray(samples, dtype=float)

    # Remove DC with median (robust against muscle-burst spikes)
    x = x - np.median(x)

    # 50 Hz mains notch, must come before bandpass to avoid passband ripple
    x = sp.filtfilt(_NOTCH_B, _NOTCH_A, x)
    x = sp.sosfiltfilt(_SOS, x)

    return x


def extract_features(window: np.ndarray) -> np.ndarray:
    """Return 7-D feature vector: RMS, MAV, WL, ZC, SSC, MDF, MNF."""
    rms = float(np.sqrt(np.mean(window ** 2)))
    mav = float(np.mean(np.abs(window)))
    wl  = float(np.sum(np.abs(np.diff(window))))
    zc  = float(np.sum(np.diff(np.sign(window)) != 0))
    ssc = float(np.sum(np.diff(np.sign(np.diff(window))) != 0))

    freqs = np.fft.rfftfreq(256, d=1.0 / FS)
    psd   = np.abs(np.fft.rfft(window, n=256)) ** 2
    total = psd.sum()
    if total > 1e-12:
        mdf = float(freqs[np.searchsorted(np.cumsum(psd), total / 2)])
        mnf = float(np.dot(freqs, psd) / total)
    else:
        mdf = mnf = 0.0

    return np.array([rms, mav, wl, zc, ssc, mdf, mnf])


def make_windows(signal: np.ndarray, labels: np.ndarray):
    """Slide 200ms window with 50% overlap. Only keep pure-label windows.

    Skips windows where ANY label differs from the first, catching both
    transition labels and phase-boundary contamination.
    Returns (X: shape [N,7], y: shape [N]).
    """
    VALID = {'relax', 'contract'}
    win = int(FS * 0.2)   # 100 samples @ 500 Hz
    hop = int(FS * 0.1)   # 50 samples
    X, y = [], []
    for start in range(0, len(signal) - win + 1, hop):
        seg_y = labels[start:start + win]
        lbl   = seg_y[0]
        if lbl in VALID and (seg_y == lbl).all():
            X.append(extract_features(signal[start:start + win]))
            y.append(lbl)
    return (np.array(X), np.array(y)) if X else (np.empty((0, 7)), np.array([]))
