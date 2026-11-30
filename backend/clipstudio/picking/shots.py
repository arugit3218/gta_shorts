"""Shots: every hard camera cut in a video, found once and cached, and contact sheets of them for Claude.

A compilation ("Epic moments in sports") strings many unrelated moments together, and one moment has
several shots of its own (the play, a replay, a crowd shot). Sentences don't say where a moment starts,
and pixels alone can't reliably tell "new angle" from "new moment"; looking at the shots can. So the app
finds the cuts exactly and Claude groups shots into moments with ``get_shots``, then picks a moment as a
shot range: the clip runs from its first shot's first frame to its last shot's last frame.

Detection decodes a small RGB stream at ``FPS`` (10/s) and marks a cut where the colour histogram and
the picture both jump far above their neighbourhood. Shot thumbnails (the middle frame) are kept from
the same pass, so a contact sheet needs no second decode.
"""

from __future__ import annotations

import io
import json
import logging
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

from ..media import ffmpeg as ff
from .structure import mmss

log = logging.getLogger(__name__)

VERSION = 4  # 2: gradual transitions (flash, dissolve) count as cuts; 3: placed where the next moment takes over
FPS = 10
W, H = 160, 90  # decoded frame and thumbnail size
MIN_SHOT = 0.15  # seconds; a flash shorter than this joins the shot before it
CUT_FLOOR = 0.3  # a cut's jump must exceed this…
CUT_RATIO = 3.0  # …and this many times the local median, plus CUT_MARGIN
CUT_MARGIN = 0.1
CUT_RADIUS = 5  # frames either side for the local comparison
FADE_SPAN = 5  # frames either side when comparing across a gradual transition (±0.5 s)…
FADE_MIN = 0.7  # …whose histogram change must exceed this…
FADE_CLEAR = 10  # …with no hard cut within this many frames (1 s), and be the biggest change that near
DARK = 18  # mean brightness (0-255) under which a shot is a black separator
SHEET_COLS, SHEET_ROWS = 8, 8
LABEL_H = 14
PER_SHEET = SHEET_COLS * SHEET_ROWS


@dataclass
class Shot:
    i: int
    t0: float
    t1: float
    dark: bool = False

    @property
    def duration(self) -> float:
        return self.t1 - self.t0


def _hist(f: np.ndarray) -> np.ndarray:
    q = f // 64
    idx = q[..., 0].astype(np.int32) * 16 + q[..., 1] * 4 + q[..., 2]
    h = np.bincount(idx.ravel(), minlength=64).astype(np.float32)
    return h / (h.sum() or 1)


def _small(f: np.ndarray) -> np.ndarray:
    """160x90 → 32x18 block means, for the picture difference."""
    return f.reshape(18, 5, 32, 5, 3).mean((1, 3))


def find_cuts(jump: np.ndarray) -> list[int]:
    """Frame indices (into the decoded stream) where a new shot starts."""
    cuts = []
    for i in range(jump.size):
        lo, hi = max(0, i - CUT_RADIUS), min(jump.size, i + CUT_RADIUS + 1)
        win = jump[lo:hi]
        if jump[i] >= win.max() and jump[i] > CUT_FLOOR and jump[i] > CUT_RATIO * float(np.median(win)) + CUT_MARGIN:
            cuts.append(i + 1)
    return cuts


def find_fades(hists: np.ndarray, bright: np.ndarray, cuts: list[int]) -> list[int]:
    """Gradual transitions (a flash to white, a dissolve) that ``find_cuts`` misses: the picture changes
    completely over a second with no single big jump. The cut goes at the flash's brightest frame, or the
    middle of the change."""
    n, r = len(hists), FADE_SPAN
    if n <= 2 * r:
        return []
    span = np.zeros(n, np.float32)
    span[r : n - r] = 0.5 * np.abs(hists[2 * r :] - hists[: n - 2 * r]).sum(1)
    hard = np.asarray(cuts, np.int64)
    out: list[int] = []
    for i in range(r, n - r):
        lo, hi = max(0, i - FADE_CLEAR), min(n, i + FADE_CLEAR + 1)
        if span[i] < FADE_MIN or span[i] < span[lo:hi].max() or (out and i - out[-1] <= FADE_CLEAR):
            continue
        if hard.size and np.abs(hard - i).min() <= FADE_CLEAR:
            continue
        out.append(_settle(hists, bright, i, r))
    return out


def _settle(hists: np.ndarray, bright: np.ndarray, i: int, r: int) -> int:
    """Where a transition around ``i`` ends: the first frame from which the picture stays much closer to
    what follows than to what came before, at its normal brightness. The earlier clip keeps the whole flash or
    fade, and the next one opens on its own picture."""
    n = len(hists)
    lo, hi = max(1, i - 2 * r), min(n - 1, i + 3 * r)  # a flash can run 1.5 s past its biggest change
    ref = min(n - 1, i + 4 * r)
    before, after = hists[max(0, i - 3 * r)], hists[ref]  # out where the transition is over
    near = np.abs(hists[lo:hi] - after).sum(1) < 0.5 * np.abs(hists[lo:hi] - before).sum(1)  # clearly the next picture, not a mid-flash blend
    for k in range(lo, hi):
        if near[k - lo :].all() and bright[k] < 1.15 * max(float(bright[ref]), 1.0):
            return k
    return i


