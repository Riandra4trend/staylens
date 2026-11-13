"""Photo preparation: what is kept, what is dropped, and that a second run costs nothing."""

from __future__ import annotations

import json
import struct
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from staylens.config import AppConfig, load_config
from staylens.errors import MediaError
from staylens.fetch.http import HttpFetcher
from staylens.media.ffmpeg import probe_image
from staylens.schemas.leads import Listing, Photo
from staylens.schemas.media import LocalPhoto
from staylens.video.photos import contact_sheet, jpeg_orientation, load_photos, prepare_photos

HOST = "https://img.example"


def exif_jpeg(jpeg: bytes, orientation: int, *, big_endian: bool = False) -> bytes:
    """``jpeg`` with an EXIF block that carries only the orientation tag."""
    order = ">" if big_endian else "<"
    tiff = (
        (b"MM\x00*" if big_endian else b"II*\x00")
        + struct.pack(f"{order}I", 8)
        + struct.pack(f"{order}H", 1)
        + struct.pack(f"{order}HHIHH", 0x0112, 3, 1, orientation, 0)
        + struct.pack(f"{order}I", 0)
    )
    block = b"Exif\x00\x00" + tiff
    return jpeg[:2] + b"\xff\xe1" + struct.pack(">H", len(block) + 2) + block + jpeg[2:]


class Site:
    """A fake image host: serves bytes per path and counts the requests it gets."""

    def __init__(self, files: dict[str, bytes | int]) -> None:
        self.files = files
        self.requests: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request.url.path)
        body = self.files.get(request.url.path, 404)
        if isinstance(body, int):
            return httpx.Response(body)
        return httpx.Response(200, content=body)


def config(**video: Any) -> AppConfig:
    return load_config(
        None,
        {"fetch": {"min_interval_s": 0, "jitter_s": 0}, "video": {"min_photo_width": 400, **video}},
    )


def listing(photos: list[Photo]) -> Listing:
    return Listing(
        source="agoda", source_id="77", url="https://www.agoda.com/x", name="Villa Test",
        photos=photos,
    )  # fmt: skip


def run(site: Site, photos: list[Photo], lead_dir: Path, cfg: AppConfig) -> list[LocalPhoto]:
    with HttpFetcher(cfg, transport=httpx.MockTransport(site)) as http:
        return prepare_photos(listing(photos), lead_dir, http, cfg)


@pytest.fixture
def pictures(tmp_path: Path, make_image: Callable[..., Path]) -> dict[str, bytes]:
    """Synthetic source files, by name."""
    source = tmp_path / "source"
    made = {
        "pool.jpg": make_image(source / "pool.jpg", 800, 600, "testsrc2"),
        "bed.jpg": make_image(source / "bed.jpg", 640, 480, "smptebars"),
        "view.png": make_image(source / "view.png", 600, 400, "rgbtestsrc"),
        "bath.webp": make_image(source / "bath.webp", 500, 750, "pal75bars"),
        "thumb.jpg": make_image(source / "thumb.jpg", 320, 240, "testsrc"),
        "garden.jpg": make_image(source / "garden.jpg", 900, 600, "yuvtestsrc"),
    }
    return {name: path.read_bytes() for name, path in made.items()}


# ---------------------------------------------------------------- EXIF (pure)


@pytest.mark.parametrize("big_endian", [False, True])
@pytest.mark.parametrize("orientation", [1, 3, 6, 8])
def test_jpeg_orientation_reads_the_exif_tag(orientation: int, big_endian: bool) -> None:
    plain = b"\xff\xd8\xff\xdb\x00\x04\x00\x00\xff\xda\x00\x02\xff\xd9"
    assert jpeg_orientation(exif_jpeg(plain, orientation, big_endian=big_endian)) == orientation


def test_jpeg_orientation_is_upright_without_exif_or_with_damage() -> None:
    plain = b"\xff\xd8\xff\xdb\x00\x04\x00\x00\xff\xda\x00\x02\xff\xd9"
    assert jpeg_orientation(plain) == 1
    assert jpeg_orientation(b"") == 1
    assert jpeg_orientation(exif_jpeg(plain, 6)[:30]) == 1
    assert jpeg_orientation(exif_jpeg(plain, 99)) == 1


# ---------------------------------------------------------------- prepare_photos


