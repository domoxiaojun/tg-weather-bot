"""Dark frosted-glass 2x supersampled rendering primitives for weather charts.

All charts render onto an internal 3240x2160 RGBA canvas (2x supersampled)
and downsample via LANCZOS to 1620x1080 RGB PNG bytes. Zero external browser
or Cairo dependencies are required.
"""

from __future__ import annotations

import glob
import io
import math
import os
import struct
import threading
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from typing import Literal, cast

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

RGBColor = tuple[int, int, int]
RGBAColor = tuple[int, int, int, int]
FontType = ImageFont.FreeTypeFont | ImageFont.ImageFont
TextAnchor = Literal["lt", "mt", "rt", "lm", "mm", "rm", "lb", "mb", "rb"]
LegendStyle = Literal["line", "dashed", "dot", "pill", "rain_icon"]

LOGICAL_W = 1620
LOGICAL_H = 1080
SCALE = 2
CANVAS_W = LOGICAL_W * SCALE
CANVAS_H = LOGICAL_H * SCALE

# Global Dark Frosted-Glass Ink Palette
INK_PRIMARY: RGBColor = (248, 250, 252)    # #F8FAFC
INK_SECONDARY: RGBColor = (196, 210, 232)  # #C4D2E8
INK_MUTED: RGBColor = (132, 150, 178)      # #8496B2
GRID_LINE: RGBAColor = (255, 255, 255, 22)
GRID_LINE_SOFT: RGBAColor = (255, 255, 255, 14)
DAY_DIVIDER: RGBAColor = (255, 255, 255, 38)
NIGHT_BAND: RGBAColor = (8, 13, 30, 56)

_BUNDLED_FONT_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "resources",
    "fonts",
)

