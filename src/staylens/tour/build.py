"""Build the static site of one tour: viewer + tour.json + processed scene images.

Design decisions:

- The viewer (``viewer/``, Vite + TypeScript) is built once and is the same for every tour.
  ``viewer_dist`` rebuilds it only when ``dist`` is missing or older than a viewer source file.
  Its ``index.html`` carries one marker comment which is replaced here with the per-tour head
  (title, description, Open Graph, theme colour, robots); everything else the viewer reads from
  ``tour.json`` at runtime.
- Every scene image goes through two ffmpeg passes in a private working directory: a
  normalising pass (decode, apply the EXIF orientation, limit the size, write an uncompressed
  BMP) and the rendering pass of ``reproject``. The first pass is what makes portrait phone
  photos work: ffprobe reports a JPEG's stored size, not its displayed one, so the geometry is
  computed from the normalised file.
- Images are named ``<scene-id>-<first 10 hex digits of their SHA-256>.jpg`` and are encoded
  bit-exactly, so the same input yields the same file names and bytes and a re-deploy uploads
  nothing new; a changed picture gets a new name, which also makes the files safe to cache
  forever.
- Thumbnails show a scene the way a visitor sees it: the whole photo for a flat scene, a
  straight view in the opening direction for a panorama (a squeezed 2:1 strip says little).
- Link arrows and hotspots of flat scenes are moved inside the viewable range, with a margin
  that keeps the 56 px arrow and its label fully on screen when the view is at its limit.
  Generated tours place arrows at nominal angles without knowing the range; panoramas need no
  such correction.
- What the order names (tour id, contact email, image sources, logo, floor plan) is checked
  before any image is processed. The site is then written into a sibling directory and swapped
  in at the end, so a failed build leaves the previous site untouched.
- The manifest is built field by field from the config: ``owner``, ``lead_id``, ``context``,
  ``ai_360`` and the scenes' ``outdoor`` and ``surroundings`` have no counterpart in
  ``TourManifest`` and never reach an output file. A scene's ``generated`` flag is published
  only while ``panorama.disclose`` is on; the viewer labels such scenes.
- The floor plan is copied unchanged (content-hash name, like the logo) and its pixel size is
  probed, so the viewer can place the scenes' plan positions on it without loading it first.
"""

from __future__ import annotations

import hashlib
import html
import json
import math
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from staylens.config import AppConfig
from staylens.errors import (
    ConfigError,
    FetchError,
    MediaError,
    StayLensError,
    ToolNotFoundError,
)
from staylens.fetch.http import HttpFetcher
from staylens.media.ffmpeg import probe_image, resolve_tool, run_ffmpeg
from staylens.schemas.tour import (
    ManifestBranding,
    ManifestPlan,
    ManifestScene,
    PanoData,
    TourConfig,
    TourHotspot,
    TourLink,
    TourManifest,
    TourScene,
)
from staylens.tour.reproject import (
    FlatGeometry,
    flat_geometry,
    horizontal_fov,
    pano_geometry,
    render_flat,
    render_jpeg,
    render_pano,
)

HEAD_MARKER = "<!--staylens:head-->"
SCENES_DIR = "scenes"
HASH_LENGTH = 10

VIEWER_SOURCES = (
    "index.html",
    "package.json",
    "package-lock.json",
    "tsconfig.json",
    "vite.config.ts",
    "src",
    "public",
)
NPM_TIMEOUT_S = 900.0

MAX_FLAT_SPHERE_WIDTH = 8192
"""Cap on the full-sphere width of a flat scene. ffmpeg's v360 filter keeps lookup tables for
its whole output frame (the half sphere): about 0.5 GB at this size, four times that at twice
the size. 8192 px per 360 degrees is also the detail a 2400 px wide-angle photo has."""

LINK_MARGIN_YAW = 5.0
LINK_MARGIN_TOP = 4.0
LINK_MARGIN_BOTTOM = 7.0  # the arrow's label hangs below it
HOTSPOT_MARGIN = 4.0

LOGO_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".svg"}
PLAN_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}
THUMB_ASPECT = 1.5
PANO_THUMB_HFOV = 100.0
META_DESCRIPTION_LENGTH = 300
EMAIL_PATTERN = re.compile(r"^[^\s@]+@[^\s@]+$")
URL_PATTERN = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://")

