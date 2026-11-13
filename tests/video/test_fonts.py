"""Font discovery, and text measuring that the renderer's panels and line breaks rely on."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

import pytest

from staylens.config import AppConfig, load_config
from staylens.errors import MediaError, ToolNotFoundError
from staylens.video import fonts
from staylens.video.fonts import FontMetrics, find_font, fit_text, load_font_metrics, wrap_text

# Every character 10 units wide in a 10-unit em: a string is len(text) * size pixels wide.
MONO = FontMetrics(units_per_em=10, advances=dict.fromkeys(range(32, 127), 10), missing_advance=10)


@pytest.fixture
def system_font() -> Path:
    try:
        return find_font(load_config(None, {}))
    except ToolNotFoundError:
        pytest.skip("no system font on this machine")


def test_a_configured_font_is_used(tmp_path: Path) -> None:
    font = tmp_path / "Brand.ttf"
    font.write_bytes(b"x")
    assert find_font(load_config(None, {"video": {"font_file": str(font)}})) == font


def test_a_configured_font_that_is_missing_names_the_setting(tmp_path: Path) -> None:
    cfg = load_config(None, {"video": {"font_file": str(tmp_path / "missing.ttf")}})
    with pytest.raises(ToolNotFoundError, match=r"video\.font_file.*missing\.ttf"):
        find_font(cfg)


def test_no_font_anywhere_names_the_setting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(fonts, "_system_fonts", lambda: [tmp_path / "absent.ttf"])
    with pytest.raises(ToolNotFoundError, match=r"video\.font_file"):
        find_font(load_config(None, {}))


def test_the_first_existing_system_font_wins(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    second, third = tmp_path / "second.ttf", tmp_path / "third.ttf"
    second.write_bytes(b"x")
    third.write_bytes(b"x")
    monkeypatch.setattr(fonts, "_system_fonts", lambda: [tmp_path / "first.ttf", second, third])
    assert find_font(load_config(None, {})) == second


def test_a_file_that_is_not_a_font_is_a_media_error(tmp_path: Path) -> None:
    bogus = tmp_path / "bogus.ttf"
    bogus.write_bytes(b"this is not a font file at all, just text" * 10)
    with pytest.raises(MediaError, match=r"bogus\.ttf"):
        load_font_metrics(bogus)
    with pytest.raises(MediaError, match=r"absent\.ttf"):
        load_font_metrics(tmp_path / "absent.ttf")


def test_a_font_collection_is_measured_through_its_first_face() -> None:
    candidates = [
        *sorted(Path(os.environ.get("WINDIR", r"C:\Windows"), "Fonts").glob("*.ttc")),
        Path("/System/Library/Fonts/Helvetica.ttc"),
        *sorted(Path("/usr/share/fonts").rglob("*.ttc")),
    ]
    collection = next((path for path in candidates if path.is_file()), None)
    if collection is None:
        pytest.skip("no .ttc font collection on this machine")
    metrics = load_font_metrics(collection)
    assert 0 < metrics.width("i", 40) < 40
    assert metrics.width("Villa", 40) > metrics.width("i", 40)


def test_system_font_widths_behave_like_type(system_font: Path) -> None:
    metrics = load_font_metrics(system_font)
    assert metrics.width("", 40) == 0
    assert 0 < metrics.width("i", 40) < metrics.width("n", 40) < metrics.width("W", 40)
    assert metrics.width(" ", 40) > 0
    assert metrics.width("Villa", 80) == pytest.approx(2 * metrics.width("Villa", 40))
    assert metrics.width("Villa Kayu", 40) == pytest.approx(
        metrics.width("Villa", 40) + metrics.width(" ", 40) + metrics.width("Kayu", 40)
    )
    # a capital letter is somewhere between a third of and a full em wide
    assert 40 / 3 < metrics.width("H", 40) < 40


@pytest.mark.media
@pytest.mark.parametrize("text", ["Villa Kayu Raja", "Infinity pool & sun deck", "Çà et là — 100%"])
def test_measured_width_matches_what_ffmpeg_draws(
    text: str, system_font: Path, tmp_path: Path, run_ffmpeg_tool: Callable[..., bytes]
) -> None:
    width, height, size = 1200, 120, 60
    (tmp_path / "font.ttf").write_bytes(system_font.read_bytes())
    (tmp_path / "text.txt").write_text(text, encoding="utf-8")
    font = (tmp_path / "font.ttf").as_posix().replace(":", r"\:")
    file = (tmp_path / "text.txt").as_posix().replace(":", r"\:")
    pixels = run_ffmpeg_tool(
        "-f", "lavfi", "-i",
        f"color=c=black:s={width}x{height},drawtext=fontfile='{font}':textfile='{file}':"
        f"expansion=none:fontsize={size}:fontcolor=white:x=20:y=20",
        "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-",
    )  # fmt: skip
    lit = [x for x in range(width) if any(pixels[y * width + x] > 60 for y in range(height))]
    drawn = lit[-1] - lit[0] + 1
    measured = load_font_metrics(system_font).width(text, size)
    # ink starts and ends a little inside the advance box, and kerning tightens pairs
    assert drawn <= measured + 2
    assert drawn >= measured * 0.93 - 4


def test_wrap_breaks_between_words() -> None:
    assert wrap_text("one two three four", MONO, 10, 90) == ["one two", "three", "four"]
    assert wrap_text("one two three four", MONO, 10, 130) == ["one two three", "four"]
    assert wrap_text("one two three four", MONO, 10, 1000) == ["one two three four"]
    assert wrap_text("  spaced   out  ", MONO, 10, 1000) == ["spaced out"]
    assert wrap_text("", MONO, 10, 100) == []


def test_wrap_splits_a_word_wider_than_the_line() -> None:
    lines = wrap_text("a Rindfleischetikettierung b", MONO, 10, 100)
    assert lines == ["a", "Rindfleisc", "hetikettie", "rung b"]
    assert all(MONO.width(line, 10) <= 100 for line in lines)


def test_no_wrapped_line_is_wider_than_the_limit() -> None:
    text = "The Beverly Hills Bali a Luxury Villas & Spa - Formerly Something Else Entirely"
    for limit in (80, 150, 230, 400):
        lines = wrap_text(text, MONO, 10, limit)
        assert all(MONO.width(line, 10) <= limit for line in lines)
        assert " ".join(lines).replace(" ", "") == text.replace(" ", "")


def test_fit_keeps_the_size_when_the_text_fits() -> None:
    assert fit_text("Villa Kayu Raja", MONO, size=40, min_size=20, max_width=700, max_lines=2) == (
        ["Villa Kayu Raja"], 40,
    )  # fmt: skip


def test_fit_wraps_before_it_shrinks() -> None:
    lines, size = fit_text(
        "Villa Kayu Raja Seminyak", MONO, size=40, min_size=20, max_width=600, max_lines=2
    )
    assert (lines, size) == (["Villa Kayu Raja", "Seminyak"], 40)


def test_fit_shrinks_until_the_lines_fit() -> None:
    text = "Villa Kayu Raja Seminyak Bali Indonesia"  # 39 characters
    lines, size = fit_text(text, MONO, size=40, min_size=10, max_width=400, max_lines=2)
    assert len(lines) == 2
    assert 10 <= size < 40
    assert all(MONO.width(line, size) <= 400 for line in lines)
    assert " ".join(lines) == text


def test_fit_never_drops_text_at_the_smallest_size() -> None:
    text = "one two three four five six seven eight nine ten"
    lines, size = fit_text(text, MONO, size=40, min_size=30, max_width=300, max_lines=2)
    assert size == 30
    assert len(lines) > 2
    assert " ".join(lines) == text


def test_fit_prefers_a_smaller_size_to_breaking_inside_a_word() -> None:
    lines, size = fit_text(
        "Rindfleischetikett", MONO, size=40, min_size=10, max_width=400, max_lines=2
    )
    assert lines == ["Rindfleischetikett"]
    assert size * 18 <= 400


def test_default_config_finds_a_font_or_says_how_to_fix_it() -> None:
    cfg: AppConfig = load_config(None, {})
    try:
        font = find_font(cfg)
    except ToolNotFoundError as exc:
        assert "video.font_file" in str(exc)
    else:
        assert font.is_file()
