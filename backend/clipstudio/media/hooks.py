"""Designed hook titles: the title text drawn as a picture, with a choice of fonts and looks.

The older "title text" styles are ASS subtitles, which can't draw rounded boxes, full-width bars or
highlighted words. A ``HookDesign`` is drawn here with Pillow into a transparent image the width of the
frame, which FFmpeg lays over the video. The same drawing serves the previews in the app, so what is
previewed is what is rendered.

Words wrapped in ``*stars*`` are highlighted in the accent colour. ``|`` or a new line starts a new title
line; each line can have its own colour, box and size.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont
from pydantic import BaseModel, Field

FONTS_DIR = Path(__file__).resolve().parent.parent / "assets" / "fonts"
# key → (label, file, variable-font axes or None)
FONTS: dict[str, tuple[str, str, list[float] | None]] = {
    "tiktok": ("TikTok Sans", "TikTokSans-Variable.ttf", [36, 100, 780, 0]),  # optical size, width, weight, slant
    "montserrat": ("Montserrat", "Montserrat-ExtraBold.ttf", None),
    "poppins": ("Poppins", "Poppins-ExtraBold.ttf", None),
    "archivo": ("Archivo Black", "ArchivoBlack-Regular.ttf", None),
    "anton": ("Anton", "Anton-Regular.ttf", None),
    "bebas": ("Bebas Neue", "BebasNeue-Regular.ttf", None),
    "luckiest": ("Luckiest Guy", "LuckiestGuy-Regular.ttf", None),
    "bangers": ("Bangers", "Bangers-Regular.ttf", None),
    "serif": ("DM Serif Display", "DMSerifDisplay-Regular.ttf", None),
}
FontKey = Literal["tiktok", "montserrat", "poppins", "archivo", "anton", "bebas", "luckiest", "bangers", "serif"]
HEX = r"^#[0-9A-Fa-f]{6}$"
Hex = Annotated[str, Field(pattern=HEX)]
MAX_LINES = 4
CLASH = 2.2  # contrast below this against its box and a letter can't be read


class HookDesign(BaseModel):
    preset: str = Field("classic_white", max_length=40)  # which preset it started from
    font: FontKey = "tiktok"
    size: float = Field(0.032, ge=0.018, le=0.07, description="font size as a fraction of a 9:16 frame's height")
    color: str = Field("#111111", pattern=HEX)
    accent: str = Field("#E5242B", pattern=HEX)  # the *highlighted* words
    accent_box: bool = False  # highlight with a box behind the words instead of colouring them
    # one box per line, one box around all, a full-width bar, or a marker stroke behind each line
    box: Literal["none", "lines", "card", "bar", "marker"] = "lines"
    box_color: str = Field("#FFFFFF", pattern=HEX)
    box_opacity: float = Field(1.0, ge=0.1, le=1.0)
    outline: float = Field(0.0, ge=0, le=0.2, description="outline width as a fraction of the font size")
    outline_color: str = Field("#000000", pattern=HEX)
    shadow: bool = False
    uppercase: bool = False
    y: float | None = Field(None, ge=0.06, le=0.9)  # centre, fraction of height; None = placed clear of the logo
    whole_clip: bool = False  # stays for the whole clip instead of the first seconds
    # title lines: each list is used line by line (colours repeat; the last size carries on)
    line_colors: list[Hex] = Field(default_factory=list, max_length=MAX_LINES)
    line_boxes: list[Hex] = Field(default_factory=list, max_length=MAX_LINES)
    line_scale: list[Annotated[float, Field(ge=0.5, le=1.8)]] = Field(default_factory=list, max_length=MAX_LINES)
    align: Literal["center", "left"] = "center"
    tilt: float = Field(0.0, ge=-8, le=8, description="degrees; boxed lines lean in turn left and right")
    gradient: str | None = Field(None, pattern=HEX)  # letters fade from ``color`` down to this
    effect: Literal["none", "glow", "block"] = "none"  # a glow, or a solid 3D edge, in the accent colour
    kicker: str = Field("", max_length=40)  # a small tag above the title, e.g. WAIT FOR IT
    number_pop: bool = False  # numbers and prices are bigger and in the accent colour


def _p(label: str, hint: str, **kw) -> dict:
    return {"label": label, "hint": hint, "design": kw}


PRESETS: dict[str, dict] = {
    # title lines
    "two_tone": _p("Two-tone stack", "White and yellow lines in heavy capitals. The most used title look on gaming shorts.", font="montserrat", size=0.036, color="#FFFFFF", line_colors=["#FFFFFF", "#FFE100"], box="none", outline=0.12, shadow=True, uppercase=True, accent="#FF3B30", whole_clip=True),
    "box_stack": _p("Colour box stack", "White box, then red box, line by line.", font="anton", size=0.038, color="#111111", line_colors=["#111111", "#FFFFFF"], box="lines", box_color="#FFFFFF", line_boxes=["#FFFFFF", "#E5242B"], uppercase=True, accent="#E5242B", whole_clip=True),
    "header_band": _p("Header band", "A solid black band holding the title, second line in yellow.", font="archivo", size=0.031, color="#FFFFFF", line_colors=["#FFFFFF", "#FFD60A"], box="bar", box_color="#0B0B0B", uppercase=True, accent="#FF3B30", whole_clip=True),
    "kicker": _p("Tag + headline", "A small red tag over a big headline. Change the tag's words below.", font="archivo", size=0.034, color="#FFFFFF", box="none", outline=0.11, shadow=True, uppercase=True, accent="#E5242B", kicker="WAIT FOR IT", whole_clip=True),
    "big_number": _p("Big number", "Prices and numbers jump out in green. For money challenges.", font="bebas", size=0.044, color="#FFFFFF", box="none", outline=0.09, shadow=True, uppercase=True, accent="#3DFF7A", number_pop=True, whole_clip=True),
    "small_big": _p("Small + huge", "A short lead-in line, then the punch line much bigger.", font="anton", size=0.038, color="#FFFFFF", line_colors=["#FFFFFF", "#FFE100"], line_scale=[0.72, 1.35], box="none", outline=0.1, shadow=True, uppercase=True, accent="#FF3B30", whole_clip=True),
    "marker": _p("Marker stroke", "Black words on a yellow marker swipe.", font="poppins", size=0.031, color="#111111", box="marker", box_color="#FFD60A", accent="#C1121F", whole_clip=True),
    "gradient": _p("Sunset gradient", "Letters fade from yellow to orange with a black edge.", font="anton", size=0.044, color="#FFF35C", gradient="#FF6A00", box="none", outline=0.1, shadow=True, uppercase=True, accent="#FFFFFF", whole_clip=True),
    "block_3d": _p("3D block", "Chunky white letters with a solid pink edge.", font="luckiest", size=0.040, color="#FFFFFF", box="none", outline=0.08, effect="block", uppercase=True, accent="#FF2D75", whole_clip=True),
    "neon": _p("Neon glow", "Condensed white with a cyan glow. Night scenes and streams.", font="bebas", size=0.047, color="#FFFFFF", box="none", effect="glow", uppercase=True, accent="#19E3FF", whole_clip=True),
    "stickers": _p("Tilted stickers", "Each line a sticker leaning the other way.", font="poppins", size=0.030, color="#111111", line_colors=["#111111", "#FFFFFF"], box="lines", box_color="#FFFFFF", line_boxes=["#FFFFFF", "#7C3AED"], tilt=3.0, accent="#E5242B", whole_clip=True),
    "left_headline": _p("Left headline", "Magazine style, aligned left with a yellow second line.", font="archivo", size=0.033, color="#FFFFFF", line_colors=["#FFFFFF", "#FFD60A"], box="lines", box_color="#000000", box_opacity=0.82, align="left", uppercase=True, accent="#FF3B30", whole_clip=True),
    # simple looks
    "classic_white": _p("Classic white", "The in-app TikTok / Reels look. Reads as native, works on any footage.", font="tiktok", size=0.030, color="#111111", box="lines", box_color="#FFFFFF", accent="#E5242B"),
    "classic_black": _p("Classic black", "The same native look, inverted. Best over bright footage.", font="tiktok", size=0.030, color="#FFFFFF", box="lines", box_color="#0B0B0B", accent="#FFD60A"),
    "creator_bold": _p("Creator bold", "White capitals with a thick outline and one yellow word. The high-energy standard.", font="montserrat", size=0.036, color="#FFFFFF", box="none", outline=0.11, shadow=True, uppercase=True, accent="#FFE100"),
    "headline": _p("Headline", "Tall condensed capitals with a red highlight block. For drama and sports.", font="anton", size=0.042, color="#FFFFFF", box="none", outline=0.08, shadow=True, uppercase=True, accent="#E5242B", accent_box=True),
    "yellow_tape": _p("Yellow tape", "Black on yellow. The loudest box, hard to scroll past.", font="archivo", size=0.030, color="#111111", box="lines", box_color="#FFD60A", uppercase=True, accent="#C1121F"),
    "breaking": _p("Breaking news", "Condensed white on a red card. News and shock moments.", font="bebas", size=0.046, color="#FFFFFF", box="card", box_color="#D00000", accent="#FFE100"),
    "white_bar": _p("White title bar", "A full-width bar, as on repost and compilation pages.", font="poppins", size=0.028, color="#111111", box="bar", box_color="#FFFFFF", accent="#E5242B"),
    "dark_bar": _p("Dark title bar", "A see-through black bar that keeps the picture visible.", font="poppins", size=0.028, color="#FFFFFF", box="bar", box_color="#000000", box_opacity=0.72, accent="#FFD60A"),
    "clean": _p("Clean shadow", "No box, soft shadow. Quiet and premium.", font="poppins", size=0.032, color="#FFFFFF", box="none", shadow=True, accent="#7CF29C"),
    "comic": _p("Comic pop", "Chunky yellow letters. Funny moments, gaming, streamers.", font="luckiest", size=0.040, color="#FFE100", box="none", outline=0.13, shadow=True, uppercase=True, accent="#FF4D6D"),
    "luxury": _p("Editorial serif", "Elegant serif with a gold word. Luxury, movies, storytelling.", font="serif", size=0.038, color="#FFFFFF", box="none", shadow=True, accent="#E9C46A"),
}


def preset_design(key: str) -> HookDesign:
    p = PRESETS.get(key) or PRESETS["classic_white"]
    return HookDesign(preset=key if key in PRESETS else "classic_white", **p["design"])


def plain(text: str) -> str:
    """The hook without its highlight stars and line marks."""
    return re.sub(r"\s*\|\s*", " ", re.sub(r"\*([^*]+)\*", r"\1", text or ""))


# ---- drawing -----------------------------------------------------------------------------------
_EMOJI = re.compile("([\U0001F000-\U0001FAFF\u2600-\u27bf\u2b00-\u2bff][\U0001F000-\U0001FAFF\u2600-\u27bf\u2b00-\u2bff\ufe0f\u200d]*)")
EMOJI_FONTS = (("/System/Library/Fonts/Apple Color Emoji.ttc", 160), ("/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf", 109))


@lru_cache(maxsize=64)
def load_font(key: str, px: int) -> ImageFont.FreeTypeFont:
    _, file, axes = FONTS[key]
    font = ImageFont.truetype(str(FONTS_DIR / file), px)
    if axes:
        font.set_variation_by_axes(axes)
    return font


@lru_cache(maxsize=128)
def _emoji(chars: str, size: int) -> Image.Image | None:
    for path, native in EMOJI_FONTS:
        if not Path(path).exists():
            continue
        try:
            font = ImageFont.truetype(path, native)
            im = Image.new("RGBA", (native * (len(chars) + 1) * 2, native * 2), (0, 0, 0, 0))
            ImageDraw.Draw(im).text((native // 2, native), chars, font=font, embedded_color=True, anchor="lm")
            box = im.getbbox()
            if box:
                im = im.crop(box)
                return im.resize((max(2, round(im.width * size / im.height)), size), Image.LANCZOS)
        except Exception:  # an emoji we can't draw is left out
            return None
    return None


def _segments(text: str, uppercase: bool) -> list[list[tuple[str, bool]]]:
    """The lines the writer asked for, each as (word, highlighted) pairs."""
    out: list[list[tuple[str, bool]]] = [[]]
    for k, part in enumerate(re.split(r"\*([^*]+)\*", (text or "").strip())):
        for i, piece in enumerate(re.split(r"[|\n]", part)):
            if i and out[-1]:
                out.append([])
            out[-1] += [(w.upper() if uppercase else w, k % 2 == 1) for w in piece.split()]
    return [x for x in out if x]


def _cap(font) -> float:
    return float(-font.getbbox("H", anchor="ls")[1])


class _Word:
    def __init__(self, word: str, hot: bool, d: HookDesign, px: int):
        number = d.number_pop and any(c.isdigit() for c in word)
        self.hot = hot or number
        self.font = load_font(d.font, max(6, round(px * (1.3 if number else 1.0))))
        self.cap = _cap(self.font)
        self.runs: list[tuple[str | Image.Image, float]] = []
        for k, run in enumerate(_EMOJI.split(word)):
            if not run:
                continue
            if k % 2:
                img = _emoji(run, max(4, round(self.cap * 1.35)))
                if img is not None:
                    self.runs.append((img, img.width))
            else:
                run = run.replace("\ufe0f", "").replace("\u200d", "")
                if run:
                    self.runs.append((run, self.font.getlength(run)))
        self.width = sum(w for _, w in self.runs)


@dataclass
class _Line:
    words: list[_Word]
    px: int
    space: float
    cap: float  # tallest capital on the line
    width: float


def _at(values: list, i: int, default, *, repeat: bool = True):
    """Line ``i``'s value: colours take turns, sizes carry the last one on."""
    if not values:
        return default
    return values[i % len(values)] if repeat else values[min(i, len(values) - 1)]


