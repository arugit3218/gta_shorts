"""Stage 1 storage: round trips, windows, version bumps, atomic writes, importing the old caches."""

import json
import os

import numpy as np
import pytest

from clipstudio.analysis import action as act
from clipstudio.analysis.audio_features import AudioProfile
from clipstudio.picking.store import SignalStore
from tests.picking_fixtures import action_curves


def test_put_get_window_peak(tmp_path):
    s = SignalStore(tmp_path, "fp")
    a = np.zeros(100, np.float32)
    a[40] = 7.5
    s.put("x", a, 1)
    s2 = SignalStore(tmp_path, "fp")  # reloads from disk
    assert np.allclose(s2.get("x"), a)
    assert s2.window("x", 10.0, 25.0).size == 30
    assert s2.peak("x", 0.0, 50.0) == (7.5, 20.0)
    assert s2.peak("missing", 3.0, 4.0) == (0.0, 3.0)
    assert s2.lanes() == {"x": {"v": 1, "n": 100, "step": 0.5}}


def test_version_bump_recomputes_only_that_lane(tmp_path):
    s = SignalStore(tmp_path, "fp")
    s.put_many({"a": np.ones(10), "b": np.ones(10)}, 1)
    assert s.has("a", 1) and not s.has("a", 2)
    s.put("a", np.full(10, 2.0), 2)
    s2 = SignalStore(tmp_path, "fp")
    assert s2.has("a", 2) and s2.has("b", 1) and float(s2.get("b")[0]) == 1.0


def test_atomic_write_survives_a_crash(tmp_path, monkeypatch):
    s = SignalStore(tmp_path, "fp")
    s.put("a", np.ones(10), 1)
    boom = lambda *a, **k: (_ for _ in ()).throw(OSError("disk full"))  # noqa: E731
    monkeypatch.setattr(np, "savez", boom)
    with pytest.raises(OSError):
        s.put("b", np.ones(10), 1)
    monkeypatch.undo()
    s2 = SignalStore(tmp_path, "fp")
    assert s2.has("a") and not s2.has("b")  # the old file is intact
    assert not [f for f in os.listdir(tmp_path) if f.startswith(".signals_")]  # no temp file left


def test_imports_the_three_old_caches(tmp_path):
    c = action_curves(120.0, [(30.0, 36.0)])
    act.save_curves(act.ActionCurves(c.step, c.loud, c.flux, c.voice), tmp_path / "action_audio_fp.json")
    act.save_curves(act.ActionCurves(c.step, motion=c.motion, cuts=c.cuts, hud=c.hud, mx=c.mx, conc=c.conc), tmp_path / "action_video_fp.json")
    AudioProfile(0.5, c.loud.copy(), np.full(c.loud.size, 0.4, np.float32)).save(tmp_path / "audio_fp.json")
    s = SignalStore(tmp_path, "fp")
    old = act.load_curves(tmp_path / "action_audio_fp.json").merged(act.load_curves(tmp_path / "action_video_fp.json"))
    for k in ("loud", "flux", "voice", "motion", "cuts", "hud"):
        assert np.allclose(s.get(k), getattr(old, k), atol=0.05, rtol=2e-3), k  # float16 storage
    assert s.has("rms") and s.has("apeak")
    assert (tmp_path / "action_audio_fp.json").exists()  # old caches stay for rules mode
    assert json.loads((tmp_path / "signals_fp.json").read_text())["loud"]["v"] == 1
