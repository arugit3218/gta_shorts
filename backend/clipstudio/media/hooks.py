"""Designed hook titles: the title text drawn as a picture, with a choice of fonts and looks.

The older "title text" styles are ASS subtitles, which can't draw rounded boxes, full-width bars or
highlighted words. A ``HookDesign`` is drawn here with Pillow into a transparent image the width of the
frame, which FFmpeg lays over the video. The same drawing serves the previews in the app, so what is
previewed is what is rendered.

Words wrapped in ``*stars*`` are highlighted in the accent colour.
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Literal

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
MAX_LINES = 4


class HookDesign(BaseModel):
    preset: str = Field("classic_white", max_length=40)  # which preset it started from
    font: FontKey = "tiktok"
    size: float = Field(0.032, ge=0.018, le=0.07, description="font size as a fraction of the frame height")
    color: str = Field("#111111", pattern=HEX)
    accent: str = Field("#E5242B", pattern=HEX)  # the *highlighted* words
    accent_box: bool = False  # highlight with a box behind the words instead of colouring them
    box: Literal["none", "lines", "card", "bar"] = "lines"  # one box per line, one box around all, or a full-width bar
    box_color: str = Field("#FFFFFF", pattern=HEX)
    box_opacity: float = Field(1.0, ge=0.1, le=1.0)
    outline: float = Field(0.0, ge=0, le=0.2, description="outline width as a fraction of the font size")
    outline_color: str = Field("#000000", pattern=HEX)
    shadow: bool = False
    uppercase: bool = False
    y: float | None = Field(None, ge=0.06, le=0.9)  # centre, fraction of height; None = placed clear of the logo
    whole_clip: bool = False  # stays for the whole clip instead of the first seconds


def _p(label: str, hint: str, **kw) -> dict:
    return {"label": label, "hint": hint, "design": kw}


PRESETS: dict[str, dict] = {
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
    """The hook without its highlight stars."""
    return re.sub(r"\*([^*]+)\*", r"\1", text or "")


# ---- drawing -----------------------------------------------------------------------------------
_EMOJI = re.compile("([\U0001F000-\U0001FAFF☀-➿⬀-⯿][\U0001F000-\U0001FAFF☀-➿️‍]*)")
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


def _tokens(text: str, uppercase: bool) -> list[tuple[str, bool]]:
    """(word, highlighted) pairs."""
    out: list[tuple[str, bool]] = []
    for k, part in enumerate(re.split(r"\*([^*]+)\*", text.replace("\n", " ").strip())):
        for w in part.split():
            out.append((w.upper() if uppercase else w, k % 2 == 1))
    return out


class _Word:
    def __init__(self, word: str, hot: bool, font, cap: float):
        self.hot = hot
        self.runs: list[tuple[str | Image.Image, float]] = []
        for k, run in enumerate(_EMOJI.split(word)):
            if not run:
                continue
            if k % 2:
                img = _emoji(run, max(4, round(cap * 1.35)))
                if img is not None:
                    self.runs.append((img, img.width))
            else:
                run = run.replace("️", "").replace("‍", "")
                if run:
                    self.runs.append((run, font.getlength(run)))
        self.width = sum(w for _, w in self.runs)


def _wrap(words: list[_Word], space: float, max_w: float) -> list[list[_Word]]:
    lines: list[list[_Word]] = [[]]
    used = 0.0
    for w in words:
        extra = w.width + (space if lines[-1] else 0)
        if lines[-1] and used + extra > max_w:
            lines.append([])
            used, extra = 0.0, w.width
        lines[-1].append(w)
        used += extra
    return lines


def _layout(text: str, d: HookDesign, width: int, height: int):
    """Words broken into balanced lines, shrinking the font until they fit in MAX_LINES and the frame."""
    px = max(10, round(d.size * height))
    max_w = width * (0.90 if d.box == "bar" else 0.82)
    while True:
        font = load_font(d.font, px)
        cap = float(-font.getbbox("H", anchor="ls")[1])
        words = [w for w in (_Word(t, hot, font, cap) for t, hot in _tokens(text, d.uppercase)) if w.runs]
        space = font.getlength(" ")
        lines = _wrap(words, space, max_w - cap * 1.2)
        widest = max((w.width for w in words), default=0)
        if (len(lines) <= MAX_LINES and widest <= max_w - cap * 1.2) or px <= 12:
            break
        px = max(12, int(px * 0.92))
    if len(lines) > 1:  # the narrowest width with the same number of lines gives even lines
        lo, hi = widest, max_w - cap * 1.2
        for _ in range(12):
            mid = (lo + hi) / 2
            if len(_wrap(words, space, mid)) > len(lines):
                lo = mid
            else:
                hi = mid
        lines = _wrap(words, space, hi)
    return font, px, cap, space, lines


def _rgba(colour: str, alpha: float = 1.0) -> tuple[int, int, int, int]:
    h = colour.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), round(255 * alpha)


def _readable_on(colour: str) -> str:
    r, g, b, _ = _rgba(colour)
    return "#111111" if 0.299 * r + 0.587 * g + 0.114 * b > 150 else "#FFFFFF"


def render(text: str, design: HookDesign, width: int, height: int) -> Image.Image | None:
    """The hook as a transparent image ``width`` wide, trimmed to the block's height. None for no text."""
    if not plain(text).strip():
        return None
    font, px, cap, space, lines = _layout(text, design, width, height)
    if not any(lines):
        return None
    line_h = cap * (1.95 if design.box == "lines" else 1.65)
    stroke = round(design.outline * px)
    pad_x = cap * 0.6
    margin = round(max(stroke + cap * 0.35, cap * 0.5))  # room for outline, shadow, box padding
    block = line_h * len(lines)
    size = (width, int(round(block + 2 * margin)))
    widths = [sum(w.width for w in ln) + space * (len(ln) - 1) for ln in lines]

    boxes = Image.new("RGBA", size, (0, 0, 0, 0))
    bd = ImageDraw.Draw(boxes)
    fill = _rgba(design.box_color)
    radius = cap * 0.38
    if design.box == "lines":
        for k, lw in enumerate(widths):
            top = margin + k * line_h
            bd.rounded_rectangle([width / 2 - lw / 2 - pad_x, top, width / 2 + lw / 2 + pad_x, top + line_h + 1], radius=radius, fill=fill)
    elif design.box == "card":
        half = max(widths) / 2 + pad_x * 1.2
        bd.rounded_rectangle([width / 2 - half, margin - cap * 0.15, width / 2 + half, margin + block + cap * 0.15], radius=radius, fill=fill)
    elif design.box == "bar":
        bd.rectangle([0, margin - cap * 0.25, width, margin + block + cap * 0.25], fill=fill)
    if design.box_opacity < 1:
        boxes.putalpha(boxes.getchannel("A").point(lambda a: round(a * design.box_opacity)))

    # where every run goes
    placed: list[tuple[str | Image.Image, float, float, bool]] = []
    ad = ImageDraw.Draw(boxes)
    for k, (line, lw) in enumerate(zip(lines, widths)):
        x = width / 2 - lw / 2
        base = margin + k * line_h + (line_h + cap) / 2
        n = 0
        while n < len(line):
            w = line[n]
            if design.accent_box and w.hot:  # one block behind each run of highlighted words
                m, span = n, 0.0
                while m < len(line) and line[m].hot:
                    span += line[m].width + (space if m > n else 0)
                    m += 1
                ad.rounded_rectangle([x - cap * 0.2, base - cap * 1.25, x + span + cap * 0.2, base + cap * 0.28], radius=cap * 0.18, fill=_rgba(design.accent))
            rx = x
            for run, rw in w.runs:
                placed.append((run, rx, base, w.hot))
                rx += rw
            x += w.width + space
            n += 1

    out = boxes
    if design.shadow:
        layer = Image.new("RGBA", size, (0, 0, 0, 0))
        sd = ImageDraw.Draw(layer)
        off = max(2, round(px * 0.06))
        for run, x, base, _ in placed:
            if isinstance(run, str):
                sd.text((x, base + off), run, font=font, fill=(0, 0, 0, 190), anchor="ls", stroke_width=stroke, stroke_fill=(0, 0, 0, 190))
        out = Image.alpha_composite(out, layer.filter(ImageFilter.GaussianBlur(max(2, px * 0.09))))
    draw = ImageDraw.Draw(out)
    if stroke:  # all outlines first, so a neighbour's outline never covers a letter
        for run, x, base, hot in placed:
            if isinstance(run, str) and not (hot and design.accent_box):
                draw.text((x, base), run, font=font, fill=_rgba(design.outline_color), anchor="ls", stroke_width=stroke, stroke_fill=_rgba(design.outline_color))
    for run, x, base, hot in placed:
        if isinstance(run, str):
            colour = design.color if not hot else (_readable_on(design.accent) if design.accent_box else design.accent)
            draw.text((x, base), run, font=font, fill=_rgba(colour), anchor="ls")
        else:
            out.alpha_composite(run, (max(0, round(x)), max(0, round(base - cap / 2 - run.height / 2))))
    return out


@lru_cache(maxsize=256)
def _height_cached(text: str, design_json: str, width: int, height: int) -> float:
    d = HookDesign.model_validate_json(design_json)
    font, px, cap, _, lines = _layout(text, d, width, height)
    return (cap * (1.95 if d.box == "lines" else 1.65) * len(lines) + cap * 0.5) / height


def block_height(text: str, design: HookDesign, width: int = 1080, height: int = 1920) -> float:
    """The visible block's height as a fraction of the frame, for keeping it clear of the logo and captions."""
    return _height_cached(text, design.model_dump_json(), width, height)
