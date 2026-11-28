"""Token estimates for what the connector sends Claude. Deterministic; replaced by measurements in the log."""

from __future__ import annotations

import math

CHARS_PER_TOKEN = 3.6
PIXELS_PER_TOKEN = 750


def estimate_text(text: str) -> int:
    return math.ceil(len(text or "") / CHARS_PER_TOKEN)


def estimate_image(w: int, h: int) -> int:
    return math.ceil(max(0, w) * max(0, h) / PIXELS_PER_TOKEN)