@pytest.mark.media
def test_photos_are_downloaded_converted_filtered_and_described(
    tmp_path: Path, pictures: dict[str, bytes]
) -> None:
    site = Site(
        {
            "/pool.jpg": pictures["pool.jpg"],
            "/bed.jpg": pictures["bed.jpg"],
            "/pool-copy.jpg": pictures["pool.jpg"],  # the same bytes under another address
            "/view.png": pictures["view.png"],
            "/thumb.jpg": pictures["thumb.jpg"],  # 320 px: below the minimum width
            "/gone.jpg": 404,
            "/page.jpg": b"<html><body>Not found</body></html>",
            "/bath.webp": pictures["bath.webp"],
        }
    )
    photos = [
        Photo(url=f"{HOST}/pool.jpg", caption="Private pool", room="pool"),
        Photo(url=f"{HOST}/bed.jpg", caption="Bedroom", room="bedroom"),
        Photo(url=f"{HOST}/pool.jpg", caption="Pool again", room="pool"),  # the same URL twice
        Photo(url=f"{HOST}/pool-copy.jpg"),
        Photo(url=f"{HOST}/view.png", caption="Sea view", room="view"),
        Photo(url=f"{HOST}/thumb.jpg"),
        Photo(url=f"{HOST}/gone.jpg"),
        Photo(url=f"{HOST}/page.jpg"),
        Photo(url=f"{HOST}/bath.webp", room="bathroom"),
    ]
    cfg = config()
    lead_dir = tmp_path / "lead"
    local = run(site, photos, lead_dir, cfg)

    assert [(p.index, p.path, p.url) for p in local] == [
        (0, "photos/00.jpg", f"{HOST}/pool.jpg"),
        (1, "photos/01.jpg", f"{HOST}/bed.jpg"),
        (2, "photos/02.jpg", f"{HOST}/view.png"),
        (3, "photos/03.jpg", f"{HOST}/bath.webp"),
    ]
    assert [(p.width, p.height) for p in local] == [(800, 600), (640, 480), (600, 400), (500, 750)]
    assert [(p.caption, p.room) for p in local] == [
        ("Private pool", "pool"), ("Bedroom", "bedroom"), ("Sea view", "view"), (None, "bathroom"),
    ]  # fmt: skip
    for item in local:
        info = probe_image(cfg.tools.ffprobe, lead_dir / item.path)
        assert info.codec == "mjpeg"
        assert (info.width, info.height) == (item.width, item.height)
    assert (lead_dir / "photos" / "00.jpg").read_bytes() == pictures["pool.jpg"]  # JPEG kept as is
    assert sorted(p.name for p in (lead_dir / "photos").iterdir()) == [
        "00.jpg", "01.jpg", "02.jpg", "03.jpg", "photos.json",
    ]  # fmt: skip
    assert site.requests.count("/pool.jpg") == 1
    assert load_photos(lead_dir) == local


@pytest.mark.media
def test_a_second_run_downloads_nothing_and_returns_the_same_photos(
    tmp_path: Path, pictures: dict[str, bytes]
) -> None:
    site = Site(
        {
            "/pool.jpg": pictures["pool.jpg"],
            "/bed.jpg": pictures["bed.jpg"],
            "/view.png": pictures["view.png"],
            "/thumb.jpg": pictures["thumb.jpg"],
            "/pool-copy.jpg": pictures["pool.jpg"],
        }
    )
    photos = [
        Photo(url=f"{HOST}/{name}")
        for name in ("pool.jpg", "thumb.jpg", "bed.jpg", "pool-copy.jpg", "view.png")
    ]
    cfg = config()
    first = run(site, photos, tmp_path, cfg)
    stamps = {p.path: (tmp_path / p.path).stat().st_mtime_ns for p in first}
    asked = len(site.requests)

    second = run(site, photos, tmp_path, cfg)
    assert second == first
    assert len(site.requests) == asked  # rejected photos are remembered too
    assert {p.path: (tmp_path / p.path).stat().st_mtime_ns for p in second} == stamps


@pytest.mark.media
def test_a_failed_download_is_retried_later_and_existing_indexes_do_not_move(
    tmp_path: Path, pictures: dict[str, bytes]
) -> None:
    files: dict[str, bytes | int] = {
        "/pool.jpg": pictures["pool.jpg"],
        "/bed.jpg": 503,
        "/view.png": pictures["view.png"],
        "/garden.jpg": pictures["garden.jpg"],
    }
    site = Site(files)
    photos = [
        Photo(url=f"{HOST}/{name}") for name in ("pool.jpg", "bed.jpg", "view.png", "garden.jpg")
    ]
    cfg = config()
    first = run(site, photos, tmp_path, cfg)
    assert [(p.index, p.url) for p in first] == [
        (0, f"{HOST}/pool.jpg"), (1, f"{HOST}/view.png"), (2, f"{HOST}/garden.jpg"),
    ]  # fmt: skip

    files["/bed.jpg"] = pictures["bed.jpg"]
    second = run(site, photos, tmp_path, cfg)
    assert second[:3] == first
    assert (second[3].index, second[3].url, second[3].path) == (
        3, f"{HOST}/bed.jpg", "photos/03.jpg",
    )  # fmt: skip
    assert site.requests.count("/bed.jpg") == 2
    assert site.requests.count("/pool.jpg") == 1