def _wrap(segments: list[list[tuple[str, bool]]], d: HookDesign, px: int, max_w: float) -> list[_Line]:
    lines: list[_Line] = []
    for seg in segments:
        cur: _Line | None = None
        for text, hot in seg:
            lpx = cur.px if cur else max(8, round(px * _at(d.line_scale, len(lines), 1.0, repeat=False)))
            w = _Word(text, hot, d, lpx)
            if not w.runs:
                continue
            if cur is not None and cur.width + cur.space + w.width > max_w - cur.cap * 1.2:
                cur = None
                lpx = max(8, round(px * _at(d.line_scale, len(lines), 1.0, repeat=False)))
                w = _Word(text, hot, d, lpx)
            if cur is None:
                font = load_font(d.font, lpx)
                cur = _Line([w], lpx, font.getlength(" "), max(_cap(font), w.cap), w.width)
                lines.append(cur)
            else:
                cur.words.append(w)
                cur.width += cur.space + w.width
                cur.cap = max(cur.cap, w.cap)
    return lines


def _line_height(line: _Line, d: HookDesign) -> float:
    return line.cap * (1.95 if d.box == "lines" else 1.65)


def _block(lines: list[_Line], d: HookDesign, px: int) -> float:
    return sum(_line_height(x, d) for x in lines) + (_kicker_height(d, px) if d.kicker.strip() else 0)


