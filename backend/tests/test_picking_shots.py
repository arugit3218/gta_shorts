"""Shots: cut detection, the get_shots tool, shot-range picks and edits, edge frames, and the checks that
keep a compilation clip to one moment (a dropped card loses its clip; a hook can't quote the next moment)."""

import json
import subprocess

import numpy as np
import pytest

from clipstudio.media import ffmpeg as ff
from clipstudio.picking import shots as sh
from clipstudio.picking.verify import borrowed_line
from clipstudio.transcription.types import Sentence
from tests.director_setup import call, dclient, dctx, make_project  # noqa: F401


def test_find_cuts_ignores_steady_motion():
    jump = np.full(100, 0.05, np.float32)
    jump[[19, 49]] = 0.8  # two hard cuts
    jump[70:80] = 0.25  # a fast pan: high but steady, under the floor
    assert sh.find_cuts(jump) == [20, 50]


def test_find_fades_catches_a_flash_between_moments():
    a, b = np.zeros(64, np.float32), np.zeros(64, np.float32)
    a[3], b[60] = 1.0, 1.0  # two scenes with nothing in common
    white = np.zeros(64, np.float32)
    white[63] = 1.0
    hists = np.stack([a] * 40 + [white] * 6 + [b] * 40)  # a one-second flash to white, no single big jump
    for k in range(40, 46):  # blend in and out so each step is small
        w = 1 - abs(k - 43) / 4
        hists[k] = (1 - w) * (a if k < 43 else b) + w * white
    bright = np.full(86, 100.0, np.float32)
    bright[42:45] = 230
    cuts = sh.find_cuts(0.5 * np.abs(np.diff(hists, axis=0)).sum(1))
    assert cuts == [] and sh.find_fades(hists, bright, cuts) == [46]  # the first frame clearly showing the next scene
    assert sh.find_fades(hists, bright, [41]) == []  # a hard cut already there: no second one


@pytest.mark.skipif(not ff.tools_available().get("ffmpeg"), reason="needs ffmpeg")
def test_detect_finds_each_colour_change(tmp_path):
    src = tmp_path / "three.mp4"
    parts = [("red", 2), ("green", 3), ("blue", 2)]
    inputs = sum((["-f", "lavfi", "-i", f"color=c={c}:s=320x180:r=30:d={d}"] for c, d in parts), [])
    graph = "".join(f"[{i}:v]" for i in range(3)) + "concat=n=3:v=1:a=0[v]"
    subprocess.run([ff.FFMPEG, "-v", "error", *inputs, "-filter_complex", graph, "-map", "[v]", str(src)], check=True)
    shots, thumbs = sh.detect(src, 7.0)
    assert [round(s.t0, 1) for s in shots] == [0.0, 2.0, 5.0]
    assert shots[-1].t1 == pytest.approx(7.0, abs=0.15) and len(thumbs) == 3
    assert thumbs[1][..., 1].mean() > thumbs[1][..., 0].mean()  # the middle shot's thumbnail is green


def _sent(text, start, end):
    return Sentence(text=text, start=start, end=end, i0=0, i1=0)


def test_borrowed_hook_is_flagged_only_when_said_elsewhere():
    sents = [_sent("Down goes the striker in the box.", 40, 43), _sent("Hat-trick for the man with all the drinks.", 75, 78)]
    assert borrowed_line("Hat-trick for the man with all the drinks", sents, 30, 50) == 1  # quotes the next moment
    assert borrowed_line("Hat-trick for the man with all the drinks", sents, 60, 80) is None  # said inside
    assert borrowed_line("Watch this", sents, 30, 50) is None  # too generic to judge


def _fake_shots(dctx, pid, bounds):
    """A shot list for a project with no picture on disk: shots between consecutive bounds."""
    p = dctx.db.one("SELECT * FROM projects WHERE id = ?", (pid,))
    js, npz = sh._paths(dctx, p)
    shots = [{"i": i, "t0": a, "t1": b, "dark": False} for i, (a, b) in enumerate(zip(bounds[:-1], bounds[1:]))]
    js.write_text(json.dumps({"v": sh.VERSION, "source": "test", "shots": shots}))
    np.savez_compressed(npz, thumbs=np.zeros((len(shots), sh.H, sh.W, 3), np.uint8))


def test_get_shots_pick_edit_and_drop(dclient, dctx):  # noqa: F811
    make_project(dctx)
    _fake_shots(dctx, "p_test", [0.0, 6.0, 20.0, 31.5, 44.0, 52.0, 70.0])
    call(dclient, "open_video", {"video": "p_test"})
    g = call(dclient, "get_shots", {"video": "p_test"})
    assert g["data"]["shots"] == 6 and "#2 0:20 11.5s" in g["text"] and g["images"]
    r = call(dclient, "save_verdicts", {"video": "p_test", "picks": [{"shots": [1, 2], "title": "One whole moment", "hook": "Watch this", "why": "full play"}]})["data"]
    assert r["accepted"] == 1
    clip = dctx.db.one("SELECT * FROM clips WHERE project_id = 'p_test'")
    assert (clip["start"], clip["end"]) == (6.0, 31.5)  # first frame of shot 1 to last frame of shot 2
    assert clip["analysis"]["shots"] == [1, 2]
    long = call(dclient, "save_verdicts", {"video": "p_test", "picks": [{"shots": [3, 5], "title": "Too long", "hook": "x", "why": "y"}]})["data"]
    assert "outside" in long["needs_you"][0]["reason"]  # 38 s: flagged, never cut short silently
    bad = call(dclient, "save_verdicts", {"video": "p_test", "picks": [{"shots": [4, 9]}]})["data"]
    assert bad["rejected"][0]["reason"].startswith("shot range outside")
    e = call(dclient, "edit_clip", {"clip": clip["id"], "video": "p_test", "change": {"end": "#3"}})
    assert dctx.db.one("SELECT \"end\" FROM clips WHERE id = ?", (clip["id"],))["end"] == 44.0, e["text"]
    assert "Error" in call(dclient, "edit_clip", {"clip": clip["id"], "video": "p_test", "change": {"start": "#99"}})["text"]
    f = call(dclient, "get_frames", {"video": "p_test", "cards": [clip["candidate_id"]], "edges": True})
    assert "0:06-0:44" in f["text"]  # edges follow the saved clip, not the card's defaults
    d = call(dclient, "save_verdicts", {"video": "p_test", "verdicts": [{"card": clip["candidate_id"], "v": "drop", "code": "needs_context"}]})["data"]
    assert {"id": clip["candidate_id"], "what": "its clip was removed"} in d["fixed"]
    left = dctx.db.query("SELECT id FROM clips WHERE project_id = 'p_test'")
    assert clip["id"] not in {c["id"] for c in left}