HEAD_TEXT = {
    "en": {"suffix": "Virtual tour", "preview": "Preview", "about": "Virtual tour of {title}"},
    "id": {"suffix": "Tur virtual", "preview": "Pratinjau", "about": "Tur virtual {title}"},
}
OG_LOCALE = {"en": "en_US", "id": "id_ID"}


@dataclass(frozen=True)
class TourBuild:
    site_dir: Path
    manifest: TourManifest
    file_count: int
    total_bytes: int


# ---------------------------------------------------------------- viewer


def _newest_source(viewer: Path) -> float:
    newest = 0.0
    for name in VIEWER_SOURCES:
        path = viewer / name
        files = [p for p in path.rglob("*") if p.is_file()] if path.is_dir() else [path]
        for file in files:
            if file.is_file():
                newest = max(newest, file.stat().st_mtime)
    return newest


def _run_npm(npm: str, args: list[str], viewer: Path) -> None:
    command = [resolve_tool(npm), *args]
    try:
        proc = subprocess.run(
            command,
            cwd=viewer,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=NPM_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise StayLensError(
            f"`npm {' '.join(args)}` in {viewer} timed out after {NPM_TIMEOUT_S:.0f}s"
        ) from exc
    if proc.returncode != 0:
        tail = (proc.stdout + "\n" + proc.stderr).strip()[-1500:]
        raise StayLensError(
            f"`npm {' '.join(args)}` in {viewer} failed ({proc.returncode}):\n{tail}"
        )


def _read_template(dist: Path) -> str:
    index = dist / "index.html"
    try:
        template = index.read_text(encoding="utf-8")
    except OSError as exc:
        raise StayLensError(f"the viewer build has no index.html: {exc}") from exc
    if template.count(HEAD_MARKER) != 1:
        raise StayLensError(f"{index} must contain the marker {HEAD_MARKER} exactly once")
    return template


def viewer_dist(repo_root: Path | None = None, *, npm: str = "npm") -> Path:
    """``viewer/dist``, built with ``npm ci`` and ``npm run build`` when it is missing or older
    than the viewer sources. ToolNotFoundError without npm, StayLensError when the build fails."""
    root = repo_root if repo_root is not None else Path(__file__).resolve().parents[3]
    viewer = root / "viewer"
    if not (viewer / "package.json").is_file():
        raise StayLensError(f"the viewer sources are missing: {viewer} has no package.json")
    dist = viewer / "dist"
    index = dist / "index.html"
    if not index.is_file() or index.stat().st_mtime < _newest_source(viewer):
        _run_npm(npm, ["ci"], viewer)
        _run_npm(npm, ["run", "build"], viewer)
        if not index.is_file():
            raise StayLensError(f"`npm run build` in {viewer} produced no dist/index.html")
    _read_template(dist)
    return dist


# ---------------------------------------------------------------- sources


def _inside(media_root: Path, relative: str, what: str) -> Path:
    """``media_root / relative`` resolved; ConfigError when it leaves the media root."""
    root = media_root.resolve()
    candidate = (root / relative).resolve()
    if candidate == root or not candidate.is_relative_to(root):
        raise ConfigError(f"{what}: {relative!r} is not a file inside the media root {root}")
    return candidate


def _suffix(name: str) -> str:
    suffix = Path(name).suffix.lower()
    return suffix if re.fullmatch(r"\.[a-z0-9]{1,5}", suffix) else ".img"


@dataclass(frozen=True)
class _Remote:
    url: str
    http: HttpFetcher


def _locate_source(scene: TourScene, media_root: Path, http: HttpFetcher | None) -> Path | _Remote:
    """Where the scene's image comes from: a file inside the media root or an https URL."""
    what = f"scene {scene.id!r}"
    if URL_PATTERN.match(scene.source):
        parts = urlsplit(scene.source)
        if parts.scheme.lower() != "https" or not parts.netloc:
            raise ConfigError(f"{what}: only https URLs can be downloaded, got {scene.source!r}")
        if http is None:
            raise ConfigError(
                f"{what}: the source is a URL, which needs an HTTP fetcher to download"
            )
        return _Remote(scene.source, http)
    path = _inside(media_root, scene.source, what)
    if not path.is_file():
        raise MediaError(f"{what}: the image {scene.source!r} does not exist in {media_root}")
    return path


def _locate_logo(config: TourConfig, media_root: Path) -> Path | None:
    logo = config.branding.logo
    if logo is None:
        return None
    path = _inside(media_root, logo, "branding.logo")
    if path.suffix.lower() not in LOGO_SUFFIXES:
        raise ConfigError(f"branding.logo: {logo!r} is not a PNG, JPEG, WebP or SVG file")
    if not path.is_file():
        raise MediaError(f"branding.logo: {logo!r} does not exist in {media_root}")
    return path


def _locate_plan(config: TourConfig, media_root: Path) -> Path | None:
    plan = config.plan
    if plan is None:
        return None
    path = _inside(media_root, plan, "plan")
    if path.suffix.lower() not in PLAN_SUFFIXES:
        raise ConfigError(f"plan: {plan!r} is not a PNG, JPEG or WebP file")
    if not path.is_file():
        raise MediaError(f"plan: {plan!r} does not exist in {media_root}")
    return path


def _fetch_source(scene: TourScene, source: Path | _Remote, work: Path, stem: str) -> str:
    """Put the scene's source image into ``work`` and return its file name there."""
    if isinstance(source, Path):
        name = f"{stem}{_suffix(source.name)}"
        shutil.copyfile(source, work / name)
        return name
    name = f"{stem}{_suffix(urlsplit(source.url).path)}"
    try:
        source.http.download(source.url, work / name)
    except FetchError as exc:
        raise FetchError(f"scene {scene.id!r}: {exc}", url=exc.url, status=exc.status) from exc
    return name


# ---------------------------------------------------------------- scene images


def _clamp(value: float, low: float, high: float) -> float:
    """``value`` inside [low, high]; the middle when the interval is empty."""
    if low > high:
        return round((low + high) / 2, 3)
    return min(high, max(low, value))


def clamp_links(
    links: list[TourLink], yaw_range: tuple[float, float], pitch_range: tuple[float, float]
) -> list[TourLink]:
    """Links moved inside the viewable range, far enough from its edge to stay fully visible."""
    return [
        link.model_copy(
            update={
                "yaw": _clamp(
                    link.yaw, yaw_range[0] + LINK_MARGIN_YAW, yaw_range[1] - LINK_MARGIN_YAW
                ),
                "pitch": _clamp(
                    link.pitch,
                    pitch_range[0] + LINK_MARGIN_BOTTOM,
                    pitch_range[1] - LINK_MARGIN_TOP,
                ),
            }
        )
        for link in links
    ]


def clamp_hotspots(
    hotspots: list[TourHotspot], yaw_range: tuple[float, float], pitch_range: tuple[float, float]
) -> list[TourHotspot]:
    return [
        hotspot.model_copy(
            update={
                "yaw": _clamp(
                    hotspot.yaw, yaw_range[0] + HOTSPOT_MARGIN, yaw_range[1] - HOTSPOT_MARGIN
                ),
                "pitch": _clamp(
                    hotspot.pitch,
                    pitch_range[0] + HOTSPOT_MARGIN,
                    pitch_range[1] - HOTSPOT_MARGIN,
                ),
            }
        )
        for hotspot in hotspots
    ]


def _even(value: float) -> int:
    return max(2, 2 * round(value / 2))


def _publish(work: Path, name: str, scenes_dir: Path, stem: str) -> str:
    """Move ``work/name`` to ``scenes/<stem>-<content hash><suffix>``; return its site URL."""
    source = work / name
    digest = hashlib.sha256(source.read_bytes()).hexdigest()[:HASH_LENGTH]
    target = scenes_dir / f"{stem}-{digest}{source.suffix}"
    shutil.move(source, target)
    return f"{SCENES_DIR}/{target.name}"


def _normalise(cfg: AppConfig, source: str, normal: str, limit: str, work: Path) -> tuple[int, int]:
    """Decode ``source`` with its EXIF orientation applied, size-limited by the scale filter
    ``limit``, into the BMP ``normal``; returns the size of what a viewer of the photo sees."""
    run_ffmpeg(
        cfg.tools.ffmpeg,
        ["-i", source, "-vf", limit, "-frames:v", "1", "-pix_fmt", "bgr24", normal],
        cwd=work,
    )
    size = probe_image(cfg.tools.ffprobe, work / normal)
    return size.width, size.height


def _render_pano_scene(
    scene: TourScene, cfg: AppConfig, work: Path, source: str, normal: str, image: str, thumb: str
) -> PanoData:
    ffmpeg, tour = cfg.tools.ffmpeg, cfg.tour
    # Checked on the file as supplied, so the error quotes the size the owner knows.
    original = probe_image(cfg.tools.ffprobe, work / source)
    pano_geometry(original.width, original.height, max_width=tour.pano_max_width)
    limit = f"scale='min(iw,{tour.pano_max_width})':-2:flags=lanczos"
    width, height = _normalise(cfg, source, normal, limit, work)
    sphere = pano_geometry(width, height, max_width=tour.pano_max_width)
    render_pano(ffmpeg, sphere, normal, image, cwd=work, quality=tour.jpeg_quality)
    thumb_width = _even(min(tour.thumb_width, sphere.width))
    thumb_height = _even(thumb_width / THUMB_ASPECT)
    half_height = math.tan(math.radians(PANO_THUMB_HFOV) / 2) / THUMB_ASPECT
    # Scaled down first: v360 samples without a low-pass filter and would alias.
    view = (
        f"scale={4 * thumb_width}:{2 * thumb_width}:flags=lanczos,"
        f"v360=input=equirect:output=flat:h_fov={PANO_THUMB_HFOV:g}"
        f":v_fov={math.degrees(2 * math.atan(half_height)):.4f}"
        f":yaw={scene.initial_yaw:.4f}:pitch={scene.initial_pitch:.4f}"
        f":w={thumb_width}:h={thumb_height}:interp=linear"
    )
    render_jpeg(ffmpeg, normal, thumb, view, cwd=work, quality=tour.jpeg_quality)
    return sphere.pano


def _render_flat_scene(
    scene: TourScene, cfg: AppConfig, work: Path, source: str, normal: str, image: str, thumb: str
) -> FlatGeometry:
    ffmpeg, tour = cfg.tools.ffmpeg, cfg.tour
    edge = tour.flat_long_edge
    # The longer edge is limited; -2 keeps the aspect ratio and an even size.
    wide, tall = f"min(iw,{edge})", f"min(ih,{edge})"
    limit = f"scale='if(gte(iw,ih),{wide},-2)':'if(gte(iw,ih),-2,{tall})':flags=lanczos"
    width, height = _normalise(cfg, source, normal, limit, work)
    hfov = (
        scene.hfov
        if scene.hfov is not None
        else horizontal_fov(width, height, tour.default_flat_hfov)
    )
    flat = flat_geometry(
        width, height, hfov, long_edge=edge, max_sphere_width=MAX_FLAT_SPHERE_WIDTH
    )
    render_flat(ffmpeg, flat, normal, image, cwd=work, quality=tour.jpeg_quality)
    thumb_width = _even(min(tour.thumb_width, width))
    view = f"scale={thumb_width}:-2:flags=lanczos"
    render_jpeg(ffmpeg, normal, thumb, view, cwd=work, quality=tour.jpeg_quality)
    return flat


def _build_scene(
    scene: TourScene,
    source: Path | _Remote,
    position: int,
    work: Path,
    scenes_dir: Path,
    cfg: AppConfig,
) -> ManifestScene:
    fetched = _fetch_source(scene, source, work, f"source-{position}")
    names = (f"normal-{position}.bmp", f"image-{position}.jpg", f"thumb-{position}.jpg")
    normal, image, thumb = names
    yaw_range: tuple[float, float] | None = None
    pitch_range: tuple[float, float] | None = None
    links, hotspots = scene.links, scene.hotspots
    try:
        if scene.kind == "equirect":
            pano = _render_pano_scene(scene, cfg, work, fetched, normal, image, thumb)
        else:
            flat = _render_flat_scene(scene, cfg, work, fetched, normal, image, thumb)
            pano, yaw_range, pitch_range = flat.pano, flat.yaw_range, flat.pitch_range
            links = clamp_links(links, flat.yaw_range, flat.pitch_range)
            hotspots = clamp_hotspots(hotspots, flat.yaw_range, flat.pitch_range)
    except MediaError as exc:
        raise MediaError(f"scene {scene.id!r} ({scene.source}): {exc}") from exc
    (work / normal).unlink()
    (work / fetched).unlink()
    return ManifestScene(
        id=scene.id,
        title=scene.title,
        kind=scene.kind,
        image=_publish(work, image, scenes_dir, scene.id),
        thumb=_publish(work, thumb, scenes_dir, f"{scene.id}-thumb"),
        pano=pano,
        yaw_range=yaw_range,
        pitch_range=pitch_range,
        links=links,
        hotspots=hotspots,
        initial_yaw=scene.initial_yaw,
        initial_pitch=scene.initial_pitch,
        generated=scene.generated and cfg.panorama.disclose,
        plan_position=scene.plan_position,
    )


def _copy_logo(logo: Path | None, scenes_dir: Path) -> str | None:
    if logo is None:
        return None
    digest = hashlib.sha256(logo.read_bytes()).hexdigest()[:HASH_LENGTH]
    target = scenes_dir / f"logo-{digest}{logo.suffix.lower()}"
    shutil.copyfile(logo, target)
    return f"{SCENES_DIR}/{target.name}"


def _probe_plan(plan: Path | None, cfg: AppConfig) -> tuple[int, int] | None:
    if plan is None:
        return None
    try:
        info = probe_image(cfg.tools.ffprobe, plan)
    except MediaError as exc:
        raise MediaError(f"plan ({plan.name}): {exc}") from exc
    return info.width, info.height


def _copy_plan(
    plan: Path | None, size: tuple[int, int] | None, scenes_dir: Path
) -> ManifestPlan | None:
    if plan is None or size is None:
        return None
    digest = hashlib.sha256(plan.read_bytes()).hexdigest()[:HASH_LENGTH]
    target = scenes_dir / f"plan-{digest}{plan.suffix.lower()}"
    shutil.copyfile(plan, target)
    return ManifestPlan(image=f"{SCENES_DIR}/{target.name}", width=size[0], height=size[1])


# ---------------------------------------------------------------- page head


def render_head(manifest: TourManifest) -> str:
    """The per-tour ``<head>`` block; every value from the tour is HTML-escaped."""
    text = HEAD_TEXT[manifest.locale]
    title = f"{manifest.title} · {text['suffix']}"
    if manifest.preview:
        title = f"{title} ({text['preview']})"
    about = manifest.description or manifest.subtitle or text["about"].format(title=manifest.title)
    about = " ".join(about.split())
    if len(about) > META_DESCRIPTION_LENGTH:
        about = about[: META_DESCRIPTION_LENGTH - 1].rstrip() + "…"
    start = next(scene for scene in manifest.scenes if scene.id == manifest.start_scene)
    robots = "noindex, nofollow" if manifest.preview else "index, follow"

    def esc(value: str) -> str:
        return html.escape(value, quote=True)

    lines = [
        f"<title>{esc(title)}</title>",
        f'<meta name="description" content="{esc(about)}" />',
        f'<meta name="robots" content="{robots}" />',
        f'<meta name="theme-color" content="{esc(manifest.branding.background_color)}" />',
        '<meta property="og:type" content="website" />',
        f'<meta property="og:title" content="{esc(manifest.title)}" />',
        f'<meta property="og:description" content="{esc(about)}" />',
        f'<meta property="og:image" content="{esc(start.thumb)}" />',
        f'<meta property="og:locale" content="{OG_LOCALE[manifest.locale]}" />',
        '<meta name="twitter:card" content="summary_large_image" />',
    ]
    return "\n    ".join(lines)


# ---------------------------------------------------------------- site


def _swap_in(built: Path, out_dir: Path) -> None:
    """Replace ``out_dir`` with ``built``; the previous site is restored if that fails."""
    previous = out_dir.with_name(f".{out_dir.name}.previous")
    had_site = out_dir.exists()
    try:
        if previous.exists():
            shutil.rmtree(previous)
        if had_site:
            out_dir.rename(previous)
        try:
            built.rename(out_dir)
        except OSError:
            if had_site:
                previous.rename(out_dir)
            raise
    except OSError as exc:
        raise StayLensError(
            f"cannot replace {out_dir} with the new build (is a file in it open?): {exc}"
        ) from exc
    # A file of the old site that is still open (Windows) only delays this to the next build.
    shutil.rmtree(previous, ignore_errors=True)


def build_site(
    config: TourConfig,
    media_root: Path,
    out_dir: Path,
    cfg: AppConfig,
    *,
    dist: Path | None = None,
    http: HttpFetcher | None = None,
) -> TourBuild:
    """Write the complete static site of ``config`` to ``out_dir``.

    Scene sources are paths inside ``media_root`` or https URLs (downloaded through ``http``).
    ConfigError for a missing tour id, a path outside the media root or a URL without ``http``;
    MediaError naming the scene for an image that cannot be read. ``out_dir`` is only replaced
    once the whole site has been built.
    """
    if config.id is None:
        raise ConfigError("the tour has no id yet: it is assigned when the tour is ordered")
    email = config.contact.email
    if email is not None and not EMAIL_PATTERN.fullmatch(email):
        raise ConfigError(f"contact.email {email!r} is not an email address")
    sources = [_locate_source(scene, media_root, http) for scene in config.scenes]
    logo = _locate_logo(config, media_root)
    plan = _locate_plan(config, media_root)
    try:
        resolve_tool(cfg.tools.ffmpeg)
        resolve_tool(cfg.tools.ffprobe)
    except ToolNotFoundError as exc:
        raise ToolNotFoundError(f"building a tour needs ffmpeg and ffprobe: {exc}") from exc
    plan_size = _probe_plan(plan, cfg)
    viewer = dist if dist is not None else viewer_dist(npm=cfg.tools.npm)
    template = _read_template(viewer)

    # Fixed names next to the target: whatever a killed build left behind is removed here.
    out_dir.parent.mkdir(parents=True, exist_ok=True)
    built = out_dir.with_name(f".{out_dir.name}.building")
    if built.exists():
        shutil.rmtree(built)
    try:
        scenes_dir, work = built / SCENES_DIR, built / ".work"
        scenes_dir.mkdir(parents=True)
        work.mkdir()
        for entry in viewer.iterdir():
            if entry.name == "index.html":
                continue
            if entry.is_dir():
                shutil.copytree(entry, built / entry.name, dirs_exist_ok=True)
            else:
                shutil.copyfile(entry, built / entry.name)
        scenes = [
            _build_scene(scene, source, position, work, scenes_dir, cfg)
            for position, (scene, source) in enumerate(zip(config.scenes, sources, strict=True))
        ]
        shutil.rmtree(work)
        manifest = TourManifest(
            id=config.id,
            slug=config.slug,
            title=config.title,
            subtitle=config.subtitle,
            description=config.description,
            locale=config.locale,
            preview=config.preview,
            start_scene=config.start_scene or config.scenes[0].id,
            scenes=scenes,
            branding=ManifestBranding(
                primary_color=config.branding.primary_color,
                accent_color=config.branding.accent_color,
                background_color=config.branding.background_color,
                logo=_copy_logo(logo, scenes_dir),
            ),
            contact=config.contact,
            autorotate=config.autorotate,
            plan=_copy_plan(plan, plan_size, scenes_dir),
        )
        (built / "index.html").write_text(
            template.replace(HEAD_MARKER, render_head(manifest)), encoding="utf-8", newline="\n"
        )
        (built / "tour.json").write_text(
            json.dumps(manifest.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        if config.preview:
            (built / "robots.txt").write_text(
                "User-agent: *\nDisallow: /\n", encoding="utf-8", newline="\n"
            )
        files = [path for path in built.rglob("*") if path.is_file()]
        total_bytes = sum(path.stat().st_size for path in files)
        _swap_in(built, out_dir)
    except BaseException:
        shutil.rmtree(built, ignore_errors=True)
        raise
    return TourBuild(
        site_dir=out_dir, manifest=manifest, file_count=len(files), total_bytes=total_bytes
    )
