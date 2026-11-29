"""Stage 1: Index. Measure the video once and keep the measurements, so later stages are arithmetic.

Phase 1 builds lanes from what the pipeline already measured (the action curves and audio profile),
plus ``reaction`` and ``speech`` from the transcript, ``heat`` from YouTube's Most Replayed data and
``excite`` (the combined excitement curve). It decodes nothing, so it also runs in rules mode.
"""

from __future__ import annotations

import hashlib
import json
import time

import numpy as np

from ..analysis import action as act
from ..transcription.types import Transcript
from .store import STEP, SignalStore

INDEX_VERSION = 1
LANE_VERSIONS = {"reaction": 1, "speech": 1, "heat": 1, "excite": 1}
LANE_FAMILY = {
    "loud": "audio", "flux": "audio", "voice": "audio", "rms": "audio", "laugh": "audio", "shout": "audio",
    "gunfire": "audio", "applause": "audio", "music": "audio",
    "motion": "visual", "cuts": "visual", "hud": "visual",
    "reaction": "text", "speech": "text",
    "heat": "audience", "chat": "audience",
}


def sentences_hash(sentences) -> str:
    h = hashlib.sha1()
    for s in sentences:
        h.update(f"{s.i0}:{s.i1}:{s.start:.3f}:{s.end:.3f}|".encode())
    return h.hexdigest()[:16]


def speech_lane(t: Transcript | None, n: int) -> np.ndarray:
    """Words per second on the grid; 0 where nobody speaks."""
    out = np.zeros(n, np.float32)
    if t is None:
        return out
    for w in t.words:
        k = int(((w.s + w.e) / 2) / STEP)
        if 0 <= k < n:
            out[k] += 1.0 / STEP
    return out


def heat_lane(heat: list[dict] | None, n: int) -> np.ndarray | None:
    if not heat:
        return None
    out = np.zeros(n, np.float32)
    for h in heat:
        a, b = int(h["start"] / STEP), int(np.ceil(h["end"] / STEP))
        out[max(0, a) : min(n, b)] = float(h["value"])
    return out


def build_index(store: SignalStore, transcript: Transcript | None, *, duration: float, curves: act.ActionCurves | None = None, heat: list[dict] | None = None, weights: dict[str, float] | None = None) -> dict:
    """Fill the store's lanes (only those missing or out of date). Returns the ``projects.extra.index`` record."""
    n = max(int(duration / STEP) + 1, store.n(), curves.n() if curves is not None else 0)
    if curves is not None:
        fresh = {k: getattr(curves, k) for k in ("loud", "flux", "voice", "motion", "cuts", "hud", "mx", "conc") if getattr(curves, k).size and not store.has(k)}
        if fresh:
            store.put_many(fresh, 1)
    if not store.has("reaction", LANE_VERSIONS["reaction"]):
        store.put("reaction", act.reaction_curve(transcript, n), LANE_VERSIONS["reaction"])
    if not store.has("speech", LANE_VERSIONS["speech"]):
        store.put("speech", speech_lane(transcript, n), LANE_VERSIONS["speech"])
    hl = heat_lane(heat, n)
    if hl is not None and not store.has("heat", LANE_VERSIONS["heat"]):
        store.put("heat", hl, LANE_VERSIONS["heat"])
    if not store.has("excite", LANE_VERSIONS["excite"]) and curves is not None and curves.n():
        w = weights or act.ActionWeights().normalised()
        store.put("excite", act.excitement(curves, transcript, w, duration=duration).total, LANE_VERSIONS["excite"])
    from ..analysis.segmentation import normalise_sentences

    sents = normalise_sentences(transcript) if transcript is not None else []
    return {
        "version": INDEX_VERSION,
        "lanes": sorted(store.lanes()),
        "tags": 0,
        "embeddings": False,
        "chat": store.has("chat"),
        "sentences_hash": sentences_hash(sents),
        "built_at": time.time(),
    }


def curves_from_store(store: SignalStore) -> act.ActionCurves:
    """The action curves back out of the store (used when the old JSON caches are gone)."""
    def g(k: str) -> np.ndarray:
        a = store.get(k)
        return a if a is not None else np.zeros(0, np.float32)

    return act.ActionCurves(STEP, g("loud"), g("flux"), g("voice"), g("motion"), g("cuts"), g("hud"), g("mx"), g("conc"))


def index_json(rec: dict) -> str:
    return json.dumps(rec)
