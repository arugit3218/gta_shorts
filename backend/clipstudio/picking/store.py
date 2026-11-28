"""Stage 1 storage: measurement lanes on one 0.5 s grid, saved once per source (keyed by fingerprint).

``signals_{fp}.npz`` holds every lane as float16; ``signals_{fp}.json`` records each lane's detector
version, length and step. Bumping a detector's version makes ``has(lane, version)`` false, so only that
lane is recomputed. On first use the three older JSON caches (audio profile, action audio, action video)
are imported instead of being recomputed; they stay in place, so rules mode is unaffected.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)

STEP = 0.5
IMPORT_VERSION = 1  # lanes imported from the old caches


class SignalStore:
    def __init__(self, cache_dir: Path, fp: str, step: float = STEP):
        self.dir = Path(cache_dir)
        self.fp = fp
        self.step = step
        self.npz = self.dir / f"signals_{fp}.npz"
        self.meta_path = self.dir / f"signals_{fp}.json"
        self._arrays: dict[str, np.ndarray] = {}
        self._meta: dict[str, dict] = {}
        self._load()
        if not self._meta:
            self._import_old_caches()

    # ---- read ------------------------------------------------------------------------
    def _load(self) -> None:
        if self.meta_path.exists() and self.npz.exists():
            try:
                self._meta = json.loads(self.meta_path.read_text())
                with np.load(self.npz) as z:
                    self._arrays = {k: z[k] for k in z.files if k in self._meta}
                self._meta = {k: v for k, v in self._meta.items() if k in self._arrays}
            except Exception:
                log.warning("Signal store %s unreadable; rebuilding", self.npz.name)
                self._arrays, self._meta = {}, {}

    def has(self, lane: str, version: int | None = None) -> bool:
        m = self._meta.get(lane)
        return m is not None and (version is None or m.get("v") == version)

    def get(self, lane: str) -> np.ndarray | None:
        a = self._arrays.get(lane)
        return None if a is None else a.astype(np.float32)

    def lanes(self) -> dict[str, dict]:
        return {k: dict(v) for k, v in self._meta.items()}

    def n(self) -> int:
        return max((v["n"] for v in self._meta.values()), default=0)

    def _ix(self, t0: float, t1: float, n: int) -> tuple[int, int]:
        a = max(0, min(n, int(t0 / self.step)))
        b = max(a + 1, min(n, int(np.ceil(t1 / self.step))))
        return a, min(b, n)

    def window(self, lane: str, t0: float, t1: float) -> np.ndarray:
        a = self.get(lane)
        if a is None or a.size == 0:
            return np.zeros(0, np.float32)
        i, j = self._ix(t0, t1, a.size)
        return a[i:j]

    def peak(self, lane: str, t0: float, t1: float) -> tuple[float, float]:
        """(value, time) of the lane's highest point in [t0, t1); (0, t0) when the lane is missing."""
        a = self.get(lane)
        if a is None or a.size == 0:
            return 0.0, t0
        i, j = self._ix(t0, t1, a.size)
        if j <= i:
            return 0.0, t0
        k = int(np.argmax(a[i:j]))
        return float(a[i + k]), (i + k) * self.step

    # ---- write -----------------------------------------------------------------------
    def put(self, lane: str, arr: np.ndarray, version: int) -> None:
        self.put_many({lane: arr}, version)

    def put_many(self, lanes: dict[str, np.ndarray], version: int) -> None:
        for k, a in lanes.items():
            a = np.asarray(a, dtype=np.float32)
            self._arrays[k] = np.nan_to_num(a, nan=0.0, posinf=6e4, neginf=-6e4).clip(-6e4, 6e4).astype(np.float16)
            self._meta[k] = {"v": int(version), "n": int(a.size), "step": self.step}
        self._save()

    def drop(self, lane: str) -> None:
        self._arrays.pop(lane, None)
        self._meta.pop(lane, None)
        self._save()

    def _save(self) -> None:
        """Atomic: write to temp files, then rename (a crash leaves the previous version intact)."""
        self.dir.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=f".signals_{self.fp}.", suffix=".npz", dir=self.dir)
        os.close(fd)
        try:
            with open(tmp, "wb") as f:
                np.savez(f, **self._arrays)
            os.replace(tmp, self.npz)
        finally:
            Path(tmp).unlink(missing_ok=True)
        mtmp = self.meta_path.with_suffix(".json.tmp")
        mtmp.write_text(json.dumps(self._meta))
        os.replace(mtmp, self.meta_path)

    # ---- old caches --------------------------------------------------------------------
    def _import_old_caches(self) -> None:
        from ..analysis import action as act
        from ..analysis.audio_features import AudioProfile

        lanes: dict[str, np.ndarray] = {}
        for name in (f"action_audio_{self.fp}.json", f"action_video_{self.fp}.json"):
            c = act.load_curves(self.dir / name)
            if c is None:
                continue
            for k in ("loud", "flux", "voice", "motion", "cuts", "hud", "mx", "conc"):
                v = getattr(c, k)
                if v.size and k not in lanes:
                    lanes[k] = v
        ap = self.dir / f"audio_{self.fp}.json"
        if ap.exists():
            try:
                prof = AudioProfile.load(ap)
                if abs(prof.hop - self.step) < 1e-6 and prof.db.size:
                    lanes["rms"] = prof.db
                    lanes["apeak"] = prof.peak
            except Exception:
                pass
        if lanes:
            self.put_many(lanes, IMPORT_VERSION)