def _kicker_height(d: HookDesign, px: int) -> float:
    return _cap(load_font(d.font, max(8, round(px * 0.55)))) * 2.25


def _layout(text: str, d: HookDesign, width: int, height: int):
    """(font size, lines). Words are broken into balanced lines, and the font shrinks until they fit in
    MAX_LINES and the frame's width."""
    # sized against a 9:16 frame, so a title in a landscape or square video isn't tiny
    px = max(10, round(d.size * min(width, height) * 16 / 9))
    max_w = width * (0.90 if d.box == "bar" else 0.82)
    segments = _segments(text, d.uppercase)
    varied = len(set(d.line_colors)) > 1 or len(set(d.line_boxes)) > 1 or len(set(d.line_scale)) > 1
    if varied and len(segments) == 1 and len(segments[0]) >= 3 and len(_wrap(segments, d, px, max_w)) == 1:
        # a short title still gets its two lines: a lead-in, then the punch
        words = segments[0]
        total, run, cut = sum(len(w) for w, _ in words), 0, 1
        for k, (w, _) in enumerate(words[:-1], 1):
            run += len(w)
            cut = k
            if run >= total * (0.4 if len(set(d.line_scale)) > 1 else 0.48):
                break
        segments = [words[:cut], words[cut:]]
    while True:
        lines = _wrap(segments, d, px, max_w)
        fits = len(lines) <= MAX_LINES and all(x.width <= max_w - x.cap * 1.2 for x in lines)
        if fits or px <= 12:
            break
        px = max(12, int(px * 0.92))
    if len(lines) > len(segments):  # the narrowest width with the same number of lines gives even lines
        lo, hi = max_w * 0.2, max_w
        for _ in range(12):
            mid = (lo + hi) / 2
            trial = _wrap(segments, d, px, mid)
            if len(trial) > len(lines) or any(x.width > mid - x.cap * 1.2 for x in trial):
                lo = mid
            else:
                hi = mid
        lines = _wrap(segments, d, px, hi)
    return px, lines


