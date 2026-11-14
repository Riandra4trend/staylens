"""Listing photos on disk: download (or copy, for photos given from disk), normalise,
de-duplicate, describe.

``prepare_photos`` is resumable. ``photos/photos.json`` records what was kept, the hash of each
download and the URLs that were rejected for good (too small, duplicate, not an image), so a
second run downloads only what is still missing: failed downloads are tried again, rejected
ones are not. A photo's ``index`` is assigned when it is first kept and never changes
afterwards, because storyboards and tours refer to photos by index; a photo that arrives on a
later run is appended behind the existing ones.

Every kept file is a JPEG whose stored size is its displayed size. Other formats, and JPEGs
that carry an EXIF rotation (ffmpeg turns those while decoding, ffprobe reports the unturned
size), are re-encoded once so the renderer's geometry sees the real picture.
"""

from __future__ import annotations

import logging
import shutil
import struct
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname

from pydantic import Field, ValidationError

from staylens.config import AppConfig
from staylens.errors import FetchError, MediaError
from staylens.fetch.http import HttpFetcher
from staylens.media.ffmpeg import probe_image, run_ffmpeg
from staylens.schemas.common import Model
from staylens.schemas.leads import Listing
from staylens.schemas.media import LocalPhoto
from staylens.storage.io import read_json, sha256_file, write_json
from staylens.video.fonts import find_font, staged_font

log = logging.getLogger(__name__)

PHOTOS_DIR = "photos"
MANIFEST_NAME = "photos.json"
CONTACT_SHEET_NAME = "contact_sheet.jpg"
MIN_USABLE_PHOTOS = 3
CONTACT_SHEET_WIDTH = 1600
JPEG_CODEC = "mjpeg"
_SHEET_BACKGROUND = "0x1e1e1e"


class SkippedPhoto(Model):
    url: str
    reason: str


class PhotoManifest(Model):
    photos: list[LocalPhoto] = Field(default_factory=list)
    source_sha256: dict[str, str] = Field(
        default_factory=dict, description="URL of a kept photo -> SHA-256 of the bytes downloaded"
    )
    skipped: list[SkippedPhoto] = Field(
        default_factory=list, description="URLs rejected for good; never downloaded again"
    )


def _read_manifest(path: Path) -> PhotoManifest:
    if not path.is_file():
        return PhotoManifest()
    try:
        return PhotoManifest.model_validate(read_json(path))
    except (ValueError, ValidationError) as exc:
        raise MediaError(
            f"{path} is not a readable photo manifest ({exc}); delete it to start over"
        ) from exc


def load_photos(lead_dir: Path) -> list[LocalPhoto]:
    """The photos a previous ``prepare_photos`` kept, in index order."""
    manifest = _read_manifest(lead_dir / PHOTOS_DIR / MANIFEST_NAME)
    return sorted(manifest.photos, key=lambda photo: photo.index)