_SYSTEM_FONT_CANDIDATES: tuple[tuple[str, str], ...] = (
    (
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    ),
    (
        "/usr/share/fonts/opentype/noto/NotoSansCJKsc-Regular.otf",
        "/usr/share/fonts/opentype/noto/NotoSansCJKsc-Bold.otf",
    ),
    (
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
    ),
    (
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
    ),
    (
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/PingFang.ttc",
    ),
    (
        "/System/Library/Fonts/STHeiti Medium.ttc",
        "/System/Library/Fonts/STHeiti Medium.ttc",
    ),
    (
        "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
        "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    ),
    (
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    ),
    (
        "/usr/share/fonts/wenquanyi/wqy-zenhei/wqy-zenhei.ttc",
        "/usr/share/fonts/wenquanyi/wqy-zenhei/wqy-zenhei.ttc",
    ),
)


def _read_sfnt_cmap_codepoints(data: bytes, font_offset: int) -> frozenset[int]:
    """Parse TrueType/OpenType ``cmap`` (format 12 or format 4) without external deps."""
    if font_offset + 12 > len(data):
        return frozenset()
    num_tables: int = struct.unpack_from(">H", data, font_offset + 4)[0]
    cmap_offset: int | None = None
    record_base = font_offset + 12
    for index in range(num_tables):
        pos = record_base + index * 16
        if pos + 16 > len(data):
            break
        if data[pos:pos + 4] == b"cmap":
            cmap_offset = struct.unpack_from(">I", data, pos + 8)[0]
            break
    if cmap_offset is None or cmap_offset + 4 > len(data):
        return frozenset()

    num_subtables: int = struct.unpack_from(">H", data, cmap_offset + 2)[0]
    best_fmt12: int | None = None
    best_fmt4: int | None = None
    for index in range(num_subtables):
        rec = cmap_offset + 4 + index * 8
        if rec + 8 > len(data):
            break
        platform_id, encoding_id, rel_offset = struct.unpack_from(">HHI", data, rec)
        sub = cmap_offset + rel_offset
        if sub + 2 > len(data):
            continue
        fmt: int = struct.unpack_from(">H", data, sub)[0]
        is_unicode = platform_id == 0 or (platform_id == 3 and encoding_id in (1, 10))
        if not is_unicode:
            continue
        if fmt == 12 and best_fmt12 is None:
            best_fmt12 = sub
        elif fmt == 4 and best_fmt4 is None:
            best_fmt4 = sub

    codepoints: set[int] = set()
    if best_fmt12 is not None and best_fmt12 + 16 <= len(data):
        num_groups: int = struct.unpack_from(">I", data, best_fmt12 + 12)[0]
        pos = best_fmt12 + 16
        for _ in range(num_groups):
            if pos + 12 > len(data):
                break
            start_cp, end_cp, start_gid = struct.unpack_from(">III", data, pos)
            pos += 12
            if end_cp >= start_cp and end_cp <= 0x10FFFF:
                # Guard against corrupt ranges while covering full Unicode planes.
                if start_gid > 0:
                    codepoints.update(range(start_cp, end_cp + 1))
                elif end_cp > start_cp:
                    codepoints.update(range(start_cp + 1, end_cp + 1))
        if codepoints:
            return frozenset(codepoints)

    if best_fmt4 is not None and best_fmt4 + 14 <= len(data):
        seg_count_x2: int = struct.unpack_from(">H", data, best_fmt4 + 6)[0]
        seg_count = seg_count_x2 // 2
        end_codes_off = best_fmt4 + 14
        start_codes_off = end_codes_off + seg_count_x2 + 2
        id_delta_off = start_codes_off + seg_count_x2
        id_range_off = id_delta_off + seg_count_x2
        if id_range_off + seg_count_x2 > len(data):
            return frozenset()
        for index in range(seg_count):
            end_cp: int = struct.unpack_from(">H", data, end_codes_off + index * 2)[0]
            start_cp: int = struct.unpack_from(">H", data, start_codes_off + index * 2)[0]
            if start_cp == 0xFFFF and end_cp == 0xFFFF:
                break
            id_delta: int = struct.unpack_from(">h", data, id_delta_off + index * 2)[0]
            range_word_pos = id_range_off + index * 2
            range_offset: int = struct.unpack_from(">H", data, range_word_pos)[0]
            if range_offset == 0:
                for cp in range(start_cp, end_cp + 1):
                    if ((cp + id_delta) & 0xFFFF) != 0:
                        codepoints.add(cp)
            else:
                for cp in range(start_cp, end_cp + 1):
                    glyph_pos = range_word_pos + range_offset + (cp - start_cp) * 2
                    if glyph_pos + 2 > len(data):
                        break
                    gid: int = struct.unpack_from(">H", data, glyph_pos)[0]
                    if gid != 0 and ((gid + id_delta) & 0xFFFF) != 0:
                        codepoints.add(cp)
    return frozenset(codepoints)


def parse_font_charmap(path: str) -> frozenset[int]:
    """Return Unicode codepoints supported by a TTF, OTF, or TTC font file."""
    try:
        with open(path, "rb") as handle:
            data = handle.read()
    except OSError:
        return frozenset()
    if len(data) < 12:
        return frozenset()
    if data[:4] == b"ttcf":
        if len(data) < 16:
            return frozenset()
        first_offset: int = struct.unpack_from(">I", data, 12)[0]
        return _read_sfnt_cmap_codepoints(data, first_offset)
    return _read_sfnt_cmap_codepoints(data, 0)


@dataclass(frozen=True)
class _HaloSpec:
    cx: float
    cy: float
    radius: float
    color: RGBColor
    max_alpha: int


@dataclass(frozen=True)
class ChartAtmosphere:
    name: str
    top: RGBColor
    mid: RGBColor
    bottom: RGBColor
    accent: RGBColor
    halos: tuple[_HaloSpec, ...]


ATMOSPHERES: dict[str, ChartAtmosphere] = {
    "rain": ChartAtmosphere(
        name="rain",
        top=(7, 13, 28),      # #070D1C
        mid=(13, 25, 48),     # #0D1930
        bottom=(9, 17, 34),   # #091122
        accent=(14, 165, 233),
        halos=(
            _HaloSpec(0.84, 0.14, 0.48, (14, 165, 233), 92),
            _HaloSpec(0.20, 0.24, 0.44, (59, 130, 246), 72),
            _HaloSpec(0.56, 0.84, 0.50, (99, 102, 241), 54),
        ),
    ),
    "minutely": ChartAtmosphere(
        name="minutely",
        top=(8, 13, 31),      # #080D1F
        mid=(17, 27, 54),     # #111B36
        bottom=(10, 16, 36),  # #0A1024
        accent=(56, 189, 248),
        halos=(
            _HaloSpec(0.82, 0.16, 0.48, (56, 189, 248), 90),
            _HaloSpec(0.22, 0.72, 0.48, (129, 140, 248), 72),
            _HaloSpec(0.18, 0.18, 0.36, (37, 99, 235), 54),
        ),
    ),
    "temp": ChartAtmosphere(
        name="temp",
        top=(10, 15, 30),     # #0A0F1E
        mid=(19, 27, 50),     # #131B32
        bottom=(11, 18, 36),  # #0B1224
        accent=(249, 115, 22),
        halos=(
            _HaloSpec(0.83, 0.16, 0.48, (249, 115, 22), 88),
            _HaloSpec(0.18, 0.80, 0.48, (56, 189, 248), 74),
            _HaloSpec(0.46, 0.44, 0.44, (139, 92, 246), 44),
        ),
    ),
    "daily": ChartAtmosphere(
        name="daily",
        top=(9, 14, 28),      # #090E1C
        mid=(17, 26, 48),     # #111A30
        bottom=(10, 16, 32),  # #0A1020
        accent=(251, 146, 60),
        halos=(
            _HaloSpec(0.82, 0.18, 0.48, (251, 146, 60), 82),
            _HaloSpec(0.16, 0.76, 0.46, (56, 189, 248), 78),
            _HaloSpec(0.52, 0.22, 0.38, (99, 102, 241), 40),
        ),
    ),
    "tide": ChartAtmosphere(
        name="tide",
        top=(6, 16, 29),      # #06101D
        mid=(11, 31, 51),     # #0B1F33
        bottom=(7, 20, 35),   # #071423
        accent=(45, 212, 191),
        halos=(
            _HaloSpec(0.80, 0.18, 0.48, (45, 212, 191), 86),
            _HaloSpec(0.20, 0.78, 0.50, (2, 132, 199), 84),
            _HaloSpec(0.48, 0.20, 0.36, (56, 189, 248), 42),
        ),
    ),
    "typhoon": ChartAtmosphere(
        name="typhoon",
        top=(8, 12, 24),      # #080C18
        mid=(18, 24, 43),     # #12182B
        bottom=(9, 14, 29),   # #090E1D
        accent=(244, 63, 94),
        halos=(
            _HaloSpec(0.78, 0.24, 0.46, (244, 63, 94), 76),
            _HaloSpec(0.20, 0.78, 0.48, (14, 165, 233), 76),
            _HaloSpec(0.50, 0.50, 0.45, (59, 130, 246), 34),
        ),
    ),
}


def s(value: float) -> int:
    """Scale a logical pixel value into 2x canvas pixels."""
    return int(round(value * SCALE))


def sf(value: float) -> float:
    """Scale a logical float value into 2x canvas floating coordinates."""
    return value * SCALE


def lerp_color(c0: RGBColor, c1: RGBColor, t: float) -> RGBColor:
    """Linearly interpolate between two RGB colors."""
    u = max(0.0, min(1.0, float(t)))
    return (
        int(round(c0[0] + (c1[0] - c0[0]) * u)),
        int(round(c0[1] + (c1[1] - c0[1]) * u)),
        int(round(c0[2] + (c1[2] - c0[2]) * u)),
    )


def sample_gradient(stops: Sequence[RGBColor], t: float) -> RGBColor:
    """Sample a multi-stop linear color gradient at t in [0, 1]."""
    if len(stops) == 1:
        return stops[0]
    u = max(0.0, min(1.0, float(t))) * (len(stops) - 1)
    idx = min(len(stops) - 2, int(u))
    return lerp_color(stops[idx], stops[idx + 1], u - idx)


def discover_bundled_font_pair() -> tuple[str, str] | None:
    """Discover the bundled rounded CJK Regular/Bold font pair if present."""
    if not os.path.isdir(_BUNDLED_FONT_DIR):
        return None
    files: list[str] = []
    for pattern in ("*.otf", "*.ttf", "*.ttc"):
        files.extend(glob.glob(os.path.join(_BUNDLED_FONT_DIR, pattern)))
    if not files:
        return None

    def _match(keywords: Sequence[str]) -> str | None:
        for path in sorted(files):
            lower = os.path.basename(path).lower()
            if any(key in lower for key in keywords):
                return path
        return None

    regular = _match(("regular", "normal", "-r.", "book", "medium"))
    bold = _match(("bold", "heavy", "-b.", "black"))
    if regular is None and bold is None:
        regular = bold = sorted(files)[0]
    elif regular is None:
        regular = bold
    elif bold is None:
        bold = regular
    assert regular is not None and bold is not None
    return (regular, bold)


@lru_cache(maxsize=1)
def _font_paths() -> tuple[str | None, str | None, str | None, str | None]:
    """Return (primary_reg, primary_bold, fallback_reg, fallback_bold)."""
    bundled = discover_bundled_font_pair()
    system_pair: tuple[str, str] | None = None
    for reg, bold in _SYSTEM_FONT_CANDIDATES:
        if os.path.exists(reg):
            system_pair = (reg, bold if os.path.exists(bold) else reg)
            break
    if bundled is not None:
        fb_reg, fb_bold = system_pair if system_pair is not None else (None, None)
        return (bundled[0], bundled[1], fb_reg, fb_bold)
    if system_pair is not None:
        return (system_pair[0], system_pair[1], None, None)
    return (None, None, None, None)


def pillow_font_status() -> tuple[str | None, str | None, str | None]:
    """Return (primary_regular, primary_bold, fallback_regular) resolved for Pillow."""
    prim_reg, prim_bold, fb_reg, _fb_bold = _font_paths()
    return (prim_reg, prim_bold, fb_reg)


@lru_cache(maxsize=8)
def _font_charmap(path: str) -> frozenset[int]:
    return parse_font_charmap(path)


_THREAD_LOCAL = threading.local()
_THREAD_FONT_CACHE_MAX = 64


def _thread_font_cache() -> dict[tuple[str | None, int], FontType]:
    cache_map = cast(dict[tuple[str | None, int], FontType] | None, getattr(_THREAD_LOCAL, "fonts", None))
    if cache_map is None:
        cache_map = {}
        _THREAD_LOCAL.fonts = cache_map
    return cache_map


def _thread_measure_draw() -> ImageDraw.ImageDraw:
    draw = cast(ImageDraw.ImageDraw | None, getattr(_THREAD_LOCAL, "measure_draw", None))
    if draw is None:
        draw = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
        _THREAD_LOCAL.measure_draw = draw
    return draw


def _load_pil_font(path: str | None, pixel_size: int) -> FontType:
    """Load a per-thread FreeTypeFont instance to avoid cross-thread FT_Face races."""
    key = (path, max(1, pixel_size))
    cache_map = _thread_font_cache()
    cached = cache_map.get(key)
    if cached is not None:
        return cached
    font: FontType
    if path and os.path.exists(path):
        try:
            font = ImageFont.truetype(path, size=key[1])
        except OSError:
            font = ImageFont.load_default()
    else:
        font = ImageFont.load_default()
    if len(cache_map) >= _THREAD_FONT_CACHE_MAX:
        _ = cache_map.pop(next(iter(cache_map)), None)
    cache_map[key] = font
    return font


def _split_glyph_runs(text: str, *, bold: bool) -> list[tuple[str, str | None]]:
    """Split text into contiguous runs supported by primary vs fallback font."""
    prim_reg, prim_bold, fb_reg, fb_bold = _font_paths()
    primary = prim_bold if bold else prim_reg
    fallback = fb_bold if bold else fb_reg
    if not text:
        return []
    if primary is None or fallback is None or primary == fallback:
        return [(text, primary)]

    charmap = _font_charmap(primary)
    if not charmap:
        return [(text, primary)]

    runs: list[tuple[str, str | None]] = []
    cur_chars: list[str] = []
    cur_use_primary: bool | None = None
    for ch in text:
        code = ord(ch)
        use_primary = (code in charmap) or ch.isspace()
        if cur_use_primary is None:
            cur_use_primary = use_primary
            cur_chars.append(ch)
        elif use_primary == cur_use_primary:
            cur_chars.append(ch)
        else:
            runs.append(("".join(cur_chars), primary if cur_use_primary else fallback))
            cur_chars = [ch]
            cur_use_primary = use_primary
    if cur_chars and cur_use_primary is not None:
        runs.append(("".join(cur_chars), primary if cur_use_primary else fallback))
    return runs


def _measure_runs(
    draw: ImageDraw.ImageDraw,
    runs: Sequence[tuple[str, str | None]],
    pixel_size: int,
) -> tuple[int, int, int, int]:
    """Return (width, height, ascent_top, descent_bottom) using baseline alignment."""
    if not runs:
        return (0, 0, 0, 0)
    total_w = 0.0
    min_top = 0.0
    max_bottom = 0.0
    for idx, (chunk, path) in enumerate(runs):
        font = _load_pil_font(path, pixel_size)
        # Anchor "ls" measures relative to alphabetic baseline.
        left, top, right, bottom = draw.textbbox((0.0, 0.0), chunk, font=font, anchor="ls")
        if idx == 0:
            min_top = float(top)
            max_bottom = float(bottom)
        else:
            min_top = min(min_top, float(top))
            max_bottom = max(max_bottom, float(bottom))
        adv = float(draw.textlength(chunk, font=font))
        total_w += max(adv, float(right - left))
    return (
        int(math.ceil(total_w)),
        max(1, int(math.ceil(max_bottom - min_top))),
        int(math.floor(min_top)),
        int(math.ceil(max_bottom)),
    )


def measure_text(text: str, size: float, *, bold: bool = False) -> tuple[int, int]:
    """Measure rendered pixel (width, height) in 2x canvas pixels."""
    if not text:
        return (0, 0)
    pixel_size = s(size)
    runs = _split_glyph_runs(text, bold=bold)
    w, h, _, _ = _measure_runs(_thread_measure_draw(), runs, pixel_size)
    return (w, h)


def draw_text(
    canvas: Image.Image,
    x: float,
    y: float,
    text: str,
    size: float,
    color: RGBColor | RGBAColor,
    *,
    bold: bool = False,
    anchor: TextAnchor = "lt",
) -> tuple[int, int]:
    """Draw anti-aliased text with automatic per-glyph fallback alignment.

    Coordinates ``(x, y)`` are in 2x canvas pixels; ``size`` is logical pt/px.
    """
    if not text:
        return (0, 0)
    pixel_size = s(size)
    runs = _split_glyph_runs(text, bold=bold)
    draw = ImageDraw.Draw(canvas)
    w, h, min_top, max_bottom = _measure_runs(draw, runs, pixel_size)

    horiz, vert = anchor[0], anchor[1]
    if horiz == "l":
        start_x = float(x)
    elif horiz == "m":
        start_x = float(x) - w / 2.0
    else:
        start_x = float(x) - w

    # Visual box relative to baseline is [min_top, max_bottom]
    if vert == "t":
        baseline_y = float(y) - min_top
    elif vert == "m":
        baseline_y = float(y) - (min_top + max_bottom) / 2.0
    else:
        baseline_y = float(y) - max_bottom

    fill: RGBAColor = color if len(color) == 4 else (*color, 255)
    cur_x = start_x
    for chunk, path in runs:
        font = _load_pil_font(path, pixel_size)
        draw.text((cur_x, baseline_y), chunk, font=font, fill=fill, anchor="ls")
        cur_x += float(draw.textlength(chunk, font=font))
    return (w, h)


@lru_cache(maxsize=8)
def _cached_backdrop(atmosphere_name: str) -> Image.Image:
    atmo = ATMOSPHERES.get(atmosphere_name, ATMOSPHERES["rain"])
    # Compute smooth backdrop at 1/4 resolution (810x540) then BICUBIC upscale:
    # cached per atmosphere so repeated renders skip NumPy + upscale completely.
    bw, bh = CANVAS_W // 4, CANVAS_H // 4
    yy = np.linspace(0.0, 1.0, bh, dtype=np.float32)[:, None, None]
    c_top = np.array(atmo.top, dtype=np.float32)[None, None, :]
    c_mid = np.array(atmo.mid, dtype=np.float32)[None, None, :]
    c_bot = np.array(atmo.bottom, dtype=np.float32)[None, None, :]

    upper_t = np.clip(yy * 2.0, 0.0, 1.0)
    lower_t = np.clip((yy - 0.5) * 2.0, 0.0, 1.0)
    base_upper = c_top * (1.0 - upper_t) + c_mid * upper_t
    base_lower = c_mid * (1.0 - lower_t) + c_bot * lower_t
    rgb = np.where(yy <= 0.5, base_upper, base_lower)
    rgb = np.broadcast_to(rgb, (bh, bw, 3)).copy()

    grid_y, grid_x = np.ogrid[0:bh, 0:bw]
    for halo in atmo.halos:
        cx = halo.cx * bw
        cy = halo.cy * bh
        rad = max(1.0, halo.radius * max(bw, bh))
        dist = np.sqrt((grid_x - cx) ** 2 + (grid_y - cy) ** 2)
        norm = np.clip(1.0 - dist / rad, 0.0, 1.0)
        strength = (np.power(norm, 2.15) * (halo.max_alpha / 255.0))[..., None]
        halo_col = np.array(halo.color, dtype=np.float32)[None, None, :]
        rgb = rgb * (1.0 - strength) + halo_col * strength

    # Subtle radial vignette for edge depth
    nx = (grid_x / max(1, bw - 1) - 0.5) * 2.0
    ny = (grid_y / max(1, bh - 1) - 0.5) * 2.0
    vignette = 1.0 - np.clip((nx ** 2 + ny ** 2) - 0.45, 0.0, 1.2) * 0.16
    rgb *= vignette[..., None]

    # Subtle deterministic dither suppresses 8-bit banding while staying PNG-friendly.
    rng = np.random.default_rng(42)
    noise = rng.uniform(-0.4, 0.4, size=(bh, bw, 3)).astype(np.float32)
    rgb = np.clip(rgb + noise, 0.0, 255.0).astype(np.uint8)
    alpha = np.full((bh, bw, 1), 255, dtype=np.uint8)
    small = Image.fromarray(np.concatenate([rgb, alpha], axis=2), mode="RGBA")
    return small.resize((CANVAS_W, CANVAS_H), Image.Resampling.BICUBIC)


@lru_cache(maxsize=8)
def _cached_scene_backdrop(
    atmosphere_name: str,
    panel_box: tuple[float, float, float, float],
) -> Image.Image:
    """Pre-render static atmospheric backdrop + main frosted glass panel once per atmosphere."""
    canvas = _cached_backdrop(atmosphere_name).copy()
    panel_px = (
        sf(panel_box[0]),
        sf(panel_box[1]),
        sf(panel_box[2]),
        sf(panel_box[3]),
    )
    draw_glass_panel(
        canvas,
        panel_px,
        radius=26,
        tint=(15, 24, 44, 134),
        blur_radius=24,
        border_color=(255, 255, 255, 42),
        top_highlight=(255, 255, 255, 112),
        shadow=True,
    )
    return canvas


def create_scene_backdrop(
    atmosphere_name: str,
    panel_box: tuple[float, float, float, float],
) -> Image.Image:
    """Return a mutable copy of the cached backdrop with its frosted main glass panel."""
    return _cached_scene_backdrop(atmosphere_name, panel_box).copy()


def create_backdrop(atmosphere_name: str) -> Image.Image:
    """Return a mutable copy of the cached deep atmospheric gradient backdrop."""
    return _cached_backdrop(atmosphere_name).copy()


@contextmanager
def alpha_overlay(
    canvas: Image.Image,
    box: tuple[float, float, float, float],
) -> Generator[tuple[ImageDraw.ImageDraw, int, int], None, None]:
    """Allocate a tight RGBA patch for ``box``, yield ``(draw, x0, y0)``, and composite.

    Pillow's ``ImageDraw.Draw(rgba_img, "RGBA")`` overwrites alpha channels on
    RGBA canvases rather than blending; compositing a tight region patch gives
    true alpha blending at a fraction of full-canvas memory.
    """
    x0 = max(0, int(math.floor(box[0])))
    y0 = max(0, int(math.floor(box[1])))
    x1 = min(canvas.width, int(math.ceil(box[2])) + 1)
    y1 = min(canvas.height, int(math.ceil(box[3])) + 1)
    w = max(1, x1 - x0)
    h = max(1, y1 - y0)
    patch = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(patch)
    yield draw, x0, y0
    canvas.alpha_composite(patch, dest=(x0, y0))


def rounded_mask(size: tuple[int, int], radius: int) -> Image.Image:
    mask = Image.new("L", size, 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (0, 0, size[0] - 1, size[1] - 1),
        radius=max(0, radius),
        fill=255,
    )
    return mask


def top_rounded_mask(size: tuple[int, int], radius: int) -> Image.Image:
    """Mask with rounded top corners and a flat bottom edge."""
    w, h = size
    r = min(max(0, radius), w // 2, h)
    mask = Image.new("L", (w, h), 0)
    draw = ImageDraw.Draw(mask)
    if r <= 1 or h <= r:
        draw.rounded_rectangle((0, 0, w - 1, h - 1), radius=min(r, h // 2), fill=255)
        return mask
    draw.rounded_rectangle((0, 0, w - 1, h - 1), radius=r, fill=255)
    draw.rectangle((0, h - r, w - 1, h - 1), fill=255)
    return mask


def draw_glass_panel(
    canvas: Image.Image,
    box: tuple[float, float, float, float],
    *,
    radius: float = 24,
    tint: RGBAColor = (18, 28, 48, 138),
    blur_radius: float = 22,
    border_color: RGBAColor = (255, 255, 255, 42),
    top_highlight: RGBAColor | None = (255, 255, 255, 108),
    shadow: bool = True,
) -> None:
    """Composite a true frosted-glass card onto ``canvas``."""
    x0 = max(0, int(round(box[0])))
    y0 = max(0, int(round(box[1])))
    x1 = min(canvas.width, int(round(box[2])))
    y1 = min(canvas.height, int(round(box[3])))
    w = x1 - x0
    h = y1 - y0
    if w <= 4 or h <= 4:
        return

    rad = min(s(radius), w // 2, h // 2)
    # Gaussian blur is low-pass; blurring large panels at 1/4 scale is visually
    # identical while cutting blur + resize work by ~4x.
    blur_div = 4 if (w >= 400 or h >= 400) else 2

    if shadow:
        pad = s(22)
        sx0 = max(0, x0 - pad)
        sy0 = max(0, y0 - pad)
        sx1 = min(canvas.width, x1 + pad)
        sy1 = min(canvas.height, y1 + pad + s(8))
        sw, sh = sx1 - sx0, sy1 - sy0
        sh_div = 4 if (sw >= 400 or sh >= 400) else 2
        small_w, small_h = max(2, sw // sh_div), max(2, sh // sh_div)
        small_sh = Image.new("RGBA", (small_w, small_h), (0, 0, 0, 0))
        sh_draw = ImageDraw.Draw(small_sh)
        sh_draw.rounded_rectangle(
            (
                (x0 - sx0) / sh_div,
                (y0 - sy0 + s(6)) / sh_div,
                (x1 - sx0) / sh_div,
                (y1 - sy0 + s(6)) / sh_div,
            ),
            radius=max(1, rad // sh_div),
            fill=(2, 6, 18, 92),
        )
        small_sh = small_sh.filter(ImageFilter.GaussianBlur(radius=max(1.0, s(16) / sh_div)))
        sh_layer = small_sh.resize((sw, sh), Image.Resampling.BILINEAR)
        canvas.alpha_composite(sh_layer, dest=(sx0, sy0))

    # Blur background slice at reduced scale for fast, creamy glass diffusion
    region = canvas.crop((x0, y0, x1, y1))
    if blur_radius > 0:
        down = region.resize((max(2, w // blur_div), max(2, h // blur_div)), Image.Resampling.BILINEAR)
        blurred = down.filter(ImageFilter.GaussianBlur(radius=max(1.0, sf(blur_radius) / blur_div)))
        frosted = blurred.resize((w, h), Image.Resampling.BILINEAR)
    else:
        frosted = region

    tint_layer = Image.new("RGBA", (w, h), tint)
    glass = Image.alpha_composite(frosted, tint_layer)
    mask = rounded_mask((w, h), radius=rad)
    glass.putalpha(mask)
    canvas.alpha_composite(glass, dest=(x0, y0))

    # Crisp glass rim + specular top edge highlight drawn on the region slice
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    od.rounded_rectangle(
        (0, 0, w - 1, h - 1),
        radius=rad,
        outline=border_color,
        width=max(2, s(1.2)),
    )
    if top_highlight is not None and w > rad * 2 + 12:
        hl_w = w - 2 * rad
        hl_xs = np.linspace(-1.0, 1.0, max(1, hl_w), dtype=np.float32)
        fade = np.power(np.clip(1.0 - hl_xs ** 2, 0.0, 1.0), 0.7)
        hl_arr = np.zeros((max(2, s(1.6)), hl_w, 4), dtype=np.uint8)
        hl_arr[..., 0] = top_highlight[0]
        hl_arr[..., 1] = top_highlight[1]
        hl_arr[..., 2] = top_highlight[2]
        hl_arr[..., 3] = (fade * top_highlight[3]).astype(np.uint8)[None, :]
        hl_img = Image.fromarray(hl_arr, mode="RGBA")
        overlay.alpha_composite(hl_img, dest=(rad, 1))
    canvas.alpha_composite(overlay, dest=(x0, y0))


def draw_header(
    canvas: Image.Image,
    *,
    kicker: str,
    title: str,
    subtitle: str,
    metrics: Sequence[tuple[str, str, RGBColor | None]],
    accent_color: RGBColor,
) -> float:
    """Draw modern header with left editorial title and right frosted KPI cards.

    Returns the Y coordinate (2x canvas px) right below the header block.
    """
    margin_x = s(76)
    top_y = s(52)

    # Kicker with subtle glowing dot
    dot_r = s(4.5)
    dot_cx = margin_x + dot_r
    dot_cy = top_y + s(10)
    draw_glow_dot(canvas, dot_cx, dot_cy, 4.5, accent_color, ring_color=None, halo_alpha=110)
    _ = draw_text(
        canvas,
        margin_x + s(18),
        top_y,
        kicker,
        15,
        INK_SECONDARY,
        bold=True,
        anchor="lt",
    )

    # Main Title + Subtitle
    title_y = top_y + s(27)
    _ = draw_text(canvas, margin_x, title_y, title, 36, INK_PRIMARY, bold=True, anchor="lt")
    if subtitle:
        _ = draw_text(canvas, margin_x, title_y + s(50), subtitle, 17, INK_MUTED, bold=False, anchor="lt")

    # Right KPI Frosted Mini Cards (measured dynamically so separators/text never collide)
    visible = list(metrics[:2])
    if visible:
        card_pad_x = s(22)
        card_pad_y = s(14)
        card_gap = s(16)
        min_card_w = s(144)
        specs: list[tuple[str, str, RGBColor, int]] = []
        for label, value, val_color in visible:
            lw, _ = measure_text(label, 14, bold=False)
            vw, _ = measure_text(value, 28, bold=True)
            cw = max(min_card_w, max(lw, vw) + 2 * card_pad_x)
            specs.append((label, value, val_color or INK_PRIMARY, cw))

        total_w = sum(item[3] for item in specs) + card_gap * (len(specs) - 1)
        cur_x = CANVAS_W - margin_x - total_w
        card_y0 = top_y + s(4)
        card_h = s(94)
        for label, value, val_color, cw in specs:
            draw_glass_panel(
                canvas,
                (cur_x, card_y0, cur_x + cw, card_y0 + card_h),
                radius=18,
                tint=(22, 34, 60, 145),
                blur_radius=18,
                border_color=(255, 255, 255, 46),
                top_highlight=(255, 255, 255, 95),
                shadow=True,
            )
            _ = draw_text(
                canvas,
                cur_x + card_pad_x,
                card_y0 + card_pad_y,
                label,
                14,
                INK_MUTED,
                bold=False,
                anchor="lt",
            )
            _ = draw_text(
                canvas,
                cur_x + card_pad_x,
                card_y0 + card_h - card_pad_y,
                value,
                28,
                val_color,
                bold=True,
                anchor="lb",
            )
            cur_x += cw + card_gap

    return float(s(176))


def draw_footer(
    canvas: Image.Image,
    text: str,
    legend_items: Sequence[tuple[LegendStyle, RGBColor, str]] = (),
) -> None:
    """Draw footer caption on the left and clean legend items on the right."""
    margin_x = s(76)
    cy = CANVAS_H - s(46)
    if text:
        _ = draw_text(canvas, margin_x, cy, text, 15, INK_MUTED, bold=False, anchor="lm")

    if not legend_items:
        return

    draw = ImageDraw.Draw(canvas)
    item_gap = s(24)
    swatch_w = s(28)
    swatch_text_gap = s(10)

    measured: list[tuple[LegendStyle, RGBColor, str, int, int]] = []
    for style, color, label in legend_items:
        tw, _ = measure_text(label, 15, bold=False)
        sw = s(18) if style in ("dot", "rain_icon") else swatch_w
        measured.append((style, color, label, sw, tw))

    total_w = sum(sw + swatch_text_gap + tw for _, _, _, sw, tw in measured) + item_gap * (len(measured) - 1)
    cur_x = float(CANVAS_W - margin_x - total_w)

    for style, color, label, sw, tw in measured:
        if style == "line":
            draw_rounded_segment(draw, (cur_x, cy), (cur_x + sw, cy), s(4), (*color, 245))
        elif style == "dashed":
            draw_dashed_line(draw, (cur_x, cy), (cur_x + sw, cy), (*color, 230), s(3), dash=s(6), gap=s(5))
        elif style == "dot":
            r = s(6)
            draw.ellipse((cur_x + sw / 2 - r, cy - r, cur_x + sw / 2 + r, cy + r), fill=(*color, 255))
        elif style == "pill":
            draw.rounded_rectangle(
                (cur_x, cy - s(6), cur_x + sw, cy + s(6)),
                radius=s(6),
                fill=(*color, 235),
            )
        elif style == "rain_icon":
            draw_droplet_glyph(draw, cur_x + sw / 2, cy, s(16), (*color, 255))

        _ = draw_text(
            canvas,
            cur_x + sw + swatch_text_gap,
            cy,
            label,
            15,
            INK_SECONDARY,
            bold=False,
            anchor="lm",
        )
        cur_x += sw + swatch_text_gap + tw + item_gap


def draw_rounded_segment(
    draw: ImageDraw.ImageDraw,
    p0: tuple[float, float],
    p1: tuple[float, float],
    width: float,
    fill: RGBColor | RGBAColor,
) -> None:
    w = max(1, int(round(width)))
    draw.line([p0, p1], fill=fill, width=w)
    r = w / 2.0
    for px, py in (p0, p1):
        draw.ellipse((px - r, py - r, px + r, py + r), fill=fill)


def draw_dashed_line(
    draw: ImageDraw.ImageDraw,
    p0: tuple[float, float],
    p1: tuple[float, float],
    color: RGBColor | RGBAColor,
    width: float,
    *,
    dash: float = 16.0,
    gap: float = 12.0,
) -> None:
    dx = p1[0] - p0[0]
    dy = p1[1] - p0[1]
    dist = math.hypot(dx, dy)
    if dist < 1e-3:
        return
    ux, uy = dx / dist, dy / dist
    pos = 0.0
    w = max(1, int(round(width)))
    while pos < dist:
        end = min(dist, pos + dash)
        q0 = (p0[0] + ux * pos, p0[1] + uy * pos)
        q1 = (p0[0] + ux * end, p0[1] + uy * end)
        draw_rounded_segment(draw, q0, q1, w, color)
        pos += dash + gap


def draw_batched_bar_glows(
    canvas: Image.Image,
    specs: Sequence[tuple[tuple[float, float, float, float], float, RGBColor, int]],
) -> None:
    """Render soft glow behind multiple bars with a single downscaled Gaussian blur."""
    if not specs:
        return
    pad = s(18)
    x0 = max(0, int(math.floor(min(box[0] for box, _, _, _ in specs))) - pad)
    y0 = max(0, int(math.floor(min(box[1] for box, _, _, _ in specs))) - pad)
    x1 = min(canvas.width, int(math.ceil(max(box[2] for box, _, _, _ in specs))) + pad)
    y1 = min(canvas.height, int(math.ceil(max(box[3] for box, _, _, _ in specs))) + pad)
    w, h = x1 - x0, y1 - y0
    if w <= 4 or h <= 4:
        return

    div = 4
    small_w, small_h = max(2, w // div), max(2, h // div)
    layer = Image.new("RGBA", (small_w, small_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    for box, radius, color, alpha in specs:
        bx0 = (box[0] - x0) / div
        by0 = (box[1] - y0) / div
        bx1 = (box[2] - x0) / div
        by1 = (box[3] - y0) / div
        bw = bx1 - bx0
        bh = by1 - by0
        if bw <= 0.5 or bh <= 0.5:
            continue
        draw.rounded_rectangle(
            (bx0, by0, bx1, by1),
            radius=min(sf(radius) / div, bw / 2.0, bh / 2.0),
            fill=(*color, alpha),
        )
    blurred = layer.filter(ImageFilter.GaussianBlur(radius=max(1.0, s(12) / div)))
    full = blurred.resize((w, h), Image.Resampling.BILINEAR)
    canvas.alpha_composite(full, dest=(x0, y0))


def draw_rounded_gradient_bar(
    canvas: Image.Image,
    box: tuple[float, float, float, float],
    stops: Sequence[RGBColor],
    *,
    radius: float = 10,
    alpha_top: int = 235,
    alpha_bottom: int = 165,
    round_bottom: bool = False,
    top_highlight: RGBAColor | None = (255, 255, 255, 110),
    glow_color: RGBColor | None = None,
    glow_alpha: int = 42,
) -> None:
    """Draw a smooth vertical gradient bar with optional bloom and top cap highlight."""
    x0 = int(round(box[0]))
    y0 = int(round(box[1]))
    x1 = int(round(box[2]))
    y1 = int(round(box[3]))
    w = x1 - x0
    h = y1 - y0
    if w <= 1 or h <= 1 or not stops:
        return

    if glow_color is not None and glow_alpha > 0:
        pad = s(18)
        gw, gh = w + 2 * pad, h + 2 * pad
        g_layer = Image.new("RGBA", (gw, gh), (0, 0, 0, 0))
        ImageDraw.Draw(g_layer).rounded_rectangle(
            (pad, pad, pad + w, pad + h),
            radius=min(s(radius), w // 2, h // 2),
            fill=(*glow_color, glow_alpha),
        )
        down = g_layer.resize((max(2, gw // 2), max(2, gh // 2)), Image.Resampling.BILINEAR)
        down = down.filter(ImageFilter.GaussianBlur(radius=max(1, s(6))))
        g_layer = down.resize((gw, gh), Image.Resampling.BILINEAR)
        canvas.alpha_composite(g_layer, dest=(x0 - pad, y0 - pad))

    # Build 1D vertical RGBA gradient and broadcast across bar width
    ts = np.linspace(0.0, 1.0, h, dtype=np.float32)
    stop_arr = np.array(stops, dtype=np.float32)
    if len(stops) == 1:
        rgb_col = np.broadcast_to(stop_arr, (h, 3))
    else:
        scaled = ts * (len(stops) - 1)
        idx = np.minimum(len(stops) - 2, scaled.astype(np.int32))
        frac = (scaled - idx)[:, None]
        rgb_col = stop_arr[idx] * (1.0 - frac) + stop_arr[idx + 1] * frac

    alphas = (alpha_top * (1.0 - ts) + alpha_bottom * ts)[:, None]
    rgba_col = np.concatenate([rgb_col, alphas], axis=1)
    rgba = np.broadcast_to(rgba_col[:, None, :], (h, w, 4)).clip(0, 255).astype(np.uint8)
    bar_img = Image.fromarray(rgba, mode="RGBA")

    rad = min(s(radius), w // 2, h if not round_bottom else h // 2)
    mask = rounded_mask((w, h), rad) if round_bottom else top_rounded_mask((w, h), rad)
    bar_alpha = np.array(bar_img.getchannel("A"), dtype=np.float32)
    mask_arr = np.array(mask, dtype=np.float32) / 255.0
    bar_img.putalpha(Image.fromarray((bar_alpha * mask_arr).clip(0, 255).astype(np.uint8), mode="L"))
    canvas.alpha_composite(bar_img, dest=(x0, y0))

    if top_highlight is not None and h > s(6) and w > s(8):
        hl_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        hd = ImageDraw.Draw(hl_layer)
        hd.rounded_rectangle(
            (0, 0, w - 1, min(h - 1, max(s(4), rad * 2 + 2))),
            radius=rad,
            outline=top_highlight,
            width=max(2, s(1.1)),
        )
        # Keep only the upper edge highlight
        clip_h = min(h, max(s(3), rad // 2 + s(2)))
        hl_arr = np.array(hl_layer, dtype=np.uint8)
        hl_arr[clip_h:, :, 3] = 0
        canvas.alpha_composite(Image.fromarray(hl_arr, mode="RGBA"), dest=(x0, y0))


def draw_glow_curve(
    canvas: Image.Image,
    points: Sequence[tuple[float, float]],
    color: RGBColor,
    *,
    width: float = 3.5,
    glow_width: float = 12.0,
    glow_alpha: int = 95,
    alpha: int = 250,
    dashed: bool = False,
    dash_len: float = 14.0,
    gap_len: float = 10.0,
) -> None:
    """Draw a smooth anti-aliased curve with optional localized bloom glow."""
    if len(points) < 2:
        return

    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    pad = s(glow_width + 12)
    x0 = max(0, int(math.floor(min(xs))) - pad)
    y0 = max(0, int(math.floor(min(ys))) - pad)
    x1 = min(canvas.width, int(math.ceil(max(xs))) + pad)
    y1 = min(canvas.height, int(math.ceil(max(ys))) + pad)
    if x1 <= x0 or y1 <= y0:
        return

    local_pts = [(px - x0, py - y0) for px, py in points]

    if glow_alpha > 0 and glow_width > width:
        bw_box, bh_box = x1 - x0, y1 - y0
        div = 4 if (bw_box >= 320 or bh_box >= 320) else 2
        small_w, small_h = max(2, bw_box // div), max(2, bh_box // div)
        small = Image.new("RGBA", (small_w, small_h), (0, 0, 0, 0))
        gd = ImageDraw.Draw(small)
        gw_px = max(2, int(round(sf(glow_width) / div)))
        scaled_pts = [(px / div, py / div) for px, py in local_pts]
        if dashed:
            _draw_polyline_dashed(gd, scaled_pts, (*color, glow_alpha), gw_px, sf(dash_len) / div, sf(gap_len) / div)
        else:
            gd.line(scaled_pts, fill=(*color, glow_alpha), width=gw_px, joint="curve")
        small = small.filter(ImageFilter.GaussianBlur(radius=max(1.0, sf(glow_width * 0.72) / div)))
        gw_layer = small.resize((bw_box, bh_box), Image.Resampling.BILINEAR)
        canvas.alpha_composite(gw_layer, dest=(x0, y0))

    line_layer = Image.new("RGBA", (x1 - x0, y1 - y0), (0, 0, 0, 0))
    ld = ImageDraw.Draw(line_layer)
    lw_px = max(2, s(width))
    if dashed:
        _draw_polyline_dashed(ld, local_pts, (*color, alpha), lw_px, sf(dash_len), sf(gap_len))
    else:
        ld.line(local_pts, fill=(*color, alpha), width=lw_px, joint="curve")
        draw_rounded_segment(ld, local_pts[0], local_pts[0], lw_px, (*color, alpha))
        draw_rounded_segment(ld, local_pts[-1], local_pts[-1], lw_px, (*color, alpha))
    canvas.alpha_composite(line_layer, dest=(x0, y0))


def _draw_polyline_dashed(
    draw: ImageDraw.ImageDraw,
    points: Sequence[tuple[float, float]],
    color: RGBAColor,
    width: int,
    dash_px: float,
    gap_px: float,
) -> None:
    """Walk a polyline at constant arc-length intervals to draw clean rounded dashes."""
    if len(points) < 2:
        return
    drawing = True
    remaining = dash_px
    for i in range(len(points) - 1):
        p0 = points[i]
        p1 = points[i + 1]
        dx = p1[0] - p0[0]
        dy = p1[1] - p0[1]
        seg_len = math.hypot(dx, dy)
        if seg_len < 1e-4:
            continue
        ux, uy = dx / seg_len, dy / seg_len
        pos = 0.0
        while pos < seg_len - 1e-4:
            step = min(remaining, seg_len - pos)
            if drawing:
                q0 = (p0[0] + ux * pos, p0[1] + uy * pos)
                q1 = (p0[0] + ux * (pos + step), p0[1] + uy * (pos + step))
                draw_rounded_segment(draw, q0, q1, width, color)
            pos += step
            remaining -= step
            if remaining <= 1e-4:
                drawing = not drawing
                remaining = dash_px if drawing else gap_px


def draw_gradient_area(
    canvas: Image.Image,
    points: Sequence[tuple[float, float]],
    baseline_y: float,
    *,
    top_color: RGBColor,
    bottom_color: RGBColor | None = None,
    top_alpha: int = 110,
    bottom_alpha: int = 0,
) -> None:
    """Fill the region beneath ``points`` down to ``baseline_y`` with a vertical gradient."""
    if len(points) < 2:
        return
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    x0 = max(0, int(math.floor(min(xs))))
    x1 = min(canvas.width, int(math.ceil(max(xs))) + 1)
    y0 = max(0, int(math.floor(min(ys))))
    y1 = min(canvas.height, int(math.ceil(baseline_y)) + 1)
    w = x1 - x0
    h = y1 - y0
    if w <= 1 or h <= 1:
        return

    local_poly = [(px - x0, py - y0) for px, py in points]
    local_poly.append((points[-1][0] - x0, baseline_y - y0))
    local_poly.append((points[0][0] - x0, baseline_y - y0))

    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).polygon(local_poly, fill=255)
    mask_arr = np.array(mask, dtype=np.float32) / 255.0

    ts = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None]
    c0 = np.array(top_color, dtype=np.float32)[None, :]
    c1 = np.array(bottom_color if bottom_color is not None else top_color, dtype=np.float32)[None, :]
    rgb_row = c0 * (1.0 - ts) + c1 * ts
    rgb = np.broadcast_to(rgb_row[:, None, :], (h, w, 3))
    alpha = ((top_alpha * (1.0 - ts) + bottom_alpha * ts) * mask_arr).clip(0, 255)
    rgba = np.concatenate([rgb, alpha[..., None]], axis=2).astype(np.uint8)
    canvas.alpha_composite(Image.fromarray(rgba, mode="RGBA"), dest=(x0, y0))


def draw_glow_dot(
    canvas: Image.Image,
    x: float,
    y: float,
    radius: float,
    color: RGBColor,
    *,
    ring_color: RGBAColor | None = (248, 250, 252, 245),
    halo_alpha: int = 96,
) -> None:
    """Draw a glowing point marker with an optional bright outer stroke ring."""
    r = sf(radius)
    pad = int(math.ceil(r * 3.4))
    cx, cy = int(round(x)), int(round(y))
    x0 = max(0, cx - pad)
    y0 = max(0, cy - pad)
    x1 = min(canvas.width, cx + pad + 1)
    y1 = min(canvas.height, cy + pad + 1)
    if x1 <= x0 or y1 <= y0:
        return

    lx, ly = x - x0, y - y0
    layer = Image.new("RGBA", (x1 - x0, y1 - y0), (0, 0, 0, 0))
    ld = ImageDraw.Draw(layer)
    if halo_alpha > 0:
        hr = r * 2.5
        yy, xx = np.ogrid[0 : y1 - y0, 0 : x1 - x0]
        dist = np.sqrt((xx - lx) ** 2 + (yy - ly) ** 2)
        norm = np.clip(1.0 - dist / max(1.0, hr), 0.0, 1.0)
        alpha = (np.power(norm, 2.0) * halo_alpha).astype(np.uint8)
        glow_arr = np.zeros((y1 - y0, x1 - x0, 4), dtype=np.uint8)
        glow_arr[..., 0] = color[0]
        glow_arr[..., 1] = color[1]
        glow_arr[..., 2] = color[2]
        glow_arr[..., 3] = alpha
        layer.alpha_composite(Image.fromarray(glow_arr, mode="RGBA"))

    if ring_color is not None:
        rr = r * 1.32
        ld.ellipse((lx - rr, ly - rr, lx + rr, ly + rr), fill=ring_color)
    ld.ellipse((lx - r, ly - r, lx + r, ly + r), fill=(*color, 255))
    canvas.alpha_composite(layer, dest=(x0, y0))


def draw_droplet_glyph(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    size: float,
    color: RGBColor | RGBAColor,
) -> None:
    r = size * 0.27
    top = (cx, cy - size * 0.42)
    base_cy = cy + size * 0.14
    draw.polygon([top, (cx - r * 0.96, base_cy), (cx + r * 0.96, base_cy)], fill=color)
    draw.ellipse((cx - r, base_cy - r, cx + r, base_cy + r), fill=color)


def measure_pill_size(
    text: str,
    *,
    font_size: float = 16,
    pad_x: float = 13,
    pad_y: float = 6,
    bold: bool = True,
    has_droplet: bool = False,
) -> tuple[int, int]:
    tw, th = measure_text(text, font_size, bold=bold)
    px = s(pad_x)
    py = s(pad_y)
    icon_w = s(18) if has_droplet else 0
    pill_w = tw + 2 * px + icon_w
    pill_h = max(th + 2 * py, s(font_size + 14))
    return (pill_w, pill_h)


def draw_pill(
    canvas: Image.Image,
    cx: float,
    cy: float,
    text: str,
    *,
    bg: RGBAColor,
    border: RGBAColor | None,
    fg: RGBColor,
    font_size: float = 16,
    pad_x: float = 13,
    pad_y: float = 6,
    bold: bool = True,
    has_droplet: bool = False,
    droplet_color: RGBColor | None = None,
    clamp_x: tuple[float, float] | None = None,
    clamp_y: tuple[float, float] | None = None,
) -> tuple[float, float, float, float]:
    """Draw a rounded glass pill centered at (cx, cy), clamped inside bounds."""
    pill_w, pill_h = measure_pill_size(
        text,
        font_size=font_size,
        pad_x=pad_x,
        pad_y=pad_y,
        bold=bold,
        has_droplet=has_droplet,
    )
    x0 = cx - pill_w / 2.0
    y0 = cy - pill_h / 2.0
    if clamp_x is not None:
        min_x, max_x = clamp_x
        if max_x - min_x >= pill_w:
            x0 = max(min_x, min(x0, max_x - pill_w))
    if clamp_y is not None:
        min_y, max_y = clamp_y
        if max_y - min_y >= pill_h:
            y0 = max(min_y, min(y0, max_y - pill_h))

    ix0 = int(round(x0))
    iy0 = int(round(y0))
    layer = Image.new("RGBA", (pill_w + 4, pill_h + 4), (0, 0, 0, 0))
    ld = ImageDraw.Draw(layer)
    rad = pill_h // 2
    ld.rounded_rectangle(
        (2, 2, pill_w + 1, pill_h + 1),
        radius=rad,
        fill=bg,
        outline=border,
        width=max(2, s(1.1)) if border else 0,
    )
    icon_space = s(18) if has_droplet else 0
    if has_droplet:
        glyph_col = (*(droplet_color or fg), 255)
        draw_droplet_glyph(ld, 2 + s(pad_x) + s(6), 2 + pill_h / 2.0, s(16), glyph_col)
    canvas.alpha_composite(layer, dest=(ix0 - 2, iy0 - 2))

    tx = ix0 + icon_space + (pill_w - icon_space) / 2.0
    ty = iy0 + pill_h / 2.0
    _ = draw_text(canvas, tx, ty, text, font_size, fg, bold=bold, anchor="mm")
    return (float(ix0), float(iy0), float(ix0 + pill_w), float(iy0 + pill_h))


def rects_overlap(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
    pad: float = 0.0,
) -> bool:
    return not (
        a[2] + pad <= b[0]
        or b[2] + pad <= a[0]
        or a[3] + pad <= b[1]
        or b[3] + pad <= a[1]
    )


def place_pill_avoiding(
    cx: float,
    cy: float,
    pill_size: tuple[int, int],
    *,
    clamp_x: tuple[float, float],
    clamp_y: tuple[float, float],
    obstacles: Sequence[tuple[float, float, float, float]],
    offsets: Sequence[tuple[float, float]],
    pad: float = 8.0,
) -> tuple[float, float]:
    """Choose the first candidate offset center that fits bounds without overlapping."""
    pw, ph = pill_size
    min_x, max_x = clamp_x
    min_y, max_y = clamp_y
    best = (
        max(min_x + pw / 2.0, min(cx + offsets[0][0], max_x - pw / 2.0)),
        max(min_y + ph / 2.0, min(cy + offsets[0][1], max_y - ph / 2.0)),
    )
    for dx, dy in offsets:
        nx = max(min_x + pw / 2.0, min(cx + dx, max_x - pw / 2.0))
        ny = max(min_y + ph / 2.0, min(cy + dy, max_y - ph / 2.0))
        rect = (nx - pw / 2.0, ny - ph / 2.0, nx + pw / 2.0, ny + ph / 2.0)
        if not any(rects_overlap(rect, obs, pad=pad) for obs in obstacles):
            return (nx, ny)
    return best


def _draw_micro_cloud(
    layer: Image.Image,
    bbox: tuple[int, int, int, int],
    top_col: RGBColor,
    bot_col: RGBColor,
) -> None:
    x0, y0, x1, y1 = bbox
    w = max(4, x1 - x0)
    h = max(4, y1 - y0)
    mask = Image.new("L", (w, h), 0)
    md = ImageDraw.Draw(mask)
    base_r = max(2, int(h * 0.28))
    base_y1 = int(h * 0.96)
    md.rounded_rectangle((int(w * 0.06), base_y1 - 2 * base_r, int(w * 0.94), base_y1), radius=base_r, fill=255)
    for cx_f, cy_f, r_f in ((0.28, 0.56, 0.22), (0.52, 0.42, 0.29), (0.74, 0.59, 0.21)):
        lr = max(2, int(w * r_f))
        lc = (int(w * cx_f), int(h * cy_f))
        md.ellipse((lc[0] - lr, lc[1] - lr, lc[0] + lr, lc[1] + lr), fill=255)

    ts = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None, None]
    c0 = np.array(top_col, dtype=np.float32)[None, None, :]
    c1 = np.array(bot_col, dtype=np.float32)[None, None, :]
    rgb = np.broadcast_to((c0 * (1.0 - ts) + c1 * ts), (h, w, 3)).clip(0, 255).astype(np.uint8)
    rgba = np.dstack([rgb, np.array(mask, dtype=np.uint8)])
    layer.alpha_composite(Image.fromarray(rgba, mode="RGBA"), dest=(x0, y0))


def _draw_micro_sun(layer: Image.Image, cx: float, cy: float, radius: float, *, rays: bool) -> None:
    d = max(4, int(round(radius * 2)))
    if rays:
        draw = ImageDraw.Draw(layer)
        r_in = radius * 1.28
        r_out = radius * 1.62
        rw = max(2, int(round(radius * 0.22)))
        for deg in range(0, 360, 45):
            rad = math.radians(deg)
            p0 = (cx + math.cos(rad) * r_in, cy + math.sin(rad) * r_in)
            p1 = (cx + math.cos(rad) * r_out, cy + math.sin(rad) * r_out)
            draw_rounded_segment(draw, p0, p1, rw, (253, 186, 62, 235))

    mask = Image.new("L", (d, d), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, d - 1, d - 1), fill=255)
    ts = np.linspace(0.0, 1.0, d, dtype=np.float32)[:, None, None]
    c0 = np.array((254, 215, 102), dtype=np.float32)[None, None, :]
    c1 = np.array((249, 115, 22), dtype=np.float32)[None, None, :]
    rgb = np.broadcast_to((c0 * (1.0 - ts) + c1 * ts), (d, d, 3)).clip(0, 255).astype(np.uint8)
    orb = Image.fromarray(np.dstack([rgb, np.array(mask, dtype=np.uint8)]), mode="RGBA")
    layer.alpha_composite(orb, dest=(int(round(cx - radius)), int(round(cy - radius))))


def classify_weather_kind(icon_code: str = "", text: str = "") -> str:
    code = str(icon_code or "").strip()
    t = str(text or "")
    if code in {"302", "303", "304"} or "雷" in t:
        return "thunder"
    if code.startswith("4") or code in {"499", "901"} or "雪" in t or "冰" in t:
        return "snow"
    if code.startswith("3") or code == "399" or "雨" in t:
        return "rain"
    if code.startswith("5") or any(k in t for k in ("雾", "霾", "沙", "尘")):
        return "fog"
    if code in {"101", "102", "103", "151", "152", "153"} or "多云" in t or "少云" in t:
        return "partly_cloudy"
    if code == "104" or "阴" in t:
        return "overcast"
    if code in {"150", "800", "801", "802", "803", "804", "805", "806", "807"}:
        return "night_clear"
    return "sunny"


def draw_weather_micro_icon(
    canvas: Image.Image,
    cx: float,
    cy: float,
    size: float,
    *,
    icon_code: str = "",
    text: str = "",
) -> None:
    """Draw a colorful anti-aliased micro weather glyph centered at (cx, cy)."""
    w = max(8, s(size))
    h = w
    layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    kind = classify_weather_kind(icon_code, text)

    if kind == "sunny":
        _draw_micro_sun(layer, w * 0.50, h * 0.50, w * 0.24, rays=True)
    elif kind == "night_clear":
        r = w * 0.28
        d = max(6, int(round(r * 2)))
        mask = Image.new("L", (d, d), 0)
        md = ImageDraw.Draw(mask)
        md.ellipse((0, 0, d - 1, d - 1), fill=255)
        cut_r = int(r * 0.85)
        cut_x = d // 2 + int(r * 0.55)
        cut_y = d // 2 - int(r * 0.34)
        md.ellipse((cut_x - cut_r, cut_y - cut_r, cut_x + cut_r, cut_y + cut_r), fill=0)
        moon = Image.new("RGBA", (d, d), (165, 180, 252, 245))
        moon.putalpha(mask)
        layer.alpha_composite(moon, dest=(int(w * 0.50 - r), int(h * 0.50 - r)))
    elif kind == "partly_cloudy":
        _draw_micro_sun(layer, w * 0.68, h * 0.34, w * 0.17, rays=True)
        _draw_micro_cloud(
            layer,
            (int(w * 0.10), int(h * 0.28), int(w * 0.84), int(h * 0.78)),
            (241, 245, 249),
            (186, 204, 228),
        )
    elif kind == "overcast":
        _draw_micro_cloud(
            layer,
            (int(w * 0.24), int(h * 0.18), int(w * 0.90), int(h * 0.62)),
            (186, 198, 216),
            (142, 158, 182),
        )
        _draw_micro_cloud(
            layer,
            (int(w * 0.10), int(h * 0.32), int(w * 0.82), int(h * 0.80)),
            (226, 232, 240),
            (172, 188, 212),
        )
    elif kind == "thunder":
        _draw_micro_cloud(
            layer,
            (int(w * 0.10), int(h * 0.14), int(w * 0.90), int(h * 0.62)),
            (196, 206, 232),
            (136, 152, 194),
        )
        bolt = [
            (w * 0.54, h * 0.56),
            (w * 0.42, h * 0.74),
            (w * 0.51, h * 0.74),
            (w * 0.44, h * 0.92),
            (w * 0.63, h * 0.69),
            (w * 0.53, h * 0.69),
        ]
        draw.polygon(bolt, fill=(250, 204, 21, 255))
        draw_rounded_segment(draw, (w * 0.28, h * 0.70), (w * 0.23, h * 0.84), max(2, w * 0.07), (56, 189, 248, 240))
        draw_rounded_segment(draw, (w * 0.72, h * 0.70), (w * 0.67, h * 0.84), max(2, w * 0.07), (56, 189, 248, 240))
    elif kind == "rain":
        _draw_micro_cloud(
            layer,
            (int(w * 0.10), int(h * 0.14), int(w * 0.90), int(h * 0.62)),
            (220, 232, 248),
            (164, 188, 224),
        )
        for x0f, x1f, y1f in ((0.33, 0.27, 0.85), (0.51, 0.45, 0.91), (0.69, 0.63, 0.85)):
            draw_rounded_segment(
                draw,
                (w * x0f, h * 0.69),
                (w * x1f, h * y1f),
                max(2, w * 0.085),
                (56, 189, 248, 250),
            )
    elif kind == "snow":
        _draw_micro_cloud(
            layer,
            (int(w * 0.10), int(h * 0.14), int(w * 0.90), int(h * 0.62)),
            (230, 242, 255),
            (180, 210, 244),
        )
        for sx, sy, sr in ((w * 0.32, h * 0.79, w * 0.075), (w * 0.52, h * 0.84, w * 0.085), (w * 0.70, h * 0.79, w * 0.075)):
            for deg in (0, 60, 120):
                rad = math.radians(deg)
                dx = math.cos(rad) * sr
                dy = math.sin(rad) * sr
                draw_rounded_segment(draw, (sx - dx, sy - dy), (sx + dx, sy + dy), max(2, w * 0.05), (186, 230, 253, 245))
    else:  # fog
        _draw_micro_cloud(
            layer,
            (int(w * 0.12), int(h * 0.16), int(w * 0.88), int(h * 0.56)),
            (214, 220, 230),
            (164, 174, 190),
        )
        for yf, xf0, xf1 in ((0.68, 0.18, 0.78), (0.80, 0.24, 0.84)):
            draw_rounded_segment(draw, (w * xf0, h * yf), (w * xf1, h * yf), max(2, w * 0.075), (168, 182, 204, 230))

    canvas.alpha_composite(layer, dest=(int(round(cx - w / 2.0)), int(round(cy - h / 2.0))))


def export_png(canvas: Image.Image) -> bytes:
    """Downsample 2x canvas to 1620x1080 RGB PNG bytes via LANCZOS.

    Resizing before RGB conversion cuts the RGBA->RGB pixel work by 4x, and
    zlib compress_level=2 delivers lossless output ~3x faster with minimal size delta.
    """
    final = canvas.resize((LOGICAL_W, LOGICAL_H), Image.Resampling.LANCZOS).convert("RGB")
    buf = io.BytesIO()
    final.save(buf, format="PNG", compress_level=2)
    return buf.getvalue()
