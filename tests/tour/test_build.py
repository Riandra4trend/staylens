"""The site builder: what lands in the published directory of a tour."""

from __future__ import annotations

import json
import os
import re
import struct
import sys
from pathlib import Path

import httpx
import pytest

from staylens.config import AppConfig
from staylens.errors import ConfigError, FetchError, MediaError, StayLensError, ToolNotFoundError
from staylens.fetch.http import HttpFetcher
from staylens.fetch.throttle import HostThrottle
from staylens.media.ffmpeg import probe_image, run_ffmpeg
from staylens.schemas.tour import (
    TourBranding,
    TourConfig,
    TourContact,
    TourHotspot,
    TourLink,
    TourManifest,
    TourOwner,
    TourScene,
)
from staylens.tour.build import (
    HEAD_MARKER,
    LINK_MARGIN_BOTTOM,
    LINK_MARGIN_TOP,
    LINK_MARGIN_YAW,
    TourBuild,
    build_site,
    clamp_hotspots,
    clamp_links,
    viewer_dist,
)

TOUR_ID = "5b0e7c1e-3f0a-4c55-9d4e-0f6a2f8f7a11"
OWNER_EMAIL = "made.owner@villa-senja.example"
OWNER_NAME = "Made Wirawan"
LEAD_ID = "lead-7f3a9c21"
CONTEXT = "Owner says the garden wall is crumbling behind the pool"
SURROUNDINGS = "Behind the camera a teak wardrobe and a door to the ensuite"
TEMPLATE = f"""<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8" />
    {HEAD_MARKER}
    <script type="module" src="./assets/app-1a2b3c4d.js"></script>
  </head>
  <body><div id="app"></div></body>
</html>
"""


def lavfi(media: Path, source: str, name: str) -> None:
    args = ["-f", "lavfi", "-i", source, "-frames:v", "1", "-q:v", "3", name]
    run_ffmpeg("ffmpeg", args, cwd=media)


def with_exif_orientation(jpeg: bytes, orientation: int) -> bytes:
    """The same JPEG carrying an EXIF orientation tag, as a phone camera writes it."""
    entry = struct.pack("<HHIHH", 0x0112, 3, 1, orientation, 0)
    tiff = b"II*\x00" + struct.pack("<I", 8) + struct.pack("<H", 1) + entry + struct.pack("<I", 0)
    payload = b"Exif\x00\x00" + tiff
    assert jpeg[:2] == b"\xff\xd8"
    return jpeg[:2] + b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload + jpeg[2:]


