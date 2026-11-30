"""Keep the player's character in frame in gaming footage.

A third-person game keeps the player near the middle, but a crop that follows "whatever moves" drifts off
the character as soon as the game camera turns. Here the characters and vehicles are actually found
(YOLOX-s from OpenCV's model zoo, Apache 2.0, run by OpenCV on the CPU):

1. ``scan``: look at ``SAMPLE_FPS`` frames a second; note people, vehicles, scene cuts, and whether the
   streamer's webcam box is on screen.
2. ``plan_view``: pick the player (central, large, same clothes as before), then move the crop with them.
   The whole clip is known in advance, so the camera is smoothed both ways and never lags behind, and the
   character's box is kept entirely inside the crop.
3. When there is nobody to follow (a map, a phone screen, a menu, a full-screen face shot) the whole
   game frame is shown for that stretch instead of a crop.
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np

from ..cancel import NEVER, CancelToken
from .reframe import CUT_THRESHOLD, CropPlan

log = logging.getLogger(__name__)

MODEL_NAME = "object_detection_yolox_2022nov.onnx"
MODEL_URL = f"https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models/object_detection_yolox/{MODEL_NAME}"
MODEL_SHA256 = "c5c2d13e59ae883e6af3b45daea64af4833a4951c92d116ec270d9ddbe998063"
MODEL_BYTES = 35_858_002

SAMPLE_FPS = 8.0
PERSON, VEHICLES = 0, (1, 2, 3, 5, 7, 8)  # COCO classes: person; bicycle, car, motorbike, bus, truck, boat
INPUT = 640

MARGIN = 0.012  # breathing room beside the character, fraction of the source width
DEAD_ZONE = 0.012  # moves smaller than this don't move the camera
SMOOTH_S = 0.35  # how softly the camera follows (Gaussian sigma, seconds)
BRIDGE_S = 1.2  # lost for less than this (foliage, a flash): carry on following
MIN_RUN_S = 0.75  # the picture doesn't switch between crop and whole frame for less than this
CAM_GONE_S = 1.0  # webcam box missing this long = the video has cut to something else
SMALL = 0.25  # a person shorter than this (share of the frame's height) is probably not the player


# ----------------------------------------------------------------------------- the detector
_download_lock = threading.Lock()


def ensure_model(folder: Path, allow_download: bool = False) -> Path | None:
    """The detector file in ``folder``, downloading it once (36 MB, checksum verified) only when
    ``allow_download`` (the app's allow_model_downloads setting). None if it can't be had; callers then
    fall back to the simpler motion follow."""
    path = folder / MODEL_NAME
    with _download_lock:
        if path.exists() and path.stat().st_size == MODEL_BYTES:
            return path
        if not allow_download:
            log.info("Character detector not available and model downloads are off; following motion instead")
            return None
        import httpx

        part = path.with_suffix(".part")
        try:
            folder.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha256()
            with httpx.stream("GET", MODEL_URL, follow_redirects=True, timeout=60) as r, open(part, "wb") as f:
                r.raise_for_status()
                for chunk in r.iter_bytes(1 << 20):
                    f.write(chunk)
                    digest.update(chunk)
                    if f.tell() > MODEL_BYTES:
                        break
            if digest.hexdigest() != MODEL_SHA256:
                raise ValueError("the downloaded detector doesn't match its checksum")
            os.replace(part, path)
            return path
        except Exception as e:
            log.warning("Character detector unavailable (%s); following motion instead", e)
            return None
        finally:
            part.unlink(missing_ok=True)


@dataclass
class Box:
    cls: int
    score: float
    x0: float  # all fractions of the frame
    y0: float
    x1: float
    y1: float

    @property
    def w(self) -> float:
        return self.x1 - self.x0

    @property
    def h(self) -> float:
        return self.y1 - self.y0

    @property
    def cx(self) -> float:
        return (self.x0 + self.x1) / 2

    def inside(self, rect: list[float], slack: float = 0.03) -> float:
        """Share of this box's area lying within ``rect`` (grown by ``slack``)."""
        ix = max(0.0, min(self.x1, rect[2] + slack) - max(self.x0, rect[0] - slack))
        iy = max(0.0, min(self.y1, rect[3] + slack) - max(self.y0, rect[1] - slack))
        return ix * iy / max(1e-9, self.w * self.h)


_detectors: dict[tuple[str, int], "Detector"] = {}
_detectors_lock = threading.Lock()


def cached_detector(model: Path) -> "Detector":
    """One loaded Detector per model file (loading the 36 MB net is slow); shared across calls."""
    key = (str(model), model.stat().st_mtime_ns)
    with _detectors_lock:
        det = _detectors.get(key)
        if det is None:
            _detectors.clear()
            det = _detectors[key] = Detector(model)
        return det


class Detector:
    def __init__(self, model: Path) -> None:
        self._lock = threading.Lock()  # the cv2 net isn't safe to run from two threads at once
        self.net = cv2.dnn.readNetFromONNX(str(model))
        grids, strides = [], []
        for s in (8, 16, 32):
            n = INPUT // s
            yv, xv = np.meshgrid(np.arange(n), np.arange(n), indexing="ij")
            grids.append(np.stack((xv, yv), 2).reshape(-1, 2))
            strides.append(np.full((n * n, 1), s))
        self.grid, self.stride = np.concatenate(grids), np.concatenate(strides)

    def __call__(self, bgr: np.ndarray, conf: float = 0.35) -> list[Box]:
        h, w = bgr.shape[:2]
        r = min(INPUT / w, INPUT / h)
        small = cv2.resize(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB), (max(1, round(w * r)), max(1, round(h * r))))
        pad = np.full((INPUT, INPUT, 3), 114, np.float32)
        pad[: small.shape[0], : small.shape[1]] = small
        with self._lock:
            self.net.setInput(pad.transpose(2, 0, 1)[None])
            out = self.net.forward()[0]
        xy = (out[:, :2] + self.grid) * self.stride
        wh = np.exp(out[:, 2:4]) * self.stride
        scores = out[:, 4:5] * out[:, 5:]
        cls, best = scores.argmax(1), scores.max(1)
        keep = (best > conf) & np.isin(cls, (PERSON, *VEHICLES))
        if not keep.any():
            return []
        xywh = np.concatenate((xy - wh / 2, wh), 1)[keep] / r
        cls, best = cls[keep], best[keep]
        found = np.array(cv2.dnn.NMSBoxes(xywh.tolist(), best.tolist(), conf, 0.5)).reshape(-1)
        boxes = []
        for i in found:
            x, y, bw, bh = xywh[i]
            boxes.append(Box(int(cls[i]), float(best[i]), max(0.0, x / w), max(0.0, y / h), min(1.0, (x + bw) / w), min(1.0, (y + bh) / h)))
        return boxes


