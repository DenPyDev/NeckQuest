"""Integration tests for the offline single-channel classify engine (server/ml.py).

The engine persists models to disk, so every test redirects MODEL_PATH and
MODELS_DIR into a tmp dir to avoid clobbering a real trained model.
"""
import numpy as np
import pytest

import ml


@pytest.fixture
def engine(tmp_path, monkeypatch):
    """A fresh ClassifyEngine whose persistence is isolated to tmp_path.

    All three persistence roots are redirected, including DATASETS_DIR, so
    cal_stop() does not write stray session_*.pkl files into the real
    server/datasets/ directory during the test run.
    """
    monkeypatch.setattr(ml, 'MODEL_PATH', tmp_path / 'classify_model.pkl')
    monkeypatch.setattr(ml, 'MODELS_DIR', tmp_path / 'saved_models')
    monkeypatch.setattr(ml, 'DATASETS_DIR', tmp_path / 'datasets')
    return ml.ClassifyEngine()


def _signal(rng, n, std):
    """Synthetic EMG-like noise; amplitude (std) separates relax from contract."""
    return rng.normal(0, std, n).tolist()


def _calibrate_and_train(engine, seed=0):
    """Feed clearly separable relax/contract data on the single channel and train."""
    rng = np.random.default_rng(seed)
    engine.cal_start()
    engine.cal_label('relax')
    engine.push(_signal(rng, 2000, 4.0), gpios=[8])
    engine.cal_label('contract')
    engine.push(_signal(rng, 2000, 60.0), gpios=[8])
    engine.cal_stop()
    return engine.train()


# ── fresh state ──────────────────────────────────────────────────────────────

def test_fresh_engine_has_no_model(engine):
    s = engine.state()
    assert s['has_model'] is False
    assert s['label_L'] == '?'
    assert s['cal_active'] is False

def test_gpio_recorded_from_push(engine):
    """push() records the GPIO so the UI can label the channel."""
    engine.push([0.0], gpios=[8])
    s = engine.state()
    assert s['gpio_L'] == 8


# ── calibration + training ────────────────────────────────────────────────────

def test_calibration_collects_samples(engine):
    rng = np.random.default_rng(1)
    engine.cal_start()
    assert engine.state()['cal_active'] is True
    engine.cal_label('relax')
    engine.push(_signal(rng, 500, 5.0))
    assert engine.state()['cal_samples'] == 500
    engine.cal_stop()
    assert engine.state()['cal_active'] is False

def test_train_succeeds_on_separable_data(engine):
    res = _calibrate_and_train(engine)
    assert res['L']['ok'] is True, res['L']
    # Amplitude-separated classes should be near-perfectly separable.
    assert res['L']['acc'] >= 0.9
    assert engine.state()['has_model'] is True

def test_rms_threshold_is_on_unfiltered_firmware_scale(engine):
    """rms_threshold must match the firmware's UNFILTERED RMS scale.

    holter.html compares stored Holter RMS (firmware emg.cpp: RMS of the
    unfiltered ±1 waveform, baseline included) against rms_threshold. A DC
    baseline present in both classes survives in the firmware RMS, so the
    threshold must reflect it. The old (buggy) code derived the threshold from
    bandpassed features, which strip the baseline → threshold far too low.
    """
    rng = np.random.default_rng(11)
    OFFSET = 0.30   # DC baseline on the ±1 device waveform
    engine.cal_start()
    engine.cal_label('relax')
    engine.push((rng.normal(0, 0.02, 4000) + OFFSET).tolist(), gpios=[10])
    engine.cal_label('contract')
    engine.push((rng.normal(0, 0.20, 4000) + OFFSET).tolist(), gpios=[10])
    engine.cal_stop()
    res = engine.train()['L']
    assert res['ok'] is True, res
    # Threshold sits between the two class RMS values…
    assert res['rms_relax'] < res['rms_threshold'] < res['rms_contract']
    # …and on the unfiltered scale it reflects the ~0.30 baseline. A bandpassed
    # threshold would be ≈0.02 (baseline stripped); this guards the regression.
    assert res['rms_relax'] > 0.2, res


def test_train_from_dataset_activates_and_persists(engine, tmp_path):
    """Re-training from a saved dataset replaces AND persists the active model.

    This is intentional (the UI warns 'This replaces the current model'); the
    test locks that contract so it can't silently change.
    """
    _calibrate_and_train(engine)
    name = engine.list_datasets()[0]['name']
    engine.reset()
    assert engine.state()['has_model'] is False
    res = engine.train_from_dataset(name)
    assert res['L']['ok'] is True, res
    assert engine.state()['has_model'] is True
    assert (tmp_path / 'classify_model.pkl').exists()


def test_train_fails_without_two_classes(engine):
    """Training with only one label produces ok:False (needs 2 classes)."""
    rng = np.random.default_rng(2)
    engine.cal_start()
    engine.cal_label('relax')
    engine.push(_signal(rng, 2000, 5.0))
    engine.cal_stop()
    res = engine.train()
    assert res['L']['ok'] is False


# ── live inference ──────────────────────────────────────────────────────────────

def test_live_label_latches_after_debounce(engine):
    """After training, sustained contract input latches the 'contract' label."""
    _calibrate_and_train(engine)
    rng = np.random.default_rng(7)
    # Push many small chunks so several windows step through the debounce timer.
    for _ in range(60):
        chunk = _signal(rng, 50, 60.0)
        engine.push(chunk, gpios=[8])
    s = engine.state()
    assert s['label_L'] == 'contract', s


# ── persistence ─────────────────────────────────────────────────────────────────

def test_model_persists_across_instances(engine, tmp_path, monkeypatch):
    """A trained model written to MODEL_PATH is reloaded by a new engine."""
    _calibrate_and_train(engine)
    assert (tmp_path / 'classify_model.pkl').exists()
    # New engine pointed at the same paths must pick the model back up.
    monkeypatch.setattr(ml, 'MODEL_PATH', tmp_path / 'classify_model.pkl')
    monkeypatch.setattr(ml, 'MODELS_DIR', tmp_path / 'saved_models')
    reloaded = ml.ClassifyEngine()
    assert reloaded.state()['has_model'] is True

def test_save_as_and_load_named_roundtrip(engine):
    _calibrate_and_train(engine)
    name = engine.save_as('my test model!')   # sanitised to a safe filename
    assert name in engine.list_models()
    engine.reset()
    assert engine.state()['has_model'] is False
    engine.load_named(name)
    assert engine.state()['has_model'] is True

def test_save_as_without_model_raises(engine):
    with pytest.raises(ValueError):
        engine.save_as('nope')

def test_load_named_missing_raises(engine):
    with pytest.raises(FileNotFoundError):
        engine.load_named('does_not_exist')

def test_reset_clears_model_and_file(engine, tmp_path):
    _calibrate_and_train(engine)
    assert (tmp_path / 'classify_model.pkl').exists()
    engine.reset()
    assert engine.state()['has_model'] is False
    assert not (tmp_path / 'classify_model.pkl').exists()
