"""Single-channel EMG classifier for NeckQuest classify screen.
Left upper trapezius (GPIO10). StandardScaler + RBF-kernel SVC, debounce in sample-space.
"""
import pickle
import re
from collections import deque
from datetime import datetime
from pathlib import Path

import numpy as np
from sklearn.model_selection import StratifiedKFold, cross_val_score
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.svm import SVC

import emg

MODEL_PATH   = Path(__file__).parent / 'classify_model.pkl'
MODELS_DIR   = Path(__file__).parent / 'saved_models'
DATASETS_DIR = Path(__file__).parent / 'datasets'

def _safe_name(name: str) -> str:
    return re.sub(r'[^a-zA-Z0-9_-]', '_', name.strip())[:40] or 'model'

_WIN = 100    # 200 ms window at 500 Hz
_HOP = 50     # 100 ms hop (50% overlap)
_DEB = 100    # ~200 ms debounce in sample-space


class _Channel:
    """Per-channel causal filter + windowed SVC classifier with hysteresis.

    No amplitude normalisation here: the sklearn Pipeline's StandardScaler
    was fitted on the same filtered (but not normalised) signal used in training,
    so it applies exactly the same feature scaling at inference time.
    """

    def __init__(self):
        self._buf      = deque(maxlen=_WIN)
        self._zi       = None
        self._pipe     = None
        self._label    = '?'
        self._pend     = '?'
        self._pend_at  = 0
        self._n        = 0
        self._last_hop = 0

    def push(self, samples):
        if not len(samples):
            return
        arr = np.asarray(samples, dtype=float)

        arr, self._zi = emg.causal_filter(arr, self._zi)  # removes DC by design

        self._buf.extend(arr.tolist())
        self._n += len(arr)

        if self._pipe and len(self._buf) == _WIN and self._n - self._last_hop >= _HOP:
            self._last_hop = self._n
            self._step()

    def _step(self):
        feat = emg.extract_features(np.array(self._buf)).reshape(1, -1)
        pred = self._pipe.predict(feat)[0]
        if pred != self._pend:
            self._pend    = pred
            self._pend_at = self._n
        elif self._n - self._pend_at >= _DEB:
            self._label   = pred

    def load(self, pipe):
        self._pipe  = pipe
        self._label = '?'
        self._pend  = '?'
        self._zi    = None  # reset filter state so new session starts clean

    @property
    def label(self):
        return self._label if self._pipe else '?'

    @property
    def has_model(self):
        return self._pipe is not None