def jpeg_orientation(data: bytes) -> int:
    """EXIF orientation (1-8) of a JPEG; 1 (upright) when the file carries none."""
    pos = 2
    while pos + 4 <= len(data) and data[pos] == 0xFF:
        marker = data[pos + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            pos += 2
            continue
        if marker == 0xDA:  # start of scan: no metadata past this point
            break
        length = struct.unpack_from(">H", data, pos + 2)[0]
        segment = data[pos + 4 : pos + 2 + length]
        pos += 2 + length
        if marker != 0xE1 or not segment.startswith(b"Exif\x00\x00"):
            continue
        tiff = segment[6:]
        if tiff[:2] not in (b"II", b"MM") or len(tiff) < 8:
            return 1
        order = "<" if tiff[:2] == b"II" else ">"
        try:
            ifd = struct.unpack_from(f"{order}I", tiff, 4)[0]
            for entry in range(struct.unpack_from(f"{order}H", tiff, ifd)[0]):
                tag, _kind, _count, value = struct.unpack_from(
                    f"{order}HHIH", tiff, ifd + 2 + 12 * entry
                )
                if tag == 0x0112:
                    return value if 1 <= value <= 8 else 1
        except struct.error:
            return 1
        return 1
    return 1


def _file_name(index: int) -> str:
    return f"{index:02d}.jpg"


def fetch_photo(url: str, dest: Path, http: HttpFetcher) -> None:
    """Put the photo at ``url`` into ``dest``: downloaded, or copied when it is a ``file:`` URI
    (photos given to `add` from disk). FetchError when it cannot be had."""
    if not url.startswith("file:"):
        http.download(url, dest)
        return
    source = Path(url2pathname(urlsplit(url).path))
    try:
        shutil.copyfile(source, dest)
    except OSError as exc:
        raise FetchError(f"cannot read the photo file {source}: {exc}", url=url) from exc


def prepare_photos(
    listing: Listing, lead_dir: Path, http: HttpFetcher, cfg: AppConfig
) -> list[LocalPhoto]:
    """Download and normalise up to ``video.max_photos`` usable photos of ``listing`` into
    ``lead_dir/photos``. MediaError when fewer than three usable photos exist."""
    photos_dir = lead_dir / PHOTOS_DIR
    photos_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = photos_dir / MANIFEST_NAME
    old = _read_manifest(manifest_path)
    limit = cfg.video.max_photos
    min_width = cfg.video.min_photo_width

    # an index stays with its URL even if the file was deleted and has to be fetched again
    reserved = {photo.url: photo.index for photo in old.photos}
    on_disk = {photo.url: photo for photo in old.photos if (lead_dir / photo.path).is_file()}
    hashes = {url: digest for url, digest in old.source_sha256.items() if url in on_disk}
    skipped = {item.url: item.reason for item in old.skipped}
    kept: dict[str, LocalPhoto] = {}
    failed = 0
    seen: set[str] = set()

    def skip(url: str, reason: str) -> None:
        skipped[url] = reason
        log.info("%s: photo skipped (%s): %s", listing.lead_id, reason, url)

    for source in listing.photos:
        url = source.url.strip()
        if not url or url in seen:
            continue
        seen.add(url)
        if len(kept) >= limit:
            break
        if url in on_disk:
            kept[url] = on_disk[url].model_copy(
                update={"caption": source.caption, "room": source.room}
            )
            continue
        if url in skipped:
            continue
        if source.width is not None and source.width < min_width:
            skip(url, f"{source.width} px wide, below video.min_photo_width={min_width}")
            continue
        index = reserved.get(url, max(reserved.values(), default=-1) + 1)
        download = photos_dir / f"{index:02d}.download"
        try:
            fetch_photo(url, download, http)
        except FetchError as exc:
            failed += 1
            log.warning("%s: photo download failed, skipped: %s", listing.lead_id, exc)
            continue
        digest = sha256_file(download)
        twin = next((other for other, known in hashes.items() if known == digest), None)
        if twin is not None:
            download.unlink()
            skip(url, f"same file as {twin}")
            continue
        target = photos_dir / _file_name(index)
        try:
            width, height = _normalise(download, target, cfg)
        except MediaError as exc:
            download.unlink(missing_ok=True)
            target.unlink(missing_ok=True)  # ffmpeg may leave a partial file behind
            skip(url, f"not a usable image: {exc}")
            continue
        if width < min_width:
            target.unlink()
            skip(url, f"{width} px wide, below video.min_photo_width={min_width}")
            continue
        reserved[url] = index
        hashes[url] = digest
        kept[url] = LocalPhoto(
            index=index,
            path=f"{PHOTOS_DIR}/{_file_name(index)}",
            url=url,
            width=width,
            height=height,
            caption=source.caption,
            room=source.room,
        )

    photos = sorted(kept.values(), key=lambda photo: photo.index)
    write_json(
        manifest_path,
        PhotoManifest(
            photos=photos,
            source_sha256={photo.url: hashes[photo.url] for photo in photos},
            skipped=[SkippedPhoto(url=url, reason=reason) for url, reason in skipped.items()],
        ).model_dump(mode="json"),
    )
    log.info(
        "%s: %d photos ready (%d rejected, %d downloads failed)",
        listing.lead_id,
        len(photos),
        len(skipped),
        failed,
    )
    if len(photos) < MIN_USABLE_PHOTOS:
        raise MediaError(
            f"{listing.lead_id}: {len(photos)} usable photos, a video needs at least "
            f"{MIN_USABLE_PHOTOS} ({len(listing.photos)} listed, {len(skipped)} rejected, "
            f"{failed} downloads failed)"
        )
    return photos


def _normalise(download: Path, dest: Path, cfg: AppConfig) -> tuple[int, int]:
    """Turn a fresh download into ``dest`` (an upright JPEG) and return its size. The download
    is consumed. MediaError when ffmpeg cannot read it as an image."""
    info = probe_image(cfg.tools.ffprobe, download)
    with download.open("rb") as handle:
        head = handle.read(1 << 18)
    if info.codec == JPEG_CODEC and jpeg_orientation(head) == 1:
        download.replace(dest)
        return info.width, info.height
    try:
        run_ffmpeg(
            cfg.tools.ffmpeg,
            ["-i", download.name, "-frames:v", "1", "-q:v", "2", "-f", "image2", dest.name],
            cwd=dest.parent,
        )
    finally:
        download.unlink(missing_ok=True)
    converted = probe_image(cfg.tools.ffprobe, dest)
    return converted.width, converted.height


def _sheet_columns(count: int) -> int:
    """Tiles per row: enough rows stay readable, and a handful of photos still fills the width."""
    if count <= 16:
        return min(count, 4)
    return 5 if count <= 25 else 6


def contact_sheet(photos: list[LocalPhoto], lead_dir: Path, cfg: AppConfig) -> Path:
    """One JPEG showing every photo as a numbered tile (the number is ``LocalPhoto.index``),
    about 1600 px wide: small enough for a vision model to judge the whole set in one look."""
    if not photos:
        raise MediaError("a contact sheet needs at least one photo")
    photos_dir = lead_dir / PHOTOS_DIR
    photos_dir.mkdir(parents=True, exist_ok=True)
    columns = _sheet_columns(len(photos))
    tile_w = CONTACT_SHEET_WIDTH // columns // 2 * 2
    tile_h = tile_w * 3 // 4 // 2 * 2
    font_size = min(48, max(14, tile_w // 9))
    args: list[str] = []
    chains: list[str] = []
    layout: list[str] = []
    with staged_font(find_font(cfg), photos_dir) as font_name:
        for position, photo in enumerate(photos):
            source = lead_dir / photo.path
            if not source.is_file():
                raise MediaError(f"photo {photo.index} is missing on disk: {source}")
            args += ["-i", source.relative_to(photos_dir).as_posix()]
            chains.append(
                f"[{position}:v]scale={tile_w}:{tile_h}:force_original_aspect_ratio=decrease,"
                f"pad={tile_w}:{tile_h}:(ow-iw)/2:(oh-ih)/2:color={_SHEET_BACKGROUND},"
                f"drawtext=fontfile={font_name}:text={photo.index}:fontsize={font_size}:"
                f"fontcolor=white:box=1:boxcolor=black@0.8:boxborderw={font_size // 4}:"
                f"x={font_size // 3}:y={font_size // 3}[tile{position}]"
            )
            layout.append(f"{position % columns * tile_w}_{position // columns * tile_h}")
        tiles = "".join(f"[tile{position}]" for position in range(len(photos)))
        if len(photos) == 1:
            graph = chains[0].replace("[tile0]", "[sheet]")
        else:
            graph = ";".join(chains) + (
                f";{tiles}xstack=inputs={len(photos)}:layout={'|'.join(layout)}:"
                f"fill={_SHEET_BACKGROUND}[sheet]"
            )
        run_ffmpeg(
            cfg.tools.ffmpeg,
            [
                *args,
                "-filter_complex",
                graph,
                "-map",
                "[sheet]",
                "-frames:v",
                "1",
                "-q:v",
                "4",
                "-f",
                "image2",
                CONTACT_SHEET_NAME,
            ],
            cwd=photos_dir,
        )
    return photos_dir / CONTACT_SHEET_NAME
