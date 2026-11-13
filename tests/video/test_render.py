"""End-to-end renders from synthetic pictures: what the film file must look like."""

from __future__ import annotations

import json
import math
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from staylens.config import AppConfig, load_config
from staylens.errors import ConfigError, MediaError, ToolNotFoundError
from staylens.media.ffmpeg import probe_image, probe_video, resolve_tool
from staylens.schemas.media import LocalPhoto, Motion, Shot, Storyboard
from staylens.video import render
from staylens.video.lookaround import CameraPose, plan_camera_path, view_corners, view_inside
from staylens.video.render import film_duration_s, render_video

pytestmark = pytest.mark.media

SIZES = {"16:9": (320, 180), "9:16": (180, 320)}
WATERMARK_BAND = (0.25, 0.10, 0.75, 0.30)  # where the teaser watermark sits
CLEAR_CORNER = (0.70, 0.75, 0.98, 0.98)  # bottom right: no title, caption or watermark there


def config(**video: Any) -> AppConfig:
    return load_config(None, {"video": {"sizes": SIZES, "fps": 15, "teaser_shots": 2, **video}})


def stream_info(path: Path) -> dict[str, Any]:
    out = subprocess.run(
        [
            resolve_tool("ffprobe"),
            "-v",
            "error",
            "-show_streams",
            "-show_format",
            "-print_format",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    data: dict[str, Any] = json.loads(out)
    return data


@pytest.fixture
def lead(tmp_path: Path, make_image: Callable[..., Path]) -> tuple[Path, list[LocalPhoto]]:
    """A lead directory with three synthetic photos: two wide, one upright."""
    specs = [("testsrc2", 900, 600), ("smptebars", 960, 540), ("rgbtestsrc", 600, 900)]
    photos = []
    for index, (source, width, height) in enumerate(specs):
        make_image(tmp_path / "photos" / f"{index:02d}.jpg", width, height, source)
        photos.append(
            LocalPhoto(
                index=index,
                path=f"photos/{index:02d}.jpg",
                url=f"https://img.example/{index}",
                width=width,
                height=height,
            )
        )
    return tmp_path, photos


def board(shots: int = 2, **overrides: Any) -> Storyboard:
    all_shots = [
        Shot(photo=0, room="exterior", label="Arrival", caption="Seen from the gate",
             motion="pan_right", duration_s=3.0),
        Shot(photo=1, room="living", label="Living room", motion="push_in", duration_s=2.0),
        Shot(photo=2, room="pool", label="Pool", motion="tilt_up", duration_s=2.0),
    ]  # fmt: skip
    fields: dict[str, Any] = {
        "title": "Villa Test",
        "tagline": "Villa in Seminyak",
        "closing_line": "Seminyak, Bali",
        "shots": all_shots[:shots],
    }
    return Storyboard(**(fields | overrides))


def test_teaser_file_is_a_playable_h264_film_of_the_planned_length(
    lead: tuple[Path, list[LocalPhoto]],
) -> None:
    lead_dir, photos = lead
    cfg = config()
    out = render_video(board(3), photos, lead_dir, cfg, variant="teaser", aspect="16:9")

    assert (out.variant, out.aspect) == ("teaser", "16:9")
    assert (out.path, out.poster_path) == ("video/teaser_320x180.mp4", "video/teaser_320x180.jpg")
    film = lead_dir / out.path
    assert out.size_bytes == film.stat().st_size > 10_000
    # two of the three shots (3 s + 2 s) and the 3 s end card; crossfades add nothing
    assert film_duration_s(board(3), cfg, "teaser") == 8.0
    assert out.duration_s == pytest.approx(8.0, abs=0.07)
    assert (out.width, out.height) == (320, 180)

    info = stream_info(film)
    (video,) = info["streams"]  # no audio stream without music
    assert video["codec_name"] == "h264"
    assert video["pix_fmt"] == "yuv420p"
    assert (video["width"], video["height"]) == (320, 180)
    assert video["avg_frame_rate"] == "15/1"
    assert int(video["nb_frames"]) == 120
    assert video.get("color_space") == "bt709"
    # +faststart: the index comes before the picture data, so playback starts while loading
    data = film.read_bytes()
    assert 0 < data.find(b"moov") < data.find(b"mdat")


def test_full_film_shows_every_shot(lead: tuple[Path, list[LocalPhoto]]) -> None:
    lead_dir, photos = lead
    cfg = config()
    out = render_video(board(3), photos, lead_dir, cfg, variant="full", aspect="16:9")
    assert out.path == "video/full_320x180.mp4"
    assert film_duration_s(board(3), cfg, "full") == 10.0
    assert out.duration_s == pytest.approx(10.0, abs=0.07)


def test_full_shots_limits_the_full_film(lead: tuple[Path, list[LocalPhoto]]) -> None:
    lead_dir, photos = lead
    cfg = config(full_shots=3, teaser_shots=3)
    four = board(3)
    assert film_duration_s(four, config(full_shots=30), "full") == 10.0
    assert film_duration_s(four, config(teaser_shots=2), "teaser") == 8.0
    out = render_video(four, photos, lead_dir, cfg, variant="teaser", aspect="16:9")
    assert out.duration_s == pytest.approx(10.0, abs=0.07)


def test_portrait_output_has_the_portrait_size(lead: tuple[Path, list[LocalPhoto]]) -> None:
    lead_dir, photos = lead
    out = render_video(board(3), photos, lead_dir, config(), variant="full", aspect="9:16")
    assert (out.path, out.width, out.height) == ("video/full_180x320.mp4", 180, 320)
    poster = probe_image("ffprobe", lead_dir / out.poster_path)
    assert (poster.width, poster.height) == (180, 320)


def test_watermark_is_on_every_teaser_frame_and_absent_from_the_full_film(
    lead: tuple[Path, list[LocalPhoto]], video_frame: Callable[..., Any]
) -> None:
    lead_dir, photos = lead
    cfg = config()
    teaser = render_video(board(), photos, lead_dir, cfg, variant="teaser", aspect="16:9")
    full = render_video(board(), photos, lead_dir, cfg, variant="full", aspect="16:9")
    assert teaser.duration_s == pytest.approx(full.duration_s)
    # opening title, first shot, crossfade, second shot, fade to the end card, end card
    for at in (0.1, 1.0, 2.6, 3.1, 4.0, 5.2, 6.5, 7.9):
        marked = video_frame(lead_dir / teaser.path, at)
        clean = video_frame(lead_dir / full.path, at)
        mark = marked.diff(clean, WATERMARK_BAND)
        elsewhere = marked.diff(clean, CLEAR_CORNER)  # only what the encoder did differently
        assert mark > 4.0, f"no watermark at {at}s"
        assert elsewhere < 4.0 and elsewhere < mark / 2, f"films differ off the mark at {at}s"


def test_an_empty_watermark_text_leaves_the_teaser_clean(
    lead: tuple[Path, list[LocalPhoto]], video_frame: Callable[..., Any]
) -> None:
    lead_dir, photos = lead
    cfg = config(watermark_text="")
    teaser = render_video(board(), photos, lead_dir, cfg, variant="teaser", aspect="16:9")
    full = render_video(board(), photos, lead_dir, cfg, variant="full", aspect="16:9")
    assert (
        video_frame(lead_dir / teaser.path, 4.0).diff(video_frame(lead_dir / full.path, 4.0)) < 0.5
    )


def test_poster_is_the_first_shot_without_title_or_watermark(
    lead: tuple[Path, list[LocalPhoto]],
    video_frame: Callable[..., Any],
    image_pixels: Callable[..., Any],
) -> None:
    lead_dir, photos = lead
    cfg = config()
    teaser = render_video(board(), photos, lead_dir, cfg, variant="teaser", aspect="16:9")
    full = render_video(board(), photos, lead_dir, cfg, variant="full", aspect="16:9")
    poster_file = lead_dir / teaser.poster_path
    info = probe_image("ffprobe", poster_file)
    assert (info.codec, info.width, info.height) == ("mjpeg", 320, 180)
    poster = image_pixels(poster_file)
    assert poster.diff(image_pixels(lead_dir / full.poster_path)) < 0.5  # no watermark on it

    # the poster moment is 40% into the 3.6 s opening clip; the film shows the title then
    title_box = (0.3, 0.38, 0.7, 0.62)
    in_film = video_frame(lead_dir / full.path, 1.44)
    assert poster.diff(in_film, CLEAR_CORNER) < 6.0  # the same picture ...
    assert poster.diff(in_film, title_box) > 15.0  # ... without the title card over it
    # the second shot is a different picture altogether
    assert poster.diff(video_frame(lead_dir / full.path, 4.0)) > 20.0


@pytest.mark.parametrize(
    ("motion", "aspect"),
    [
        ("pan_right", "16:9"),
        ("pan_left", "16:9"),
        ("tilt_up", "16:9"),
        ("tilt_down", "9:16"),
        ("push_in", "16:9"),
        ("pull_out", "9:16"),
        ("pan_right", "9:16"),
    ],
)
def test_frames_show_the_planned_view_and_nothing_outside_the_photo(
    motion: Motion,
    aspect: str,
    lead: tuple[Path, list[LocalPhoto]],
    run_ffmpeg_tool: Callable[..., bytes],
) -> None:
    """A photo whose colour encodes position (red = x, green = y) shows which part of it
    each output pixel came from: the corners of rendered frames must be the corners the
    camera path planned, at the start of the shot, at the poster moment and at the end."""
    lead_dir, photos = lead
    run_ffmpeg_tool(
        "-f", "lavfi", "-i",
        "color=c=black:s=1200x800,format=rgb24,geq=r='255*X/W':g='255*Y/H':b=128",
        "-frames:v", "1", "-q:v", "1", "-update", "1", str(lead_dir / "photos" / "00.jpg"),
    )  # fmt: skip
    photos[0] = photos[0].model_copy(update={"width": 1200, "height": 800})
    cfg = config()
    story = board(1)
    story.shots[0] = story.shots[0].model_copy(update={"motion": motion})
    out = render_video(story, photos, lead_dir, cfg, variant="full", aspect=aspect)
    width, height = SIZES[aspect]
    path = plan_camera_path(
        1200, 800, width, height, motion,
        assumed_hfov=cfg.video.assumed_hfov, view_hfov=cfg.video.view_hfov,
    )  # fmt: skip
    assert path.motion == motion

    inset = 2  # sample two pixels in from each corner, clear of edge effects

    def check(rgb: bytes, progress: float, corners: tuple[int, ...], tolerance: float) -> None:
        pose = path.pose_at(progress)
        # the same camera through a window that ends at the sampled pixels' centres
        half_x = math.tan(math.radians(pose.h_fov) / 2) * (1 - (2 * inset + 1) / width)
        half_y = math.tan(math.radians(pose.v_fov) / 2) * (1 - (2 * inset + 1) / height)
        sampled = CameraPose(
            pose.yaw,
            pose.pitch,
            math.degrees(2 * math.atan(half_x)),
            math.degrees(2 * math.atan(half_y)),
        )
        assert view_inside(pose, path.photo_h_fov, path.photo_v_fov)
        planned = view_corners(sampled, path.photo_h_fov, path.photo_v_fov)
        last_x, last_y = width - 1 - inset, height - 1 - inset
        pixels = [(inset, inset), (last_x, inset), (last_x, last_y), (inset, last_y)]
        for corner in corners:
            (u, v), (x, y) = planned[corner], pixels[corner]
            red, green, blue = rgb[(y * width + x) * 3 : (y * width + x) * 3 + 3]
            where = f"{motion} at {progress:.2f}, corner {corner}"
            assert red == pytest.approx(255 * (u + 1) / 2, abs=tolerance), where
            assert green == pytest.approx(255 * (v + 1) / 2, abs=tolerance), where
            assert blue == pytest.approx(128, abs=tolerance + 4), where

    def film_frame(number: int) -> bytes:
        return run_ffmpeg_tool(
            "-i", str(lead_dir / out.path), "-vf", f"select=eq(n\\,{number})",
            "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        )  # fmt: skip

    # the 3 s shot is a 54-frame clip at 15 fps (9 frames of crossfade into the end card)
    poster = run_ffmpeg_tool(
        "-i", str(lead_dir / out.poster_path), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"
    )
    check(poster, 0.4, (0, 1, 2, 3), tolerance=7)
    # in the film the caption covers the bottom-left corner; the other three stay clear
    check(film_frame(0), 0.0, (0, 1, 2), tolerance=7)
    check(film_frame(44), 44 / 54, (0, 1, 2), tolerance=7)


@pytest.mark.parametrize(
    "colour", [(128, 128, 128), (250, 250, 250), (200, 30, 30), (30, 200, 60), (40, 60, 190)]
)
def test_colours_survive_into_the_film_and_the_poster(
    colour: tuple[int, int, int],
    lead: tuple[Path, list[LocalPhoto]],
    make_image: Callable[..., Path],
    run_ffmpeg_tool: Callable[..., bytes],
) -> None:
    """A photo of one flat colour: a wrong colour matrix or range anywhere in the chain
    shifts saturated colours by 15 levels or more and tints greys."""
    lead_dir, photos = lead
    source = make_image(
        lead_dir / "photos" / "00.jpg", 900, 600, "color=c=0x{:02x}{:02x}{:02x}".format(*colour)
    )
    out = render_video(board(1), photos, lead_dir, config(), variant="full", aspect="16:9")

    def top_right(path: Path) -> tuple[int, ...]:
        rgb = run_ffmpeg_tool(
            "-i", str(path), "-vf", "crop=8:8:iw-12:4,scale=1:1:flags=area",
            "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        )  # fmt: skip
        return tuple(rgb[:3])

    as_shot = top_right(source)
    assert as_shot == pytest.approx(colour, abs=3)
    assert top_right(lead_dir / out.path) == pytest.approx(as_shot, abs=3)
    assert top_right(lead_dir / out.poster_path) == pytest.approx(as_shot, abs=3)


def test_the_camera_moves_within_a_shot(
    lead: tuple[Path, list[LocalPhoto]], video_frame: Callable[..., Any]
) -> None:
    lead_dir, photos = lead
    out = render_video(board(), photos, lead_dir, config(), variant="full", aspect="16:9")
    early = video_frame(lead_dir / out.path, 3.4)  # second shot, after the crossfade
    late = video_frame(lead_dir / out.path, 4.6)  # same shot, before the end card fades in
    assert early.diff(late, (0.3, 0.0, 1.0, 0.7)) > 3.0


def test_lower_third_caption_sits_on_a_dark_panel(
    lead: tuple[Path, list[LocalPhoto]],
    video_frame: Callable[..., Any],
    make_image: Callable[..., Path],
) -> None:
    lead_dir, photos = lead
    make_image(lead_dir / "photos" / "01.jpg", 960, 540, "color=c=white")  # the worst background
    out = render_video(board(2), photos, lead_dir, config(), variant="full", aspect="16:9")
    frame = video_frame(lead_dir / out.path, 4.2)  # the second shot
    assert frame.mean((0.4, 0.2, 0.9, 0.7)) > 225  # the white photo
    panel = (0.06, 0.84, 0.17, 0.90)  # inside the caption card of a 320x180 frame
    assert 60 < frame.mean(panel) < 200  # a translucent dark panel with light text on it


def test_shots_are_rendered_once_and_reused_by_other_variants_and_reruns(
    lead: tuple[Path, list[LocalPhoto]],
) -> None:
    lead_dir, photos = lead
    cfg = config()
    render_video(board(3), photos, lead_dir, cfg, variant="teaser", aspect="16:9")
    shots_dir = lead_dir / "video" / "shots"
    after_teaser = {path.name: path.stat().st_mtime_ns for path in shots_dir.iterdir()}
    assert len(after_teaser) == 2

    render_video(board(3), photos, lead_dir, cfg, variant="full", aspect="16:9")
    after_full = {path.name: path.stat().st_mtime_ns for path in shots_dir.iterdir()}
    assert len(after_full) == 3
    assert {name: after_full[name] for name in after_teaser} == after_teaser

    first = (lead_dir / "video" / "teaser_320x180.mp4").stat().st_mtime_ns
    render_video(board(3), photos, lead_dir, cfg, variant="teaser", aspect="16:9")
    assert {p.name: p.stat().st_mtime_ns for p in shots_dir.iterdir()} == after_full
    assert (lead_dir / "video" / "teaser_320x180.mp4").stat().st_mtime_ns > first

    # another output shape or another picture needs its own clips
    render_video(board(3), photos, lead_dir, cfg, variant="teaser", aspect="9:16")
    assert len(list(shots_dir.iterdir())) == 5


def test_a_changed_photo_or_motion_is_rendered_again(
    lead: tuple[Path, list[LocalPhoto]], make_image: Callable[..., Path]
) -> None:
    lead_dir, photos = lead
    cfg = config()
    shots_dir = lead_dir / "video" / "shots"
    render_video(board(), photos, lead_dir, cfg, variant="full", aspect="16:9")
    assert len(list(shots_dir.iterdir())) == 2

    make_image(lead_dir / "photos" / "01.jpg", 960, 540, "pal75bars")  # same size, new picture
    render_video(board(), photos, lead_dir, cfg, variant="full", aspect="16:9")
    assert len(list(shots_dir.iterdir())) == 3

    story = board()
    story.shots[0] = story.shots[0].model_copy(update={"motion": "pan_left"})
    render_video(story, photos, lead_dir, cfg, variant="full", aspect="16:9")
    assert len(list(shots_dir.iterdir())) == 4

    relabelled = board()
    relabelled.shots[0] = relabelled.shots[0].model_copy(update={"label": "Front gate"})
    render_video(relabelled, photos, lead_dir, cfg, variant="full", aspect="16:9")
    assert len(list(shots_dir.iterdir())) == 4  # text is laid over the cached clip


def test_only_deliverables_and_the_shot_cache_are_left_behind(
    lead: tuple[Path, list[LocalPhoto]],
) -> None:
    lead_dir, photos = lead
    render_video(board(), photos, lead_dir, config(), variant="teaser", aspect="16:9")
    assert sorted(path.name for path in (lead_dir / "video").iterdir()) == [
        "shots", "teaser_320x180.jpg", "teaser_320x180.mp4",
    ]  # fmt: skip


def test_text_with_filter_syntax_and_other_scripts_renders(
    lead: tuple[Path, list[LocalPhoto]],
) -> None:
    lead_dir, photos = lead
    story = board(
        title='Villa "Nirwana": 100% calm, it\'s 5:30 [a]; b=c \\ %{pts}',
        tagline="ヴィラ ニルワナ — Семиньяк, 'Bali' , ; : = %",
        closing_line="فيلا — 100% \\n {x}",
    )
    story.shots[0] = story.shots[0].model_copy(
        update={"label": "Pool: 12 m, 'heated' [x]", "caption": "50% shade; %{localtime} \\ :,"}
    )
    out = render_video(story, photos, lead_dir, config(), variant="teaser", aspect="16:9")
    assert out.duration_s == pytest.approx(8.0, abs=0.07)


def test_long_text_still_renders_inside_small_and_tall_frames(
    lead: tuple[Path, list[LocalPhoto]],
) -> None:
    lead_dir, photos = lead
    story = board(
        title="SONO Belle Bali Legian - Formerly Away Bali Legian Camakila",  # 59 characters
        tagline="A beachfront resort on Jalan Padma in Legian with pools, a spa and a kids club",
        closing_line="Jalan Padma, Legian, Kuta, Badung Regency, Bali, Indonesia - by the beach",
    )
    story.shots[0] = story.shots[0].model_copy(
        update={
            "label": "Beachfront infinity pool and sun deck",
            "caption": "Supercalifragilisticexpialidocious-and-a-half view over the lagoon pool",
        }
    )
    for aspect in ("16:9", "9:16"):
        out = render_video(story, photos, lead_dir, config(), variant="teaser", aspect=aspect)
        assert out.duration_s == pytest.approx(8.0, abs=0.07)


def test_hard_cuts_when_the_transition_is_zero(lead: tuple[Path, list[LocalPhoto]]) -> None:
    lead_dir, photos = lead
    out = render_video(
        board(), photos, lead_dir, config(transition_s=0.0), variant="full", aspect="16:9"
    )
    assert out.duration_s == pytest.approx(8.0, abs=0.07)


def test_music_adds_an_audio_stream_without_changing_the_length(
    lead: tuple[Path, list[LocalPhoto]], run_ffmpeg_tool: Callable[..., bytes]
) -> None:
    lead_dir, photos = lead
    music = lead_dir / "my music" / "tune.wav"  # shorter than the film, and a path with a space
    music.parent.mkdir()
    run_ffmpeg_tool("-f", "lavfi", "-i", "sine=frequency=440:duration=3", str(music))
    cfg = config(music=str(music), music_volume=0.5)
    out = render_video(board(), photos, lead_dir, cfg, variant="full", aspect="16:9")
    streams = {s["codec_type"]: s for s in stream_info(lead_dir / out.path)["streams"]}
    assert set(streams) == {"video", "audio"}
    assert streams["audio"]["codec_name"] == "aac"
    assert float(streams["audio"]["duration"]) == pytest.approx(8.0, abs=0.15)
    assert out.duration_s == pytest.approx(8.0, abs=0.15)
    assert probe_video("ffprobe", lead_dir / out.path).has_audio


def test_music_fades_in_and_out(
    lead: tuple[Path, list[LocalPhoto]], run_ffmpeg_tool: Callable[..., bytes]
) -> None:
    lead_dir, photos = lead
    music = lead_dir / "tone.wav"
    run_ffmpeg_tool("-f", "lavfi", "-i", "sine=frequency=440:duration=20", str(music))
    cfg = config(music=str(music), music_volume=1.0)
    out = render_video(board(), photos, lead_dir, cfg, variant="full", aspect="16:9")
    raw = run_ffmpeg_tool(
        "-i", str(lead_dir / out.path), "-vn", "-ac", "1", "-ar", "8000", "-f", "u8", "-"
    )

    def loudness(start_s: float, end_s: float) -> float:
        window = raw[int(start_s * 8000) : int(end_s * 8000)]
        return sum(abs(sample - 128) for sample in window) / len(window)

    middle = loudness(3.5, 4.5)
    assert middle > 3.0
    assert loudness(0.0, 0.15) < middle * 0.3
    assert loudness(7.8, 8.0) < middle * 0.3


def test_a_missing_music_file_is_a_config_error_before_any_rendering(
    lead: tuple[Path, list[LocalPhoto]],
) -> None:
    lead_dir, photos = lead
    cfg = config(music=str(lead_dir / "absent.mp3"))
    with pytest.raises(ConfigError, match=r"video\.music.*absent\.mp3"):
        render_video(board(), photos, lead_dir, cfg, variant="full", aspect="16:9")
    assert not (lead_dir / "video").exists()


def test_a_missing_font_names_the_setting(lead: tuple[Path, list[LocalPhoto]]) -> None:
    lead_dir, photos = lead
    cfg = config(font_file=str(lead_dir / "absent.ttf"))
    with pytest.raises(ToolNotFoundError, match=r"video\.font_file"):
        render_video(board(), photos, lead_dir, cfg, variant="full", aspect="16:9")


def test_a_storyboard_that_uses_an_unknown_photo_is_refused(
    lead: tuple[Path, list[LocalPhoto]],
) -> None:
    lead_dir, photos = lead
    with pytest.raises(MediaError, match=r"photos that do not exist: \[2\]"):
        render_video(board(3), photos[:2], lead_dir, config(), variant="full", aspect="16:9")


def test_a_photo_missing_on_disk_is_refused(lead: tuple[Path, list[LocalPhoto]]) -> None:
    lead_dir, photos = lead
    (lead_dir / photos[1].path).unlink()
    with pytest.raises(MediaError, match="photo 1 is missing on disk"):
        render_video(board(), photos, lead_dir, config(), variant="full", aspect="16:9")
    assert not list((lead_dir / "video").glob("*.mp4"))
    assert not list((lead_dir / "video").glob("work_*"))


def test_an_unconfigured_aspect_is_a_config_error(lead: tuple[Path, list[LocalPhoto]]) -> None:
    lead_dir, photos = lead
    with pytest.raises(ConfigError, match="1:1"):
        render_video(board(), photos, lead_dir, config(), variant="full", aspect="1:1")


def test_a_film_that_fails_its_checks_is_not_published(
    lead: tuple[Path, list[LocalPhoto]], monkeypatch: pytest.MonkeyPatch
) -> None:
    lead_dir, photos = lead
    good = render_video(board(), photos, lead_dir, config(), variant="full", aspect="16:9")
    before = (lead_dir / good.path).read_bytes()
    monkeypatch.setattr(
        render, "check_video", lambda *args, **kwargs: ["duration is 1.00s, expected 8.00s"]
    )
    with pytest.raises(MediaError, match=r"failed its checks.*duration is 1\.00s"):
        render_video(board(), photos, lead_dir, config(), variant="full", aspect="16:9")
    assert (lead_dir / good.path).read_bytes() == before  # the earlier good film is untouched