class ClassifyEngine:
    """Single-channel classify engine: calibration recording + SVM training + live inference."""

    def __init__(self):
        self._ch                = [_Channel()]
        self._cal               = False
        self._clbl              = 'relax'
        self._cdata             = [[]]
        self._clbls             = []
        self._info              = None
        self._gpio              = 0
        self._last_dataset_name = None
        self._load()

    # ── live sample ingestion ────────────────────────────────────────────────

    def push(self, ch0: list, gpios: list = None):
        """Push new samples from /live. gpios=[gpio_ch0]."""
        if gpios and len(gpios) >= 1:
            self._gpio = int(gpios[0])
        self._ch[0].push(ch0)
        if self._cal:
            self._cdata[0].extend(ch0)
            self._clbls.extend([self._clbl] * len(ch0))

    # ── calibration state machine ────────────────────────────────────────────

    def cal_start(self):
        self._cal   = True
        self._cdata = [[]]
        self._clbls = []
        self._clbl  = 'relax'

    def cal_label(self, label_L: str, **_):
        """Set recording label for the left trapezius channel."""
        self._clbl = label_L

    def cal_stop(self) -> tuple:
        """End calibration. Immediately saves raw dataset. Returns (dataset_name, sample_count)."""
        self._cal = False
        name, count = self._save_dataset()
        self._last_dataset_name = name
        return name, count

    # ── training ─────────────────────────────────────────────────────────────

    def train(self, save_model: bool = True) -> dict:
        """Fit model on current cal buffer. Updates the last saved dataset with result.

        save_model=False trains only to assess signal quality (used by the Holter
        start-of-recording calibration); the classifier is not persisted to disk.
        """
        result = self._fit(save_model=save_model)
        if self._last_dataset_name:
            self._update_dataset_result(self._last_dataset_name, result)
            self._last_dataset_name = None
        return result

    def _fit(self, save_model: bool = True) -> dict:
        """Core SVM fitting on current self._cdata / self._clbls."""
        raw = np.array(self._cdata[0], dtype=float)
        lbl = np.array(self._clbls[:len(raw)])
        sig = emg.batch_filter(raw)
        X, y = emg.make_windows(sig, lbl)
        classes = np.unique(y)
        results = {}
        new_pipe = None
        if len(X) < 4 or len(classes) < 2:
            results['L'] = {'ok': False, 'error': 'not enough labelled windows'}
        else:
            pipe = Pipeline([('sc', StandardScaler()), ('svm', SVC(kernel='rbf', C=10, probability=False))])
            min_cls = int(min((y == c).sum() for c in classes))
            cv = StratifiedKFold(n_splits=min(5, min_cls), shuffle=True, random_state=42)
            acc = float(cross_val_score(pipe, X, y, cv=cv).mean())
            pipe.fit(X, y)
            new_pipe = pipe

            # Signal-quality ratio: uses the SAME bandpassed features the
            # classifier sees, so it reflects class separability for the model.
            f_relax = float(X[y == 'relax',    0].mean()) if (y == 'relax').any()    else 0.0
            f_contr = float(X[y == 'contract', 0].mean()) if (y == 'contract').any() else 0.0
            rms_ratio = round(max(f_contr, f_relax) / max(min(f_contr, f_relax), 1e-9), 2)

            if rms_ratio >= 3.5 or (rms_ratio >= 2.0 and acc >= 0.85):
                quality = 'good'
            elif rms_ratio >= 1.5 or acc >= 0.75:
                quality = 'ok'
            else:
                quality = 'bad'

            # Threshold for Holter post-classification. The firmware logs RMS of the
            # UNFILTERED, centred ±1 waveform (firmware emg.cpp), and holter.html
            # compares those stored RMS values against this threshold. It must
            # therefore be on the unfiltered scale: recompute the per-class RMS from
            # unfiltered windows, NOT from the bandpassed features above.
            Xr, yr = emg.make_windows(raw, lbl)
            rms_r = float(Xr[yr == 'relax',    0].mean()) if (yr == 'relax').any()    else 0.0
            rms_c = float(Xr[yr == 'contract', 0].mean()) if (yr == 'contract').any() else 0.0
            rms_threshold = round((rms_r + rms_c) / 2, 6)

            results['L'] = {
                'ok': True, 'acc': round(acc, 3), 'windows': len(X),
                'rms_ratio': rms_ratio, 'quality': quality,
                'rms_relax': round(rms_r, 6),
                'rms_contract': round(rms_c, 6),
                'rms_threshold': rms_threshold,
            }
        if new_pipe:
            self._ch[0].load(new_pipe)
        self._info = results
        if save_model:
            self._save([self._ch[0]._pipe])
        return results

    def train_from_dataset(self, name: str) -> dict:
        """Re-train on a saved raw dataset without hardware."""
        path = DATASETS_DIR / f'{_safe_name(name)}.pkl'
        if not path.exists():
            raise FileNotFoundError(name)
        with open(path, 'rb') as f:
            d = pickle.load(f)
        orig_data, orig_lbls = self._cdata, self._clbls
        self._cdata = [d.get('samples_L', [])]
        self._clbls = d.get('labels', [])
        try:
            result = self._fit()
            self._update_dataset_result(name, result)
            return result
        finally:
            self._cdata, self._clbls = orig_data, orig_lbls

    # ── reset ────────────────────────────────────────────────────────────────

    def reset(self):
        self._ch[0].load(None)
        self._info = None
        if MODEL_PATH.exists():
            MODEL_PATH.unlink()

    # ── state query ──────────────────────────────────────────────────────────

    def state(self) -> dict:
        return {
            'label_L':     self._ch[0].label,
            'has_model':   self._ch[0].has_model,
            'gpio_L':      self._gpio,
            'cal_active':  self._cal,
            'cal_label':   self._clbl,
            'cal_label_L': self._clbl,
            'cal_samples': len(self._clbls),
            'model_info':  self._info,
        }

    # ── named model persistence ───────────────────────────────────────────────

    def save_as(self, name: str):
        """Save current trained model to saved_models/<name>.pkl."""
        MODELS_DIR.mkdir(exist_ok=True)
        pipes = [self._ch[0]._pipe]
        if not any(pipes):
            raise ValueError('No trained model to save')
        path = MODELS_DIR / f'{_safe_name(name)}.pkl'
        with open(path, 'wb') as f:
            pickle.dump({'pipes': pipes, 'info': self._info}, f)
        return path.stem

    def load_named(self, name: str):
        """Load a named model from saved_models/."""
        path = MODELS_DIR / f'{_safe_name(name)}.pkl'
        if not path.exists():
            raise FileNotFoundError(name)
        with open(path, 'rb') as f:
            d = pickle.load(f)
        pipes = d.get('pipes', [])
        if pipes and pipes[0]:
            self._ch[0].load(pipes[0])
        self._info = d.get('info')
        self._save([self._ch[0]._pipe])  # sync active model

    def list_models(self) -> list:
        if not MODELS_DIR.exists():
            return []
        return sorted(p.stem for p in MODELS_DIR.glob('*.pkl'))

    # ── dataset persistence ───────────────────────────────────────────────────

    def _save_dataset(self) -> tuple:
        """Save raw calibration data immediately at cal_stop. Returns (name, sample_count)."""
        if not self._cdata[0]:
            return None, 0
        DATASETS_DIR.mkdir(exist_ok=True)
        ts_iso  = datetime.now().isoformat(timespec='seconds')
        ts_safe = datetime.now().strftime('%Y-%m-%dT%H-%M-%S')
        name    = f'session_{ts_safe}'
        path    = DATASETS_DIR / f'{name}.pkl'
        with open(path, 'wb') as f:
            pickle.dump({
                'ts':        ts_iso,
                'name':      name,
                'samples_L': list(self._cdata[0]),
                'labels':    list(self._clbls),
                'gpio_L':    self._gpio,
                'result':    None,   # filled in after _fit()
            }, f)
        return name, len(self._cdata[0])

    def _update_dataset_result(self, name: str, result: dict):
        """Write training result back into the saved dataset file."""
        path = DATASETS_DIR / f'{_safe_name(name)}.pkl'
        if not path.exists():
            return
        try:
            with open(path, 'rb') as f:
                d = pickle.load(f)
            d['result'] = result
            with open(path, 'wb') as f:
                pickle.dump(d, f)
        except Exception:
            pass

    def delete_dataset(self, name: str) -> bool:
        """Delete a saved calibration dataset. Returns True if a file was removed.

        Used by the Holter flow to discard a calibration that failed signal-quality
        checks (or was cancelled) so it cannot pollute later timeline builds.
        """
        path = DATASETS_DIR / f'{_safe_name(name)}.pkl'
        if path.exists():
            path.unlink()
            if self._last_dataset_name == name:
                self._last_dataset_name = None
            return True
        return False

    def list_datasets(self) -> list:
        """Return metadata for all saved datasets, newest first."""
        if not DATASETS_DIR.exists():
            return []
        out = []
        for p in sorted(DATASETS_DIR.glob('*.pkl'), reverse=True):
            try:
                with open(p, 'rb') as f:
                    d = pickle.load(f)
                out.append({
                    'name':    p.stem,
                    'ts':      d.get('ts', ''),
                    'samples': len(d.get('samples_L', [])),
                    'result':  d.get('result'),
                })
            except Exception:
                pass
        return out

    # ── persistence ──────────────────────────────────────────────────────────

    def _save(self, pipes):
        with open(MODEL_PATH, 'wb') as f:
            pickle.dump({'pipes': pipes, 'info': self._info}, f)

    def _load(self):
        if not MODEL_PATH.exists():
            return
        try:
            with open(MODEL_PATH, 'rb') as f:
                d = pickle.load(f)
            pipes = d.get('pipes', [])
            if pipes and pipes[0]:
                self._ch[0].load(pipes[0])
            self._info = d.get('info')
        except Exception:
            pass