# ----------------------------------------------------------------------------- looking at the clip
@dataclass
class GameScan:
    times: list[float] = field(default_factory=list)  # seconds from the clip start
    boxes: list[list[Box]] = field(default_factory=list)
    looks: list[list[np.ndarray | None]] = field(default_factory=list)  # clothing colours, per box
    cuts: list[int] = field(default_factory=list)  # samples that start a new shot


def _clothes(bgr: np.ndarray, b: Box) -> np.ndarray | None:
    """Colour histogram of the middle of a person's box (their clothes)."""
    h, w = bgr.shape[:2]
    crop = bgr[int((b.y0 + b.h * 0.2) * h) : int((b.y0 + b.h * 0.75) * h), int((b.x0 + b.w * 0.25) * w) : int((b.x1 - b.w * 0.25) * w)]
    if crop.size < 64:
        return None
    hist = cv2.calcHist([cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)], [0, 1, 2], None, [12, 4, 4], [0, 180, 0, 256, 0, 256]).astype(np.float32).ravel()
    return hist / max(1e-6, hist.sum())


def scan(src: Path, start: float, end: float, detect, *, fps: float = SAMPLE_FPS, cancel: CancelToken = NEVER, on_progress=None) -> GameScan:
    cap = cv2.VideoCapture(str(src))
    if not cap.isOpened():
        raise RuntimeError("OpenCV could not open the video")
    try:
        sfps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        step = max(1, round(sfps / fps))
        cap.set(cv2.CAP_PROP_POS_MSEC, start * 1000.0)
        out = GameScan()
        prev = None
        idx = 0
        limit = int((end - start) * sfps) + 1
        while idx < limit:
            if not cap.grab():
                break
            if idx % step == 0:
                cancel.check()
                ok, frame = cap.retrieve()
                if ok:
                    if frame.shape[1] > 1280:
                        frame = cv2.resize(frame, (1280, round(1280 * frame.shape[0] / frame.shape[1])), interpolation=cv2.INTER_AREA)
                    hsv = cv2.cvtColor(cv2.resize(frame, (160, 90), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2HSV)
                    hist = cv2.normalize(cv2.calcHist([hsv], [0, 1], None, [30, 32], [0, 180, 0, 256]), None)
                    if prev is not None and cv2.compareHist(prev, hist, cv2.HISTCMP_CORREL) < CUT_THRESHOLD:
                        out.cuts.append(len(out.times))
                    prev = hist
                    found = detect(frame)
                    out.times.append(idx / sfps)
                    out.boxes.append(found)
                    out.looks.append([_clothes(frame, b) if b.cls == PERSON else None for b in found])
                    if on_progress:
                        on_progress(idx / limit)
            idx += 1
        return out
    finally:
        cap.release()


# ----------------------------------------------------------------------------- planning the camera
@dataclass
class ViewPlan:
    crop: CropPlan  # the gameplay crop, per output frame
    full: list[tuple[float, float]]  # show the whole game frame in the gameplay panel
    takeover: list[tuple[float, float]]  # the video cut away from the game + webcam: whole frame over both
    cam: list[float] | None  # webcam box in the source, tightened to what was seen
    stats: dict
    near_cam: list[tuple[float, float]] = field(default_factory=list)  # the character is beside the webcam box


def _is_webcam(b: Box, cam: list[float] | None) -> bool:
    return cam is not None and b.cls == PERSON and b.inside(cam) >= 0.7 and b.h <= (cam[3] - cam[1]) + 0.08


def _similar(a: np.ndarray | None, b: np.ndarray | None) -> float:
    return 0.0 if a is None or b is None else float(np.minimum(a, b).sum())  # histogram overlap, 0..1


def _players(boxes: list[Box]) -> list[int]:
    """Boxes that could be the player on foot. A box as wide as the screen is a close-up of a hand or a face,
    and a small figure out at the side is a passer-by."""
    return [i for i, b in enumerate(boxes) if b.cls == PERSON and b.score >= 0.45 and b.h >= 0.12 and b.w <= 0.7 and (b.h >= SMALL or abs(b.cx - 0.5) <= 0.35)]


def _vehicle(boxes: list[Box]) -> int | None:
    """The car (bike, boat) being driven: large, low and near the middle."""
    best, score = None, 0.0
    for i, b in enumerate(boxes):
        if b.cls == PERSON or b.score < 0.4 or not (0.28 <= b.cx <= 0.72) or b.y1 < 0.55 or b.w * b.h < 0.015:
            continue
        s = b.w * b.h * (1.2 - abs(b.cx - 0.5) * 2) * (0.5 + b.y1)
        if s > score:
            best, score = i, s
    return best


def _choose(scan_: GameScan, cam: list[float] | None) -> list[tuple[Box | None, bool]]:
    """Per sample: (the player or their vehicle, whether anything else of the game world is visible)."""
    reference: np.ndarray | None = None
    picks: list[tuple[Box | None, bool]] = []
    for attempt in range(2):  # first pass finds what the player wears, the second uses it
        picks = []
        chosen_looks: list[np.ndarray] = []
        last: float | None = None
        cuts = set(scan_.cuts)
        for k, boxes in enumerate(scan_.boxes):
            if k in cuts:
                last = None
            world = [b for b in boxes if not _is_webcam(b, cam)]
            best, best_score, best_look = None, -1e9, None
            for i in _players(boxes):
                b = boxes[i]
                if _is_webcam(b, cam):
                    continue
                s = b.h + 1.4 * max(0.0, 1 - abs(b.cx - 0.5) * 2) + 0.3 * b.y1
                if last is not None:
                    s += 1.2 * max(0.0, 1 - abs(b.cx - last) / 0.2)
                s += 1.8 * _similar(reference, scan_.looks[k][i])
                if s > best_score:
                    best, best_score, best_look = b, s, scan_.looks[k][i]
            i = _vehicle(boxes)
            car = boxes[i] if i is not None else None
            # at the wheel the player is hidden: a small figure beside a far bigger vehicle is a passer-by
            if best is None or (car is not None and best.h < SMALL and car.w * car.h > 3 * best.w * best.h):
                best = car
            elif best_look is not None and abs(best.cx - 0.5) < 0.2:
                chosen_looks.append(best_look)
            if best is not None:
                last = best.cx
            picks.append((best, any(b.w <= 0.7 for b in world)))
        if attempt == 0:
            if len(chosen_looks) < 5:
                break
            reference = np.median(np.stack(chosen_looks), axis=0)
    return picks


def _runs(values: list) -> list[tuple[int, int, object]]:
    out: list[tuple[int, int, object]] = []
    for i, v in enumerate(values):
        if out and out[-1][2] == v:
            out[-1] = (out[-1][0], i + 1, v)
        else:
            out.append((i, i + 1, v))
    return out


def _gauss(values: np.ndarray, sigma: float) -> np.ndarray:
    if values.size < 3 or sigma <= 0:
        return values
    r = int(3 * sigma) + 1
    k = np.exp(-0.5 * (np.arange(-r, r + 1) / sigma) ** 2)
    padded = np.pad(values, r, mode="edge")
    return np.convolve(padded, k / k.sum(), mode="valid")


def _spans(flags: list[bool], times: list[float], duration: float) -> list[tuple[float, float]]:
    step = 1 / SAMPLE_FPS
    return [(round(max(0.0, times[a] - step / 2), 3), round(duration if b >= len(times) else times[b] - step / 2, 3)) for a, b, v in _runs(flags) if v]


def plan_view(
    scan_: GameScan,
    *,
    src_w: int,
    src_h: int,
    crop_w: int,
    crop_h: int,
    cam: list[float] | None,
    duration: float,
    out_fps: float,
    forced_full: list[tuple[float, float]] | None = None,
) -> ViewPlan:
    n = len(scan_.times)
    n_out = max(1, int(np.ceil(duration * out_fps)))
    centre = (src_w - crop_w) / 2
    y = np.full(n_out, int((src_h - crop_h) / 2))
    forced = forced_full or []
    if n == 0:
        xs = np.full(n_out, int(centre))
        return ViewPlan(CropPlan(crop_w, crop_h, xs, y, out_fps), list(forced), [], cam, {"samples": 0})

    picks = _choose(scan_, cam)
    times = scan_.times
    cuts = [0, *[c for c in scan_.cuts if 0 < c < n], n]
    wide = (crop_w - 2 * MARGIN * src_w) / src_w
    # what each moment wants: follow the player | centre (game visible, no player) | full (nothing to crop to)
    mode: list[str] = []
    for box, world in picks:
        if box is not None:
            mode.append("follow" if box.w <= max(wide, 0.05) or box.cls != PERSON else "full")
        else:
            mode.append("centre" if world else "full")

    # short losses between two follows are bridged; short switches are ignored (never across a cut)
    for a, b in zip(cuts, cuts[1:]):
        seg = mode[a:b]
        for i, j, v in _runs(seg):
            length = times[a + j - 1] - times[a + i] + 1 / SAMPLE_FPS
            before, after = (seg[i - 1] if i else None), (seg[j] if j < len(seg) else None)
            if v != "follow" and before == "follow" and after == "follow" and length <= BRIDGE_S:
                seg[i:j] = ["follow"] * (j - i)
        for i, j, v in _runs(seg):
            length = times[a + j - 1] - times[a + i] + 1 / SAMPLE_FPS
            around = (seg[i - 1] if i else None) or (seg[j] if j < len(seg) else None)
            if length < MIN_RUN_S and around and (v == "full" or around == "full"):
                seg[i:j] = [around] * (j - i)
        mode[a:b] = seg

    # webcam on screen?
    present = [cam is not None and any(_is_webcam(b, cam) for b in bs) for bs in scan_.boxes]
    gone = [False] * n
    if cam is not None and sum(present) > 0.4 * n:  # only trust "gone" when the webcam is normally detected
        for i, j, v in _runs(present):
            if not v and times[j - 1] - times[i] + 1 / SAMPLE_FPS >= CAM_GONE_S:
                gone[i:j] = [True] * (j - i)
    full = [m == "full" or any(s <= t < e for s, e in forced) for m, t in zip(mode, times)]
    takeover = [g and (f or picks[k][0] is None or picks[k][0].h > 0.7) for k, (g, f) in enumerate(zip(gone, full))]

    # the camera: target per sample, smoothed within each shot, then held to the character
    target = np.full(n, centre, dtype=float)
    lo = np.zeros(n)
    hi = np.full(n, float(src_w - crop_w))
    for k, ((box, _), m) in enumerate(zip(picks, mode)):
        if m == "follow" and box is not None:
            target[k] = box.cx * src_w - crop_w / 2
            low, high = (box.x1 + MARGIN) * src_w - crop_w, (box.x0 - MARGIN) * src_w
            if low <= high:
                lo[k], hi[k] = max(0.0, min(low, src_w - crop_w)), max(0.0, min(high, src_w - crop_w))
        elif m == "follow":
            target[k] = np.nan  # a bridged loss: filled from its neighbours
    xs = np.empty(n)
    sigma = SMOOTH_S * SAMPLE_FPS
    for a, b in zip(cuts, cuts[1:]):
        seg = target[a:b].copy()
        good = ~np.isnan(seg)
        seg = np.interp(np.arange(len(seg)), np.flatnonzero(good), seg[good]) if good.any() else np.full(len(seg), centre)
        if len(seg) >= 3:  # one-sample jumps are mistakes, not movement
            seg = np.array([np.median(seg[max(0, i - 1) : i + 2]) for i in range(len(seg))])
        held = seg.copy()
        for i in range(1, len(held)):
            if abs(held[i] - held[i - 1]) < DEAD_ZONE * src_w:
                held[i] = held[i - 1]
        sm = np.clip(_gauss(held, sigma), 0, src_w - crop_w)
        sm = np.clip(sm, lo[a:b], hi[a:b])
        sm = np.clip(_gauss(sm, 1.0), lo[a:b], hi[a:b])
        xs[a:b] = sm

    t_out = np.arange(n_out) / out_fps
    x_out = np.interp(t_out, times, xs)
    for c in cuts[1:-1]:  # a cut jumps, it doesn't pan
        mask = (t_out >= times[c - 1]) & (t_out < times[c])
        x_out[mask] = xs[c - 1]
    crop = CropPlan(crop_w, crop_h, np.round(x_out).astype(int), y, out_fps)

    # how well did it go
    followed = [k for k, m in enumerate(mode) if m == "follow" and not full[k] and picks[k][0] is not None and picks[k][0].cls == PERSON]
    cut_off = sum(1 for k in followed if picks[k][0].x0 * src_w < xs[k] - 2 or picks[k][0].x1 * src_w > xs[k] + crop_w + 2)
    stats = {
        "samples": n,
        "followed": round(sum(m == "follow" and not f for m, f in zip(mode, full)) / n, 3),
        "centred": round(sum(m == "centre" and not f for m, f in zip(mode, full)) / n, 3),
        "full": round(sum(full) / n, 3),
        "cut_off": round(cut_off / max(1, len(followed)), 3),
    }
    seen = [b for bs in scan_.boxes for b in bs if _is_webcam(b, cam)]
    tight = cam
    if seen:  # the box the webcam really occupies, with room for its frame
        med = [float(np.median([getattr(b, k) for b in seen])) for k in ("x0", "y0", "x1", "y1")]
        px, py = (med[2] - med[0]) * 0.1, (med[3] - med[1]) * 0.1
        # the face-based box is generous sideways: keep its width, so no edge of the webcam's frame is left
        tight = [max(0.0, min(med[0] - px, cam[0])), max(0.0, med[1] - py), min(1.0, max(med[2] + px, cam[2] + 0.004)), min(1.0, med[3] + py)]
    near = [False] * n
    if tight is not None:
        # the webcam box is painted over with the scenery beside it, mirrored: note when the character is
        # in that scenery, so it can be blurred harder there than a reflection would be
        left = (tight[0] + tight[2]) / 2 < 0.5
        for k, (box, _) in enumerate(picks):
            if box is None:
                continue
            if left:
                near[k] = box.x0 * src_w < 2 * tight[2] * src_w - xs[k]
            else:
                near[k] = box.x1 * src_w > 2 * tight[0] * src_w - (xs[k] + crop_w)
    takeover_spans = _spans(takeover, times, duration)
    full_spans = _spans([f and not t for f, t in zip(full, takeover)], times, duration)
    return ViewPlan(crop, full_spans, takeover_spans, tight, stats, _spans(near, times, duration))