@pytest.mark.media
def test_a_deleted_file_is_fetched_again_under_its_old_index(
    tmp_path: Path, pictures: dict[str, bytes]
) -> None:
    site = Site({f"/{name}": pictures[name] for name in ("pool.jpg", "bed.jpg", "garden.jpg")})
    photos = [Photo(url=f"{HOST}/{name}") for name in ("pool.jpg", "bed.jpg", "garden.jpg")]
    cfg = config()
    first = run(site, photos, tmp_path, cfg)
    (tmp_path / first[1].path).unlink()
    second = run(site, photos, tmp_path, cfg)
    assert second == first
    assert (tmp_path / first[1].path).is_file()
    assert site.requests == ["/pool.jpg", "/bed.jpg", "/garden.jpg", "/bed.jpg"]


@pytest.mark.media
def test_captions_follow_the_listing_on_a_second_run(
    tmp_path: Path, pictures: dict[str, bytes]
) -> None:
    site = Site({f"/{name}": pictures[name] for name in ("pool.jpg", "bed.jpg", "garden.jpg")})
    names = ("pool.jpg", "bed.jpg", "garden.jpg")
    cfg = config()
    run(site, [Photo(url=f"{HOST}/{name}") for name in names], tmp_path, cfg)
    again = run(
        site,
        [Photo(url=f"{HOST}/{name}", caption=name[:-4].title(), room="other") for name in names],
        tmp_path,
        cfg,
    )
    assert [(p.caption, p.room) for p in again] == [
        ("Pool", "other"), ("Bed", "other"), ("Garden", "other"),
    ]  # fmt: skip
    assert len(site.requests) == 3


@pytest.mark.media
def test_no_more_than_max_photos_are_downloaded(
    tmp_path: Path, pictures: dict[str, bytes], make_image: Callable[..., Path]
) -> None:
    files: dict[str, bytes | int] = {}
    for number in range(7):
        # different sizes make different files; identical bytes would be dropped as duplicates
        picture = make_image(tmp_path / "source" / f"n{number}.jpg", 600 + 20 * number, 400)
        files[f"/n{number}.jpg"] = picture.read_bytes()
    site = Site(files)
    photos = [Photo(url=f"{HOST}/n{number}.jpg") for number in range(7)]
    local = run(site, photos, tmp_path / "lead", config(max_photos=4))
    assert [p.index for p in local] == [0, 1, 2, 3]
    assert site.requests == ["/n0.jpg", "/n1.jpg", "/n2.jpg", "/n3.jpg"]


@pytest.mark.media
def test_a_width_the_source_already_states_saves_the_download(
    tmp_path: Path, pictures: dict[str, bytes]
) -> None:
    site = Site({f"/{name}": pictures[name] for name in ("pool.jpg", "bed.jpg", "garden.jpg")})
    photos = [
        Photo(url=f"{HOST}/pool.jpg"),
        Photo(url=f"{HOST}/small.jpg", width=300, height=200),
        Photo(url=f"{HOST}/bed.jpg"),
        Photo(url=f"{HOST}/garden.jpg"),
    ]
    local = run(site, photos, tmp_path, config())
    assert len(local) == 3
    assert "/small.jpg" not in site.requests


@pytest.mark.media
def test_an_avif_source_becomes_a_jpeg(
    tmp_path: Path, pictures: dict[str, bytes], make_image: Callable[..., Path]
) -> None:
    try:
        avif = make_image(tmp_path / "source" / "roof.avif", 640, 480)
    except AssertionError:
        pytest.skip("this ffmpeg cannot write AVIF")
    site = Site(
        {
            "/pool.jpg": pictures["pool.jpg"],
            "/bed.jpg": pictures["bed.jpg"],
            "/roof.avif": avif.read_bytes(),
        }
    )
    photos = [Photo(url=f"{HOST}/{name}") for name in ("pool.jpg", "roof.avif", "bed.jpg")]
    cfg = config()
    local = run(site, photos, tmp_path / "lead", cfg)
    assert (local[1].path, local[1].width, local[1].height) == ("photos/01.jpg", 640, 480)
    assert probe_image(cfg.tools.ffprobe, tmp_path / "lead" / local[1].path).codec == "mjpeg"


@pytest.mark.media
def test_a_sideways_jpeg_is_stored_upright(
    tmp_path: Path, pictures: dict[str, bytes], image_pixels: Callable[..., Any]
) -> None:
    site = Site(
        {
            "/pool.jpg": pictures["pool.jpg"],
            "/bed.jpg": pictures["bed.jpg"],
            "/turned.jpg": exif_jpeg(pictures["garden.jpg"], 6),  # stored 900x600, shown 600x900
        }
    )
    photos = [Photo(url=f"{HOST}/{name}") for name in ("pool.jpg", "bed.jpg", "turned.jpg")]
    local = run(site, photos, tmp_path, config())
    assert (local[2].width, local[2].height) == (600, 900)
    stored = tmp_path / local[2].path
    assert jpeg_orientation(stored.read_bytes()) == 1
    pixels = image_pixels(stored)
    assert (pixels.width, pixels.height) == (600, 900)