def detect(path: Path, duration: float) -> tuple[list[Shot], list[np.ndarray]]:
    """Shots and one middle-frame thumbnail (H x W x 3 uint8) per shot."""
    cmd = [ff.FFMPEG, "-v", "error", "-i", str(path), "-an", "-vf", f"fps={FPS},scale={W}:{H}:flags=area", "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    fsz = W * H * 3
    jumps: list[float] = []
    hists: list[np.ndarray] = []
    bright: list[float] = []
    keep: dict[int, np.ndarray] = {}  # a sparse set of frames, enough to find each shot's middle later
    prev_h = prev_s = None
    n = 0
    try:
        assert proc.stdout is not None
        while True:
            raw = proc.stdout.read(fsz)
            if len(raw) < fsz:
                break
            f = np.frombuffer(raw, np.uint8).reshape(H, W, 3)
            h, s = _hist(f), _small(f.astype(np.float32))
            if prev_h is not None:
                hd = 0.5 * float(np.abs(h - prev_h).sum())
                pd = float(np.abs(s - prev_s).mean()) / 255
                jumps.append(max(hd, 2 * pd))
            bright.append(float(f.mean()))
            hists.append(h)
            if n % 2 == 0:  # every 0.2 s
                keep[n] = f.copy()
            prev_h, prev_s = h, s
            n += 1
        proc.wait()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    if n == 0:
        raise RuntimeError("no frames decoded")
    cuts = find_cuts(np.asarray(jumps, np.float32))
    cuts = sorted(set(cuts) | set(find_fades(np.stack(hists), np.asarray(bright, np.float32), cuts)))
    bounds = [0, *cuts, n]
    end_t = min(duration, n / FPS) if duration else n / FPS
    shots: list[Shot] = []
    thumbs: list[np.ndarray] = []
    for a, b in zip(bounds[:-1], bounds[1:]):
        t0, t1 = a / FPS, min(end_t, b / FPS)
        if shots and t1 - t0 < MIN_SHOT:
            shots[-1].t1 = t1
            continue
        mid = (a + b) // 2
        k = min(keep, key=lambda j: abs(j - mid))
        shots.append(Shot(len(shots), round(t0, 2), round(t1, 2), bool(np.mean(bright[a:b]) < DARK)))
        thumbs.append(keep[k])
    if shots:
        shots[-1].t1 = round(max(shots[-1].t1, end_t), 2)
    return shots, thumbs


# ---- cache -----------------------------------------------------------------------------------
def _paths(ctx, project: dict) -> tuple[Path, Path]:
    fp = project.get("fingerprint") or project["id"]
    return ctx.paths.cache / f"shots_{fp}.json", ctx.paths.cache / f"shots_{fp}.npz"


def video_for(ctx, project: dict) -> Path | None:
    """A file with the whole video's picture: the source, else the preview proxy. Sections don't cover it all."""
    src = Path(project.get("source_path") or "")
    if project.get("source_path") and src.exists():
        return src
    proxy = ctx.paths.project_dir(project["id"]) / "proxy.mp4"
    return proxy if proxy.exists() else None


def cached(ctx, project: dict) -> list[Shot] | None:
    js, _ = _paths(ctx, project)
    if not js.exists():
        return None
    try:
        d = json.loads(js.read_text())
        if d.get("v") != VERSION:
            return None
        return [Shot(**s) for s in d["shots"]]
    except Exception:
        return None


def load_or_detect(ctx, project: dict) -> list[Shot] | None:
    """The video's shots (cached per source). None when no picture of the whole video is on disk."""
    shots = cached(ctx, project)
    if shots is not None:
        return shots
    path = video_for(ctx, project)
    if path is None:
        return None
    duration = float(project.get("duration") or 0)
    shots, thumbs = detect(path, duration)
    js, npz = _paths(ctx, project)
    np.savez_compressed(npz, thumbs=np.stack(thumbs))
    js.write_text(json.dumps({"v": VERSION, "source": str(path), "shots": [asdict(s) for s in shots]}))
    log.info("Found %d shots in %s", len(shots), project["id"])
    return shots


def thumbnails(ctx, project: dict) -> np.ndarray | None:
    _, npz = _paths(ctx, project)
    if not npz.exists():
        return None
    with np.load(npz) as z:
        return z["thumbs"]


# ---- contact sheets --------------------------------------------------------------------------
def sheet(shots: list[Shot], thumbs: np.ndarray, page: int) -> tuple[bytes, int, int]:
    """JPEG of shots page*64 … page*64+63, 8 per row, each labelled "#k m:ss.s 2.3s"."""
    chunk = shots[page * PER_SHEET : (page + 1) * PER_SHEET]
    rows = max(1, (len(chunk) + SHEET_COLS - 1) // SHEET_COLS)
    cw, ch = W, H + LABEL_H
    img = Image.new("RGB", (SHEET_COLS * cw, rows * ch), (255, 255, 255))
    d = ImageDraw.Draw(img)
    for k, s in enumerate(chunk):
        x, y = (k % SHEET_COLS) * cw, (k // SHEET_COLS) * ch
        img.paste(Image.fromarray(thumbs[s.i]), (x, y + LABEL_H))
        d.text((x + 2, y + 1), f"#{s.i} {int(s.t0 // 60)}:{s.t0 % 60:04.1f} {s.duration:.1f}s", fill=(0, 0, 0))
        d.rectangle((x, y + LABEL_H, x + cw - 1, y + ch - 1), outline=(200, 200, 200))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=80)
    return buf.getvalue(), img.width, img.height


def shot_lines(shots: list[Shot], sentences, page: int) -> str:
    """One line per shot: number, start, length, and the sentences said during it."""
    out = []
    for s in shots[page * PER_SHEET : (page + 1) * PER_SHEET]:
        said = [k for k, x in enumerate(sentences) if s.t0 <= (x.start + x.end) / 2 < s.t1]
        tag = " black" if s.dark else ""
        out.append(f"#{s.i} {mmss(s.t0)} {s.duration:.1f}s{tag}" + (f" | S{said[0]}" + (f"-S{said[-1]}" if len(said) > 1 else "") if said else ""))
    return "\n".join(out)
