"""The font for on-screen text: discovery, glyph widths and line breaking.

ffmpeg's drawtext neither wraps text nor reports how wide a string will be, and no imaging
library is installed, so the widths come straight from the font file: ``cmap`` maps characters
to glyphs and ``hmtx`` holds each glyph's advance. That is enough to break titles and captions
into lines that fit the frame and to size the panel drawn behind them. Kerning is ignored; it
mostly tightens text, so measured widths err on the wide side.

One font serves every text element (``video.font_file``, else the first system font found), so
a studio that needs another script or look changes one setting.
"""

from __future__ import annotations

import os
import shutil
import struct
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from staylens.config import AppConfig
from staylens.errors import MediaError, ToolNotFoundError


def _system_fonts() -> list[Path]:
    if sys.platform == "win32":
        fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        return [fonts / name for name in ("seguisb.ttf", "segoeui.ttf", "arial.ttf")]
    if sys.platform == "darwin":
        return [
            Path("/System/Library/Fonts/Helvetica.ttc"),
            Path("/System/Library/Fonts/Supplemental/Arial.ttf"),
            Path("/Library/Fonts/Arial.ttf"),
        ]
    return [
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        Path("/usr/share/fonts/dejavu/DejaVuSans.ttf"),
        Path("/usr/share/fonts/TTF/DejaVuSans.ttf"),
        Path("/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"),
        Path("/usr/share/fonts/liberation/LiberationSans-Regular.ttf"),
        Path("/usr/share/fonts/liberation-sans/LiberationSans-Regular.ttf"),
    ]


def find_font(cfg: AppConfig) -> Path:
    """``video.font_file`` when set, else the first system font that exists."""
    if cfg.video.font_file:
        configured = Path(cfg.video.font_file).expanduser()
        if not configured.is_file():
            raise ToolNotFoundError(f"video.font_file does not exist: {configured}")
        return configured
    for candidate in _system_fonts():
        if candidate.is_file():
            return candidate
    raise ToolNotFoundError(
        "no font for video text was found on this system; set video.font_file to a TTF/OTF file"
    )


@contextmanager
def staged_font(font: Path, workdir: Path) -> Iterator[str]:
    """Copy ``font`` into ``workdir`` for the duration of an ffmpeg run and yield its bare file
    name: a font path with a Windows drive letter cannot be written into a filter graph."""
    name = f"staylens-font{font.suffix.lower()}"
    shutil.copyfile(font, workdir / name)
    try:
        yield name
    finally:
        (workdir / name).unlink(missing_ok=True)


@dataclass(frozen=True)
class FontMetrics:
    units_per_em: int
    advances: dict[int, int]  # code point -> advance in font units
    missing_advance: int  # advance of the "missing glyph" box

    def width(self, text: str, size: float) -> float:
        """Width of ``text`` in pixels at font size ``size``."""
        units = sum(self.advances.get(ord(char), self.missing_advance) for char in text)
        return units * size / self.units_per_em


def _cmap_format4(data: bytes, at: int) -> dict[int, int]:
    seg_count = struct.unpack_from(">H", data, at + 6)[0] // 2
    ends = struct.unpack_from(f">{seg_count}H", data, at + 14)
    starts_at = at + 16 + 2 * seg_count
    starts = struct.unpack_from(f">{seg_count}H", data, starts_at)
    deltas = struct.unpack_from(f">{seg_count}h", data, starts_at + 2 * seg_count)
    offsets_at = starts_at + 4 * seg_count
    offsets = struct.unpack_from(f">{seg_count}H", data, offsets_at)
    glyphs: dict[int, int] = {}
    for seg in range(seg_count):
        for code in range(starts[seg], min(ends[seg], 0xFFFE) + 1):
            if offsets[seg] == 0:
                glyph = (code + deltas[seg]) & 0xFFFF
            else:
                where = offsets_at + 2 * seg + offsets[seg] + 2 * (code - starts[seg])
                glyph = struct.unpack_from(">H", data, where)[0]
                if glyph:
                    glyph = (glyph + deltas[seg]) & 0xFFFF
            if glyph:
                glyphs[code] = glyph
    return glyphs