@pytest.mark.media
def test_fewer_than_three_usable_photos_is_an_error(
    tmp_path: Path, pictures: dict[str, bytes]
) -> None:
    site = Site(
        {
            "/pool.jpg": pictures["pool.jpg"],
            "/bed.jpg": pictures["bed.jpg"],
            "/thumb.jpg": pictures["thumb.jpg"],
        }
    )
    photos = [
        Photo(url=f"{HOST}/{name}") for name in ("pool.jpg", "bed.jpg", "thumb.jpg", "gone.jpg")
    ]
    with pytest.raises(MediaError, match=r"2 usable photos.*at least 3.*4 listed.*1 rejected.*1 "):
        run(site, photos, tmp_path, config())
    # what was fetched is kept for the next attempt
    saved = json.loads((tmp_path / "photos" / "photos.json").read_text(encoding="utf-8"))
    assert [p["path"] for p in saved["photos"]] == ["photos/00.jpg", "photos/01.jpg"]


def test_a_listing_without_photos_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(MediaError, match="0 usable photos"):
        run(Site({}), [], tmp_path, config())


def test_a_damaged_manifest_is_reported_not_overwritten(tmp_path: Path) -> None:
    manifest = tmp_path / "photos" / "photos.json"
    manifest.parent.mkdir()
    manifest.write_text("{not json", encoding="utf-8")
    with pytest.raises(MediaError, match=r"photos\.json"):
        run(Site({}), [Photo(url=f"{HOST}/a.jpg")], tmp_path, config())
    assert manifest.read_text(encoding="utf-8") == "{not json"


# ---------------------------------------------------------------- contact sheet


def _sheet_photos(
    lead_dir: Path, make_image: Callable[..., Path], indexes: list[int]
) -> list[LocalPhoto]:
    photos = []
    for index in indexes:
        make_image(lead_dir / "photos" / f"{index:02d}.jpg", 600, 400, "color=c=white")
        photos.append(
            LocalPhoto(
                index=index,
                path=f"photos/{index:02d}.jpg",
                url=f"{HOST}/{index}",
                width=600,
                height=400,
            )
        )
    return photos


@pytest.mark.media
@pytest.mark.parametrize(
    ("count", "size"),
    [
        (1, (1600, 1200)),
        (3, (1596, 398)),
        (5, (1600, 600)),
        (16, (1600, 1200)),
        (17, (1600, 960)),
        (30, (1596, 990)),
    ],
)
def test_contact_sheet_is_one_grid_about_1600_wide(
    count: int, size: tuple[int, int], tmp_path: Path, make_image: Callable[..., Path]
) -> None:
    cfg = config()
    photos = _sheet_photos(tmp_path, make_image, list(range(count)))
    sheet = contact_sheet(photos, tmp_path, cfg)
    assert sheet == tmp_path / "photos" / "contact_sheet.jpg"
    info = probe_image(cfg.tools.ffprobe, sheet)
    assert info.codec == "mjpeg"
    assert (info.width, info.height) == size
    assert not list((tmp_path / "photos").glob("staylens-font*"))  # the staged font is removed


@pytest.mark.media
def test_contact_sheet_numbers_each_tile_with_the_photo_index(
    tmp_path: Path, make_image: Callable[..., Path], image_pixels: Callable[..., Any]
) -> None:
    cfg = config()
    low = image_pixels(
        contact_sheet(_sheet_photos(tmp_path / "a", make_image, [0, 1]), tmp_path / "a", cfg)
    )
    high = image_pixels(
        contact_sheet(_sheet_photos(tmp_path / "b", make_image, [7, 8]), tmp_path / "b", cfg)
    )
    # two tiles of 800 px on a 1600 px sheet; the number sits in the top-left of its tile
    for tile in range(2):
        left = tile * 0.5
        label = (left, 0.0, left + 0.06, 0.2)
        rest = (left + 0.08, 0.0, left + 0.5, 1.0)
        assert low.mean(label) < 225  # a dark box on the white picture
        assert low.diff(high, label) > 3  # a different number in it
        assert low.diff(high, rest) < 0.5  # and nothing else changed
    assert low.mean((0.1, 0.3, 0.5, 0.9)) > 240  # the picture itself is shown, here white


def test_contact_sheet_needs_photos(tmp_path: Path) -> None:
    with pytest.raises(MediaError, match="at least one photo"):
        contact_sheet([], tmp_path, config())
