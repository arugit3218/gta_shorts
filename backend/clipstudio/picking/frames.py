"""Frame grabs for Claude (``get_frames``), on a small light lane of two threads, separate from the heavy
worker, so a grid never waits behind a transcription or a render.

A grid shows 4 candidates side by side (columns) with 3 frames each (rows: start, peak, end), 1536x648.
"""

from __future__ import annotations

import io
import logging
import subprocess
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path

from PIL import Image, ImageDraw

from ..media import ffmpeg as ff
from .structure import mmss
from .tokens import estimate_image

log = logging.getLogger(__name__)

LIGHT = ThreadPoolExecutor(max_workers=2, thread_name_prefix="clipstudio-light")
CELL_W, CELL_H = 384, 216
COLS, ROWS = 4, 3
GRID_W, GRID_H = CELL_W * COLS, CELL_H * ROWS
TIMEOUT = 9.0


def source_for(ctx, project: dict, t: float) -> tuple[Path, float] | None:
    """(file, its offset in the source timeline) that shows time ``t``, or None if no picture is on disk."""
    from ..jobs.pipeline import find_section

    src = Path(project.get("source_path") or "")
    if project.get("source_path") and src.exists():
        return src, 0.0
    sec = find_section(ctx, project, t, t + 0.1)
    if sec:
        return Path(sec["path"]), sec["start"]
    proxy = ctx.paths.project_dir(project["id"]) / "proxy.mp4"
    if proxy.exists():
        return proxy, 0.0
    return None


def grab(path: Path, t: float) -> Image.Image | None:
    cmd = [ff.FFMPEG, "-v", "error", "-ss", f"{max(0.0, t):.3f}", "-i", str(path), "-frames:v", "1",
           "-vf", f"scale={CELL_W}:{CELL_H}:force_original_aspect_ratio=decrease,pad={CELL_W}:{CELL_H}:(ow-iw)/2:(oh-ih)/2", "-f", "image2pipe", "-vcodec", "png", "pipe:1"]
    try:
        out = subprocess.run(cmd, capture_output=True, timeout=TIMEOUT, check=True).stdout
        return Image.open(io.BytesIO(out)).convert("RGB") if out else None
    except Exception:
        return None


def composite(columns: list[dict], ctx, project: dict, deadline: float = TIMEOUT) -> tuple[bytes, int, int]:
    """``columns``: up to 4 dicts {label, times: [start, peak, end], rows?: row labels}. Returns (JPEG bytes, width, height)."""
    n_rows = max(len(col["times"]) for col in columns[:COLS])
    img = Image.new("RGB", (GRID_W, CELL_H * n_rows), (24, 24, 28))
    draw = ImageDraw.Draw(img)
    jobs = {}
    for c, col in enumerate(columns[:COLS]):
        for r, t in enumerate(col["times"]):
            src = source_for(ctx, project, t)
            if src is not None:
                jobs[LIGHT.submit(grab, src[0], t - src[1])] = (c, r, t)
    done, _ = wait(list(jobs), timeout=deadline)
    filled = set()
    for f in done:
        c, r, t = jobs[f]
        frame = f.result()
        if frame is not None:
            img.paste(frame, (c * CELL_W, r * CELL_H))
            filled.add((c, r))
    for c, col in enumerate(columns[:COLS]):
        names = col.get("rows") or ("start", "peak", "end")
        for r, t in enumerate(col["times"]):
            x, y = c * CELL_W, r * CELL_H
            if (c, r) not in filled:
                draw.text((x + 12, y + CELL_H // 2 - 6), "no picture on disk for this part", fill=(160, 160, 160))
            label = f"{col['label']} {names[r]} {mmss(t)}"
            draw.rectangle((x, y, x + 8 + 7 * len(label), y + 16), fill=(0, 0, 0))
            draw.text((x + 4, y + 3), label, fill=(255, 230, 80))
            draw.rectangle((x, y, x + CELL_W - 1, y + CELL_H - 1), outline=(60, 60, 70))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=72)
    return buf.getvalue(), GRID_W, CELL_H * n_rows


def image_tokens() -> int:
    return estimate_image(GRID_W, GRID_H)