def _rgba(colour: str, alpha: float = 1.0) -> tuple[int, int, int, int]:
    h = colour.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), round(255 * alpha)


def contrast(a: str, b: str) -> float:
    """WCAG contrast ratio, 1 (same) to 21 (black on white)."""

    def lum(c: str) -> float:
        out = 0.0
        for v, k in zip(_rgba(c)[:3], (0.2126, 0.7152, 0.0722)):
            v /= 255
            out += k * (v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4)
        return out

    hi, lo = sorted((lum(a), lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def _readable_on(colour: str) -> str:
    return "#111111" if contrast("#111111", colour) >= contrast("#FFFFFF", colour) else "#FFFFFF"


def _line_colours(d: HookDesign, i: int) -> tuple[str, str, str | None]:
    """(letters, highlight, box behind them or None) for line ``i``. Letters that would vanish into their
    box (white text, white box) are switched to a colour that can be read."""
    text = _at(d.line_colors, i, d.color)
    hot = d.accent
    box = None
    if d.box != "none":
        box = _at(d.line_boxes, i, d.box_color) if d.box in ("lines", "marker") else d.box_color
    if box is not None and d.box_opacity >= 0.5:

        def lost(c: str) -> bool:
            edged = d.outline >= 0.04 and contrast(c, d.outline_color) >= CLASH
            return contrast(c, box) < CLASH and not edged

        if lost(text):
            text = _readable_on(box)
        if not d.accent_box and lost(hot):
            hot = text
    return text, hot, box


def _gradient(size: tuple[int, int], top: str, bottom: str, y0: float, y1: float) -> Image.Image:
    ys = np.clip((np.arange(size[1]) - y0) / max(1.0, y1 - y0), 0, 1)[:, None]
    column = (np.array(_rgba(top)) * (1 - ys) + np.array(_rgba(bottom)) * ys).astype(np.uint8)
    return Image.fromarray(np.repeat(column[:, None, :], size[0], axis=1), "RGBA")


def _draw_line(line: _Line, d: HookDesign, i: int, canvas_w: int) -> tuple[Image.Image, int]:
    """One title line as its own picture (its box, effects and letters). Returns (picture, margin)."""
    text_colour, hot_colour, box = _line_colours(d, i)
    cap, line_h = line.cap, _line_height(line, d)
    stroke = round(d.outline * line.px)
    pad_x = cap * 0.6
    margin = round(max(stroke + cap * 0.6, cap * 0.8))  # room for outline, shadow, glow, 3D edge
    size = (min(canvas_w, int(round(line.width + 2 * pad_x))) + 2 * margin, int(round(line_h + 2 * margin)))
    out = Image.new("RGBA", size, (0, 0, 0, 0))
    left = margin + pad_x
    base = margin + (line_h + cap) / 2
    if d.box in ("lines", "marker"):
        layer = Image.new("RGBA", size, (0, 0, 0, 0))
        ld = ImageDraw.Draw(layer)
        if d.box == "lines":
            ld.rounded_rectangle([left - pad_x, margin, left + line.width + pad_x, margin + line_h + 1], radius=cap * 0.38, fill=_rgba(box))
        else:  # a slightly uneven marker swipe through the letters
            ld.polygon([(left - cap * 0.35, base - cap * 1.12), (left + line.width + cap * 0.45, base - cap * 1.24), (left + line.width + cap * 0.3, base + cap * 0.24), (left - cap * 0.5, base + cap * 0.32)], fill=_rgba(box))
        if d.box_opacity < 1:
            layer.putalpha(layer.getchannel("A").point(lambda a: round(a * d.box_opacity)))
        out = layer

    placed: list[tuple[str | Image.Image, float, _Word]] = []
    x, n = left, 0
    bd = ImageDraw.Draw(out)
    while n < len(line.words):
        w = line.words[n]
        if d.accent_box and w.hot and not (n and line.words[n - 1].hot):  # one block behind each run of highlighted words
            m, span = n, 0.0
            while m < len(line.words) and line.words[m].hot:
                span += line.words[m].width + (line.space if m > n else 0)
                m += 1
            bd.rounded_rectangle([x - cap * 0.2, base - cap * 1.25, x + span + cap * 0.2, base + cap * 0.28], radius=cap * 0.18, fill=_rgba(d.accent))
        rx = x
        for run, rw in w.runs:
            placed.append((run, rx, w))
            rx += rw
        x += w.width + line.space
        n += 1
    words = [(run, rx, w) for run, rx, w in placed if isinstance(run, str)]

    def silhouette(dx: float, dy: float, fill, grow: int) -> Image.Image:
        layer = Image.new("RGBA", size, (0, 0, 0, 0))
        sd = ImageDraw.Draw(layer)
        for run, rx, w in words:
            sd.text((rx + dx, base + dy), run, font=w.font, fill=fill, anchor="ls", stroke_width=grow, stroke_fill=fill)
        return layer

    if d.effect == "glow":
        glow = silhouette(0, 0, _rgba(d.accent), stroke + max(2, round(line.px * 0.05)))
        glow = glow.filter(ImageFilter.GaussianBlur(max(3, line.px * 0.14)))
        out = Image.alpha_composite(Image.alpha_composite(out, glow), glow)
    if d.shadow and not (box and contrast(text_colour, "#000000") < 3):  # dark letters on a box need no shadow
        off = max(2, round(line.px * 0.06))
        out = Image.alpha_composite(out, silhouette(0, off, (0, 0, 0, 190), stroke).filter(ImageFilter.GaussianBlur(max(2, line.px * 0.09))))
    if d.effect == "block":
        depth = max(3, round(line.px * 0.1))
        for k in range(depth, 0, -1):
            out = Image.alpha_composite(out, silhouette(k * 0.6, k, _rgba(d.accent), stroke))
    draw = ImageDraw.Draw(out)
    if stroke:  # all outlines first, so a neighbour's outline never covers a letter
        for run, rx, w in words:
            if not (w.hot and d.accent_box):
                draw.text((rx, base), run, font=w.font, fill=_rgba(d.outline_color), anchor="ls", stroke_width=stroke, stroke_fill=_rgba(d.outline_color))
    graded = None
    if d.gradient:
        graded = Image.new("L", size, 0)
    gd = ImageDraw.Draw(graded) if graded is not None else None
    for run, rx, w in words:
        if gd is not None and not w.hot:
            gd.text((rx, base), run, font=w.font, fill=255, anchor="ls")
            continue
        colour = text_colour if not w.hot else (_readable_on(d.accent) if d.accent_box else hot_colour)
        draw.text((rx, base), run, font=w.font, fill=_rgba(colour), anchor="ls")
    if graded is not None:
        fill = _gradient(size, text_colour, d.gradient, base - cap, base)
        fill.putalpha(graded)
        out = Image.alpha_composite(out, fill)
    for run, rx, w in placed:
        if not isinstance(run, str):
            out.alpha_composite(run, (max(0, round(rx)), max(0, round(base - w.cap / 2 - run.height / 2))))
    if d.tilt:
        angle = d.tilt if i % 2 == 0 or d.box != "lines" else -d.tilt
        before = out.size
        out = out.rotate(angle, resample=Image.BICUBIC, expand=True)
        margin_y = margin + (out.height - before[1]) // 2
        return out, margin_y
    return out, margin


def render(text: str, design: HookDesign, width: int, height: int) -> Image.Image | None:
    """The hook as a transparent image ``width`` wide, trimmed to the block's height. None for no text."""
    d = design
    if not plain(text).strip():
        return None
    px, lines = _layout(text, d, width, height)
    if not lines:
        return None
    block = _block(lines, d, px)
    cap = max(x.cap for x in lines)
    margin = round(max(round(d.outline * px) + cap * 0.35, cap * 0.5))
    extra = round(cap * (0.4 if d.tilt else 0.0))
    size = (width, int(round(block + 2 * (margin + extra))))
    base = Image.new("RGBA", size, (0, 0, 0, 0))
    bd = ImageDraw.Draw(base)
    top = margin + extra
    kick_h = _kicker_height(d, px) if d.kicker.strip() else 0
    left_edge = width * 0.07
    widest = max(x.width for x in lines)
    if d.box == "card":
        half = widest / 2 + cap * 0.72
        cx = width / 2 if d.align == "center" else left_edge + widest / 2
        bd.rounded_rectangle([cx - half, top + kick_h - cap * 0.15, cx + half, top + block + cap * 0.15], radius=cap * 0.38, fill=_rgba(d.box_color))
    elif d.box == "bar":
        bd.rectangle([0, top - cap * 0.25, width, top + block + cap * 0.25], fill=_rgba(d.box_color))
    if d.box in ("card", "bar") and d.box_opacity < 1:
        base.putalpha(base.getchannel("A").point(lambda a: round(a * d.box_opacity)))
    out = base
    if kick_h:
        font = load_font(d.font, max(8, round(px * 0.55)))
        label = d.kicker.strip().upper()
        kcap, kw = _cap(font), font.getlength(label)
        x = (width - kw) / 2 if d.align == "center" else left_edge
        kd = ImageDraw.Draw(out)
        kd.rounded_rectangle([x - kcap * 0.6, top, x + kw + kcap * 0.6, top + kcap * 1.9], radius=kcap * 0.35, fill=_rgba(d.accent))
        kd.text((x, top + kcap * 1.45), label, font=font, fill=_rgba(_readable_on(d.accent)), anchor="ls")
    y = top + kick_h
    for i, line in enumerate(lines):
        img, m = _draw_line(line, d, i, width)
        x = round((width - img.width) / 2) if d.align == "center" else round(left_edge - (img.width - line.width) / 2)
        _paste(out, img, x, round(y - m))
        y += _line_height(line, d)
    return out


def _paste(canvas: Image.Image, img: Image.Image, x: int, y: int) -> None:
    """``alpha_composite`` that allows ``img`` to hang over the canvas edges."""
    sx, sy = max(0, -x), max(0, -y)
    w = min(img.width - sx, canvas.width - max(0, x))
    h = min(img.height - sy, canvas.height - max(0, y))
    if w > 0 and h > 0:
        canvas.alpha_composite(img, (max(0, x), max(0, y)), (sx, sy, sx + w, sy + h))


@lru_cache(maxsize=256)
def _height_cached(text: str, design_json: str, width: int, height: int) -> float:
    d = HookDesign.model_validate_json(design_json)
    px, lines = _layout(text, d, width, height)
    cap = max((x.cap for x in lines), default=0)
    return (_block(lines, d, px) + cap * 0.5) / height


def block_height(text: str, design: HookDesign, width: int = 1080, height: int = 1920) -> float:
    """The visible block's height as a fraction of the frame, for keeping it clear of the logo and captions."""
    return _height_cached(text, design.model_dump_json(), width, height)