def _cmap_format12(data: bytes, at: int) -> dict[int, int]:
    groups = struct.unpack_from(">I", data, at + 12)[0]
    glyphs: dict[int, int] = {}
    for group in range(groups):
        first, last, glyph = struct.unpack_from(">III", data, at + 16 + 12 * group)
        for code in range(first, last + 1):
            glyphs[code] = glyph + code - first
    return glyphs


def _parse_metrics(data: bytes) -> FontMetrics:
    base = struct.unpack_from(">I", data, 12)[0] if data[:4] == b"ttcf" else 0
    tables: dict[bytes, int] = {}
    for record in range(struct.unpack_from(">H", data, base + 4)[0]):
        tag, _checksum, offset, _length = struct.unpack_from(
            ">4sIII", data, base + 12 + 16 * record
        )
        tables[tag] = offset
    units_per_em = struct.unpack_from(">H", data, tables[b"head"] + 18)[0]
    metric_count = struct.unpack_from(">H", data, tables[b"hhea"] + 34)[0]
    glyph_advances = struct.unpack_from(f">{metric_count * 2}H", data, tables[b"hmtx"])[::2]

    cmap = tables[b"cmap"]
    best: tuple[int, dict[int, int]] | None = None
    for record in range(struct.unpack_from(">H", data, cmap + 2)[0]):
        platform, encoding, offset = struct.unpack_from(">HHI", data, cmap + 4 + 8 * record)
        if platform not in (0, 3) or (platform == 3 and encoding not in (1, 10)):
            continue
        fmt = struct.unpack_from(">H", data, cmap + offset)[0]
        if fmt not in (4, 12) or (best is not None and best[0] >= fmt):
            continue
        parse = _cmap_format12 if fmt == 12 else _cmap_format4
        best = (fmt, parse(data, cmap + offset))
    if best is None or units_per_em == 0 or not glyph_advances:
        raise ValueError("no Unicode character map")
    # glyphs past the last hmtx entry share its advance (monospaced tails)
    last = len(glyph_advances) - 1
    advances = {code: glyph_advances[min(glyph, last)] for code, glyph in best[1].items()}
    return FontMetrics(units_per_em, advances, glyph_advances[0])


def load_font_metrics(path: Path) -> FontMetrics:
    """Character widths of a TrueType/OpenType font (the first face of a collection)."""
    try:
        return _parse_metrics(path.read_bytes())
    except (OSError, struct.error, KeyError, ValueError) as exc:
        raise MediaError(f"cannot read character widths from font {path}: {exc}") from exc


def wrap_text(text: str, metrics: FontMetrics, size: float, max_width: float) -> list[str]:
    """Greedy word wrap. A single word wider than ``max_width`` is split between characters, so
    no returned line is ever wider than ``max_width`` (unless one character is)."""
    lines: list[str] = []
    current = ""
    for word in text.split():
        candidate = f"{current} {word}" if current else word
        if metrics.width(candidate, size) <= max_width:
            current = candidate
            continue
        if current:
            lines.append(current)
        current = ""
        for char in word:
            if current and metrics.width(current + char, size) > max_width:
                lines.append(current)
                current = char
            else:
                current += char
    if current:
        lines.append(current)
    return lines


def fit_text(
    text: str,
    metrics: FontMetrics,
    *,
    size: int,
    min_size: int,
    max_width: float,
    max_lines: int,
) -> tuple[list[str], int]:
    """Lines and font size for ``text``: the largest size from ``size`` down to ``min_size`` at
    which it wraps into ``max_lines`` lines without breaking inside a word. At ``min_size`` the
    text is kept whole on however many lines it needs rather than cut."""
    current = size
    while True:
        lines = wrap_text(text, metrics, current, max_width)
        whole_words = sum(len(line.split()) for line in lines) == len(text.split())
        if (len(lines) <= max_lines and whole_words) or current <= min_size:
            return lines, current
        current = max(min_size, int(current * 0.92))