@pytest.fixture(scope="module")
def media(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("media")
    (root / "rooms").mkdir()
    lavfi(root, "testsrc2=s=1200x800", "rooms/living.jpg")
    lavfi(root, "testsrc2=s=1000x700", "rooms/kitchen.jpg")
    lavfi(root, "testsrc2=s=800x1200", "rooms/stairs.jpg")
    lavfi(root, "testsrc2=s=2048x1024", "pano.jpg")
    lavfi(root, "color=c=white:s=640x400", "plan.png")
    (root / "broken.png").write_text("this is not an image either", encoding="utf-8")
    lavfi(root, "testsrc2=s=1200x800", "not-a-pano.jpg")
    (root / "rooms" / "phone.jpg").write_bytes(
        with_exif_orientation((root / "rooms" / "living.jpg").read_bytes(), 6)
    )
    (root / "broken.jpg").write_text("this is not an image", encoding="utf-8")
    (root / "logo.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><rect width="10" '
        'height="10"/></svg>',
        encoding="utf-8",
    )
    (root / "notes.txt").write_text("not a logo", encoding="utf-8")
    (root.parent / "outside.jpg").write_bytes((root / "rooms" / "living.jpg").read_bytes())
    return root


@pytest.fixture(scope="module")
def dist(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("dist")
    (root / "assets").mkdir()
    (root / "index.html").write_text(TEMPLATE, encoding="utf-8")
    (root / "assets" / "app-1a2b3c4d.js").write_text("console.log('viewer');\n", encoding="utf-8")
    (root / "favicon.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8")
    return root


@pytest.fixture(scope="module")
def cfg() -> AppConfig:
    return AppConfig()


def living(**fields: object) -> TourScene:
    values: dict[str, object] = {
        "id": "living-room",
        "title": "Living room",
        "source": "rooms/living.jpg",
        "links": [TourLink(to="terrace", yaw=24.0, pitch=-8.0, label="Terrace")],
        "hotspots": [TourHotspot(yaw=-10.0, pitch=5.0, title="Sofa", text="Made in Ubud.")],
    }
    return TourScene.model_validate(values | fields)


def terrace(**fields: object) -> TourScene:
    values: dict[str, object] = {
        "id": "terrace",
        "title": "Terrace",
        "kind": "equirect",
        "source": "pano.jpg",
        "initial_yaw": 30.0,
        "links": [TourLink(to="living-room", yaw=170.0, pitch=-60.0)],
        "hotspots": [TourHotspot(yaw=-120.0, pitch=70.0, title="Sky")],
    }
    return TourScene.model_validate(values | fields)


def tour(*scenes: TourScene, **fields: object) -> TourConfig:
    values: dict[str, object] = {
        "id": TOUR_ID,
        "slug": "villa-senja",
        "title": "Villa Senja",
        "subtitle": "Canggu, Bali",
        "scenes": list(scenes) or [living(), terrace()],
        "owner": TourOwner(name=OWNER_NAME, email=OWNER_EMAIL),
        "lead_id": LEAD_ID,
    }
    return TourConfig.model_validate(values | fields)


def site_files(site: Path) -> dict[str, bytes]:
    return {
        path.relative_to(site).as_posix(): path.read_bytes()
        for path in sorted(site.rglob("*"))
        if path.is_file()
    }


@pytest.fixture(scope="module")
def built(
    media: Path, dist: Path, cfg: AppConfig, tmp_path_factory: pytest.TempPathFactory
) -> TourBuild:
    contact = TourContact(
        booking_url="https://villa-senja.example/book", whatsapp="+62 812 3456 7890"
    )
    config = tour(
        living(plan_position=(0.25, 0.5), outdoor=False, surroundings=SURROUNDINGS),
        terrace(generated=True, plan_position=(0.75, 0.2), outdoor=True),
        branding=TourBranding(background_color="#102030", logo="logo.svg"),
        contact=contact,
        plan="plan.png",
        ai_360=True,
        context=CONTEXT,
    )
    out = tmp_path_factory.mktemp("sites") / "villa-senja"
    return build_site(config, media, out, cfg, dist=dist)


# ---------------------------------------------------------------- the built site


@pytest.mark.media
def test_site_holds_the_viewer_a_valid_manifest_and_every_image(built: TourBuild) -> None:
    site = built.site_dir
    files = site_files(site)
    manifest = TourManifest.model_validate(json.loads(files["tour.json"]))
    assert manifest == built.manifest
    assert manifest.id == TOUR_ID
    assert manifest.start_scene == "living-room"
    assert [scene.id for scene in manifest.scenes] == ["living-room", "terrace"]
    assert manifest.contact.whatsapp == "6281234567890"

    assert {"index.html", "tour.json", "assets/app-1a2b3c4d.js", "favicon.svg"} <= set(files)
    assert "robots.txt" not in files
    for scene in manifest.scenes:
        assert scene.image in files
        assert scene.thumb in files
        assert re.fullmatch(rf"scenes/{scene.id}-[0-9a-f]{{10}}\.jpg", scene.image)
    assert manifest.branding.logo is not None
    assert files[manifest.branding.logo].startswith(b"<svg")

    assert built.file_count == len(files) == 10
    assert built.total_bytes == sum(len(data) for data in files.values())


@pytest.mark.media
def test_generated_flags_and_plan_positions_reach_the_manifest(built: TourBuild) -> None:
    living_room, terrace_scene = built.manifest.scenes
    assert (living_room.generated, living_room.plan_position) == (False, (0.25, 0.5))
    assert (terrace_scene.generated, terrace_scene.plan_position) == (True, (0.75, 0.2))


@pytest.mark.media
def test_floor_plan_is_published_with_a_content_hash_name_and_its_size(
    built: TourBuild, media: Path
) -> None:
    plan = built.manifest.plan
    assert plan is not None
    assert re.fullmatch(r"scenes/plan-[0-9a-f]{10}\.png", plan.image)
    assert (plan.width, plan.height) == (640, 400)
    assert (built.site_dir / plan.image).read_bytes() == (media / "plan.png").read_bytes()


@pytest.mark.media
def test_generated_scenes_are_not_flagged_when_disclosure_is_off(
    media: Path, dist: Path, cfg: AppConfig, tmp_path: Path
) -> None:
    quiet = cfg.model_copy(update={"panorama": cfg.panorama.model_copy(update={"disclose": False})})
    result = build_site(
        tour(terrace(generated=True, links=[])), media, tmp_path / "s", quiet, dist=dist
    )
    assert [scene.generated for scene in result.manifest.scenes] == [False]
    assert result.manifest.plan is None
    assert b'"generated": false' in (tmp_path / "s" / "tour.json").read_bytes()


@pytest.mark.media
def test_flat_scene_is_a_partial_sphere_matching_its_image(
    built: TourBuild, cfg: AppConfig
) -> None:
    scene = built.manifest.scenes[0]
    assert scene.kind == "flat"
    assert scene.yaw_range is not None and scene.pitch_range is not None
    assert scene.yaw_range[0] == -scene.yaw_range[1]
    assert 40 < scene.yaw_range[1] < cfg.tour.default_flat_hfov / 2
    assert 20 < scene.pitch_range[1] < 34
    image = probe_image("ffprobe", built.site_dir / scene.image)
    assert (image.width, image.height) == (scene.pano.cropped_width, scene.pano.cropped_height)
    assert scene.pano.full_width == 2 * scene.pano.full_height
    thumb = probe_image("ffprobe", built.site_dir / scene.thumb)
    assert thumb.width == cfg.tour.thumb_width


@pytest.mark.media
def test_panorama_scene_is_a_full_unrestricted_sphere(built: TourBuild, cfg: AppConfig) -> None:
    scene = built.manifest.scenes[1]
    assert scene.kind == "equirect"
    assert scene.yaw_range is None and scene.pitch_range is None
    image = probe_image("ffprobe", built.site_dir / scene.image)
    assert (image.width, image.height) == (2048, 1024)
    pano = scene.pano
    assert (pano.full_width, pano.full_height) == (2048, 1024)
    assert (pano.cropped_width, pano.cropped_height, pano.cropped_x, pano.cropped_y) == (
        2048,
        1024,
        0,
        0,
    )
    assert scene.initial_yaw == 30.0
    thumb = probe_image("ffprobe", built.site_dir / scene.thumb)
    assert (thumb.width, thumb.height) == (cfg.tour.thumb_width, 240)


@pytest.mark.media
def test_private_fields_never_reach_the_published_files(built: TourBuild) -> None:
    secrets = [OWNER_EMAIL, OWNER_NAME, LEAD_ID, "owner", "lead_id"]
    secrets += [CONTEXT, SURROUNDINGS, "context", "ai_360", "surroundings", "outdoor"]
    for name, data in site_files(built.site_dir).items():
        if name.startswith("assets/"):
            continue  # the viewer bundle is the same for every tour
        for secret in secrets:
            assert secret.encode() not in data, f"{secret!r} found in {name}"


@pytest.mark.media
def test_every_url_is_relative_and_points_at_a_file_of_the_site(built: TourBuild) -> None:
    site = built.site_dir
    manifest = built.manifest
    assert manifest.plan is not None
    urls = [manifest.branding.logo or "", manifest.plan.image]
    for scene in manifest.scenes:
        urls += [scene.image, scene.thumb]
    page = (site / "index.html").read_text(encoding="utf-8")
    urls += re.findall(r'(?:src|href)="([^"]+)"', page)
    urls += re.findall(r'property="og:image" content="([^"]+)"', page)
    assert len(urls) >= 7
    for url in urls:
        assert not re.match(r"^([a-zA-Z][a-zA-Z0-9+.-]*:|/|\\)", url), url
        assert (site / url).is_file(), url


@pytest.mark.media
def test_page_head_is_filled_for_the_tour(built: TourBuild) -> None:
    page = (built.site_dir / "index.html").read_text(encoding="utf-8")
    assert HEAD_MARKER not in page
    assert "<title>Villa Senja · Virtual tour</title>" in page
    assert '<meta name="description" content="Canggu, Bali" />' in page
    assert '<meta property="og:title" content="Villa Senja" />' in page
    assert f'<meta property="og:image" content="{built.manifest.scenes[0].thumb}" />' in page
    assert '<meta name="theme-color" content="#102030" />' in page
    assert '<meta name="robots" content="index, follow" />' in page
    assert '<script type="module" src="./assets/app-1a2b3c4d.js"></script>' in page


@pytest.mark.media
def test_preview_is_closed_to_search_engines(
    media: Path, dist: Path, cfg: AppConfig, tmp_path: Path
) -> None:
    config = tour(living(links=[]), preview=True, locale="id")
    site = build_site(config, media, tmp_path / "preview", cfg, dist=dist).site_dir
    assert (site / "robots.txt").read_text(encoding="utf-8") == "User-agent: *\nDisallow: /\n"
    page = (site / "index.html").read_text(encoding="utf-8")
    assert '<meta name="robots" content="noindex, nofollow" />' in page
    assert "<title>Villa Senja · Tur virtual (Pratinjau)</title>" in page
    assert json.loads((site / "tour.json").read_text(encoding="utf-8"))["preview"] is True


@pytest.mark.media
def test_text_from_the_tour_is_escaped_in_the_page(
    media: Path, dist: Path, cfg: AppConfig, tmp_path: Path
) -> None:
    config = tour(
        living(links=[]),
        title='Villa "Senja" <script>alert(1)</script>',
        subtitle=None,
        description="Sea & sky  <b>bold</b>\n'quoted'",
    )
    site = build_site(config, media, tmp_path / "site", cfg, dist=dist).site_dir
    page = (site / "index.html").read_text(encoding="utf-8")
    assert "<script>alert(1)</script>" not in page
    assert "<b>" not in page
    escaped = "Villa &quot;Senja&quot; &lt;script&gt;alert(1)&lt;/script&gt;"
    assert f"<title>{escaped} · Virtual tour</title>" in page
    assert f'<meta property="og:title" content="{escaped}" />' in page
    assert 'content="Sea &amp; sky &lt;b&gt;bold&lt;/b&gt; &#x27;quoted&#x27;"' in page
    assert page.count("<script") == 1  # the viewer's own


@pytest.mark.media
def test_start_scene_from_the_order_is_kept(
    media: Path, dist: Path, cfg: AppConfig, tmp_path: Path
) -> None:
    config = tour(start_scene="terrace")
    assert (
        build_site(config, media, tmp_path / "s", cfg, dist=dist).manifest.start_scene == "terrace"
    )


@pytest.mark.media
def test_identical_input_gives_identical_image_files(
    built: TourBuild, media: Path, dist: Path, cfg: AppConfig, tmp_path: Path
) -> None:
    again = build_site(tour(), media, tmp_path / "again", cfg, dist=dist)
    first = {n: d for n, d in site_files(built.site_dir).items() if n.endswith(".jpg")}
    second = {n: d for n, d in site_files(again.site_dir).items() if n.endswith(".jpg")}
    assert len(first) == 4
    assert first == second

    changed = tour(living(source="rooms/kitchen.jpg"), terrace())
    other = build_site(changed, media, tmp_path / "other", cfg, dist=dist)
    assert other.manifest.scenes[0].image != built.manifest.scenes[0].image
    assert other.manifest.scenes[1].image == built.manifest.scenes[1].image


@pytest.mark.media
def test_rebuilding_replaces_the_site_completely(
    media: Path, dist: Path, cfg: AppConfig, tmp_path: Path
) -> None:
    out = tmp_path / "sites" / "villa"
    build_site(tour(preview=True), media, out, cfg, dist=dist)
    (out / "stale.txt").write_text("left over", encoding="utf-8")
    build_site(tour(living(links=[])), media, out, cfg, dist=dist)
    names = set(site_files(out))
    assert "stale.txt" not in names
    assert "robots.txt" not in names
    assert not any(name.startswith("scenes/terrace") for name in names)
    assert [path.name for path in out.parent.iterdir()] == ["villa"]


@pytest.mark.media
def test_failed_build_keeps_the_previous_site_and_leaves_no_debris(
    media: Path, dist: Path, cfg: AppConfig, tmp_path: Path
) -> None:
    out = tmp_path / "sites" / "villa"
    build_site(tour(), media, out, cfg, dist=dist)
    before = site_files(out)
    broken = tour(living(), terrace(source="broken.jpg"))
    with pytest.raises(MediaError):
        build_site(broken, media, out, cfg, dist=dist)
    assert site_files(out) == before
    assert [path.name for path in out.parent.iterdir()] == ["villa"]

    fresh = tmp_path / "sites" / "never-built"
    with pytest.raises(MediaError):
        build_site(broken, media, fresh, cfg, dist=dist)
    assert not fresh.exists()
    assert [path.name for path in out.parent.iterdir()] == ["villa"]


# ---------------------------------------------------------------- field of view and orientation


@pytest.mark.media
def test_default_field_of_view_applies_to_the_long_edge_of_a_portrait_photo(
    media: Path, dist: Path, cfg: AppConfig, tmp_path: Path
) -> None:
    upright = living(id="stairs", source="rooms/stairs.jpg", links=[], hotspots=[])
    scene = build_site(tour(upright), media, tmp_path / "a", cfg, dist=dist).manifest.scenes[0]
    assert scene.yaw_range is not None and scene.pitch_range is not None
    # 90 degrees top to bottom, so about 67 degrees across
    assert scene.yaw_range[1] == pytest.approx(33.5, abs=0.4)
    assert scene.pitch_range[1] == pytest.approx(39.6, abs=0.6)
    assert scene.pano.cropped_height > scene.pano.cropped_width

    stated = upright.model_copy(update={"hfov": 90.0})
    wide = build_site(tour(stated), media, tmp_path / "b", cfg, dist=dist).manifest.scenes[0]
    assert wide.yaw_range is not None
    assert wide.yaw_range[1] > 40  # an explicit hfov is always the horizontal one


@pytest.mark.media
def test_photo_turned_by_its_exif_orientation_is_built_upright(
    media: Path, dist: Path, cfg: AppConfig, tmp_path: Path
) -> None:
    phone = living(source="rooms/phone.jpg", links=[], hotspots=[])
    built = build_site(tour(phone), media, tmp_path / "s", cfg, dist=dist)
    scene = built.manifest.scenes[0]
    assert scene.yaw_range is not None and scene.pitch_range is not None
    assert scene.pitch_range[1] > scene.yaw_range[1]
    thumb = probe_image("ffprobe", built.site_dir / scene.thumb)
    assert thumb.height > thumb.width


@pytest.mark.media
def test_large_photos_are_limited_to_the_configured_edge(
    media: Path, dist: Path, tmp_path: Path
) -> None:
    small = AppConfig.model_validate({"tour": {"flat_long_edge": 600, "thumb_width": 200}})
    built = build_site(tour(living(links=[])), media, tmp_path / "s", small, dist=dist)
    scene = built.manifest.scenes[0]
    # a 600 px wide photo at 90 degrees needs a sphere of about 600 * pi * 2 / 2 = 1884 px
    assert scene.pano.full_width == pytest.approx(1884, abs=4)
    assert probe_image("ffprobe", built.site_dir / scene.thumb).width == 200


# ---------------------------------------------------------------- arrows and hotspots


def test_links_are_moved_inside_the_viewable_range_with_a_margin() -> None:
    yaw_range, pitch_range = (-44.8, 44.8), (-25.1, 25.1)
    links = [
        TourLink(to="a", yaw=24.0, pitch=-8.0, label="Next"),
        TourLink(to="b", yaw=-170.0, pitch=-80.0),
        TourLink(to="c", yaw=90.0, pitch=60.0),
        TourLink(to="d", yaw=44.0, pitch=24.0),
    ]
    moved = clamp_links(links, yaw_range, pitch_range)
    assert moved[0] == links[0]
    assert (moved[1].yaw, moved[1].pitch) == (-44.8 + LINK_MARGIN_YAW, -25.1 + LINK_MARGIN_BOTTOM)
    assert (moved[2].yaw, moved[2].pitch) == (44.8 - LINK_MARGIN_YAW, 25.1 - LINK_MARGIN_TOP)
    assert (moved[3].yaw, moved[3].pitch) == (44.8 - LINK_MARGIN_YAW, 25.1 - LINK_MARGIN_TOP)
    assert [link.to for link in moved] == ["a", "b", "c", "d"]
    assert moved[0].label == "Next"


def test_links_in_a_range_narrower_than_the_margins_go_to_its_middle() -> None:
    moved = clamp_links([TourLink(to="a", yaw=24.0, pitch=-8.0)], (-4.0, 4.0), (10.0, 14.0))
    assert (moved[0].yaw, moved[0].pitch) == (0.0, 13.5)


def test_hotspots_are_moved_inside_the_viewable_range() -> None:
    spots = [
        TourHotspot(yaw=-60.0, pitch=40.0, title="Ceiling", text="High up"),
        TourHotspot(yaw=3.0, pitch=-2.0, title="Table"),
    ]
    moved = clamp_hotspots(spots, (-44.8, 44.8), (-25.1, 25.1))
    assert (moved[0].yaw, moved[0].pitch) == pytest.approx((-40.8, 21.1))
    assert moved[0].text == "High up"
    assert moved[1] == spots[1]


@pytest.mark.media
def test_generated_arrows_end_up_inside_the_photo_but_panorama_marks_stay(
    media: Path, dist: Path, cfg: AppConfig, tmp_path: Path
) -> None:
    narrow = living(
        hfov=40.0,
        links=[
            TourLink(to="terrace", yaw=24.0, pitch=-8.0, label="Terrace"),
            TourLink(to="kitchen", yaw=-24.0, pitch=-8.0, label="Kitchen"),
        ],
        hotspots=[TourHotspot(yaw=30.0, pitch=30.0, title="Lamp")],
    )
    kitchen = living(
        id="kitchen", title="Kitchen", source="rooms/kitchen.jpg", links=[], hotspots=[]
    )
    manifest = build_site(
        tour(narrow, kitchen, terrace()), media, tmp_path / "s", cfg, dist=dist
    ).manifest
    flat, _, pano = manifest.scenes
    assert flat.yaw_range is not None and flat.pitch_range is not None
    assert flat.yaw_range[1] < 20.5
    for link in flat.links:
        assert abs(link.yaw) == pytest.approx(flat.yaw_range[1] - LINK_MARGIN_YAW)
        assert flat.pitch_range[0] + LINK_MARGIN_BOTTOM <= link.pitch <= flat.pitch_range[1]
    assert flat.links[0].yaw > 0 > flat.links[1].yaw
    assert [link.label for link in flat.links] == ["Terrace", "Kitchen"]
    assert flat.hotspots[0].yaw < flat.yaw_range[1]
    assert flat.hotspots[0].pitch < flat.pitch_range[1]
    assert (pano.links[0].yaw, pano.links[0].pitch) == (170.0, -60.0)
    assert (pano.hotspots[0].yaw, pano.hotspots[0].pitch) == (-120.0, 70.0)


# ---------------------------------------------------------------- refusals


def test_a_tour_without_an_id_is_refused(dist: Path, cfg: AppConfig, tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="no id"):
        build_site(tour(id=None), tmp_path, tmp_path / "site", cfg, dist=dist)
    assert not (tmp_path / "site").exists()


def test_a_contact_email_the_viewer_would_reject_is_refused(
    dist: Path, cfg: AppConfig, tmp_path: Path
) -> None:
    config = tour(contact=TourContact(email="call us instead"))
    with pytest.raises(ConfigError, match=r"contact\.email"):
        build_site(config, tmp_path, tmp_path / "site", cfg, dist=dist)


@pytest.mark.media
@pytest.mark.parametrize("source", ["../outside.jpg", "rooms/../../outside.jpg", "."])
def test_a_source_outside_the_media_root_is_refused(
    source: str, media: Path, dist: Path, cfg: AppConfig, tmp_path: Path
) -> None:
    with pytest.raises(ConfigError, match="living-room"):
        build_site(tour(living(source=source, links=[])), media, tmp_path / "site", cfg, dist=dist)


@pytest.mark.media
def test_an_absolute_source_outside_the_media_root_is_refused(
    media: Path, dist: Path, cfg: AppConfig, tmp_path: Path
) -> None:
    outside = str((media.parent / "outside.jpg").resolve())
    with pytest.raises(ConfigError, match="media root"):
        build_site(tour(living(source=outside, links=[])), media, tmp_path / "site", cfg, dist=dist)


@pytest.mark.media
def test_a_logo_outside_the_media_root_or_of_another_type_is_refused(
    media: Path, dist: Path, cfg: AppConfig, tmp_path: Path
) -> None:
    for logo in ("../outside.jpg", "notes.txt"):
        config = tour(living(links=[]), branding=TourBranding(logo=logo))
        with pytest.raises(ConfigError, match=r"branding\.logo"):
            build_site(config, media, tmp_path / "site", cfg, dist=dist)
    assert not (tmp_path / "site").exists()


@pytest.mark.media
def test_a_plan_outside_the_media_root_or_of_another_type_is_refused(
    media: Path, dist: Path, cfg: AppConfig, tmp_path: Path
) -> None:
    for plan in ("../outside.jpg", "logo.svg", "notes.txt"):
        with pytest.raises(ConfigError, match="plan"):
            build_site(tour(living(links=[]), plan=plan), media, tmp_path / "site", cfg, dist=dist)
    for plan, problem in (("missing.png", "does not exist"), ("broken.png", "broken.png")):
        with pytest.raises(MediaError, match=rf"plan.*{problem}"):
            build_site(tour(living(links=[]), plan=plan), media, tmp_path / "site", cfg, dist=dist)
    assert not (tmp_path / "site").exists()


@pytest.mark.media
def test_url_sources_need_a_fetcher_and_https(
    media: Path, dist: Path, cfg: AppConfig, tmp_path: Path
) -> None:
    remote = living(source="https://cdn.example/photos/living.jpg", links=[])
    with pytest.raises(ConfigError, match=r"living-room.*HTTP fetcher"):
        build_site(tour(remote), media, tmp_path / "site", cfg, dist=dist)
    plain = living(source="http://cdn.example/photos/living.jpg", links=[])
    with pytest.raises(ConfigError, match="only https"):
        build_site(tour(plain), media, tmp_path / "site", cfg, dist=dist)


@pytest.mark.media
def test_url_sources_are_downloaded_through_the_fetcher(
    media: Path, dist: Path, cfg: AppConfig, tmp_path: Path
) -> None:
    photo = (media / "rooms" / "living.jpg").read_bytes()
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        if request.url.path == "/photos/living.jpg":
            return httpx.Response(200, content=photo)
        return httpx.Response(404)

    with HttpFetcher(
        cfg, transport=httpx.MockTransport(handler), throttle=HostThrottle(0, 0)
    ) as http:
        remote = living(source="https://cdn.example/photos/living.jpg?ce=3", links=[])
        local = build_site(tour(living(links=[])), media, tmp_path / "local", cfg, dist=dist)
        fetched = build_site(tour(remote), media, tmp_path / "remote", cfg, dist=dist, http=http)
        assert asked == ["https://cdn.example/photos/living.jpg?ce=3"]
        assert fetched.manifest.scenes[0].image == local.manifest.scenes[0].image

        gone = living(source="https://cdn.example/photos/gone.jpg", links=[])
        with pytest.raises(FetchError, match=r"living-room.*404"):
            build_site(tour(gone), media, tmp_path / "gone", cfg, dist=dist, http=http)


@pytest.mark.media
@pytest.mark.parametrize(
    ("scene", "problem"),
    [
        (living(source="broken.jpg", links=[]), "broken.jpg"),
        (living(source="rooms/missing.jpg", links=[]), "does not exist"),
        (terrace(source="not-a-pano.jpg", links=[]), "2:1"),
    ],
)
def test_an_unusable_image_is_reported_with_its_scene(
    scene: TourScene, problem: str, media: Path, dist: Path, cfg: AppConfig, tmp_path: Path
) -> None:
    with pytest.raises(MediaError) as caught:
        build_site(tour(scene), media, tmp_path / "site", cfg, dist=dist)
    assert scene.id in str(caught.value)
    assert problem in str(caught.value)


def test_missing_ffmpeg_is_named(dist: Path, tmp_path: Path) -> None:
    (tmp_path / "rooms").mkdir()
    (tmp_path / "rooms" / "living.jpg").write_bytes(b"never decoded")
    no_tools = AppConfig.model_validate({"tools": {"ffmpeg": "ffmpeg-that-is-not-installed"}})
    with pytest.raises(ToolNotFoundError, match="ffmpeg-that-is-not-installed"):
        build_site(tour(living(links=[])), tmp_path, tmp_path / "site", no_tools, dist=dist)


@pytest.mark.media
def test_a_viewer_build_without_the_head_marker_is_refused(
    media: Path, cfg: AppConfig, tmp_path: Path
) -> None:
    bad = tmp_path / "dist"
    bad.mkdir()
    (bad / "index.html").write_text("<html><head></head></html>", encoding="utf-8")
    with pytest.raises(StayLensError, match="marker"):
        build_site(tour(living(links=[])), media, tmp_path / "site", cfg, dist=bad)


# ---------------------------------------------------------------- viewer_dist


def viewer_repo(root: Path, *, built: bool) -> Path:
    viewer = root / "viewer"
    (viewer / "src").mkdir(parents=True)
    (viewer / "package.json").write_text("{}", encoding="utf-8")
    (viewer / "src" / "main.ts").write_text("export {};\n", encoding="utf-8")
    if built:
        (viewer / "dist").mkdir()
        (viewer / "dist" / "index.html").write_text(TEMPLATE, encoding="utf-8")
    return viewer


def fake_npm(root: Path, exit_code: int) -> str:
    """A program standing in for npm that prints a line and exits with ``exit_code``."""
    if sys.platform == "win32":
        script = root / "fake-npm.cmd"
        script.write_text(f"@echo npm says: lockfile is broken\r\n@exit /b {exit_code}\r\n")
    else:
        script = root / "fake-npm"
        script.write_text(f"#!/bin/sh\necho 'npm says: lockfile is broken'\nexit {exit_code}\n")
        script.chmod(0o755)
    return str(script)


def test_an_up_to_date_viewer_build_is_used_without_npm(tmp_path: Path) -> None:
    viewer = viewer_repo(tmp_path, built=True)
    assert viewer_dist(tmp_path, npm="npm-that-is-not-installed") == viewer / "dist"


def test_a_missing_viewer_build_needs_npm(tmp_path: Path) -> None:
    viewer_repo(tmp_path, built=False)
    with pytest.raises(ToolNotFoundError, match="npm-that-is-not-installed"):
        viewer_dist(tmp_path, npm="npm-that-is-not-installed")


def test_a_viewer_build_older_than_its_sources_is_rebuilt(tmp_path: Path) -> None:
    viewer = viewer_repo(tmp_path, built=True)
    index = viewer / "dist" / "index.html"
    newer = index.stat().st_mtime + 30
    os.utime(viewer / "src" / "main.ts", (newer, newer))
    with pytest.raises(ToolNotFoundError):
        viewer_dist(tmp_path, npm="npm-that-is-not-installed")


def test_a_failed_viewer_build_reports_the_end_of_its_output(tmp_path: Path) -> None:
    viewer_repo(tmp_path, built=False)
    with pytest.raises(StayLensError, match="lockfile is broken") as caught:
        viewer_dist(tmp_path, npm=fake_npm(tmp_path, 3))
    assert not isinstance(caught.value, MediaError | ToolNotFoundError)
    assert "npm ci" in str(caught.value)


def test_a_viewer_build_that_produces_nothing_is_an_error(tmp_path: Path) -> None:
    viewer_repo(tmp_path, built=False)
    with pytest.raises(StayLensError, match=r"no dist/index\.html"):
        viewer_dist(tmp_path, npm=fake_npm(tmp_path, 0))


def test_a_directory_without_viewer_sources_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(StayLensError, match=r"package\.json"):
        viewer_dist(tmp_path)
