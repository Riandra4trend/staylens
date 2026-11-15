"""The provisioning runner: an order goes through seven idempotent steps to a live tour.

    validate -> media -> build -> repo -> deploy -> verify -> notify

State lives in the registry, one row per step, so a run can stop anywhere and the next
``run_tour`` continues at the first step that is not done. Design decisions:

- A step is a function of the registry and the injected collaborators and returns its output
  (stored with the step) or ``None`` when there was nothing to do (stored as skipped). Every
  step can run again after a partial run without harm.
- Failures are classified, not swallowed. ``ProvisionError.retryable`` decides for errors the
  steps raise themselves; fetch errors, temporary mail errors and file system errors are
  retryable; every other StayLens error (configuration, a missing tool, unusable media) is
  not. A retryable step is tried again after 30 s, 2 min and 8 min; after that, or at once
  for a non-retryable failure, the tour is left ``failed`` with the error recorded and
  ``run_tour`` returns it. An exception that is not a StayLens error is a defect: the state
  is recorded as failed and the exception propagates.
- ``media`` makes the order self-contained: every source is copied (or downloaded) into the
  tour's own directory and the stored configuration is rewritten to those paths, so later
  steps, the repository and any rebuild depend on nothing outside it. An order with
  ``ai_360`` gets its flat scenes turned into generated 360 spheres here, once: the build
  step and every rebuild use the spheres as they are.
- ``deploy`` routes every host whose site is in the Worker: live tours and tours that are
  deployed but not verified yet. Leaving the latter out would detach them again.
- ``verify`` counts its waits instead of reading a clock, so the injected ``sleep`` fully
  controls time.
"""

from __future__ import annotations

import shutil
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import httpx

from staylens.config import AppConfig
from staylens.errors import FetchError, MailerError, ProvisionError, StayLensError
from staylens.fetch.http import HttpFetcher
from staylens.media.ffmpeg import probe_image
from staylens.panorama import PanoramaMaker, SceneContext
from staylens.panorama.context import OUTDOOR_ROOMS
from staylens.provision import tail
from staylens.provision.edge import EdgeHost
from staylens.provision.github import GitHubHost, write_snapshot
from staylens.provision.slugs import hostname_for, validate_slug
from staylens.schemas.common import utcnow
from staylens.schemas.media import LocalPhoto
from staylens.schemas.outreach import Mailer, OutgoingEmail
from staylens.schemas.tour import TourConfig, TourOwner, TourRecord
from staylens.sources.common import classify_room
from staylens.storage.db import Registry
from staylens.storage.io import read_json
from staylens.storage.workspace import Workspace

STEPS = ("validate", "media", "build", "repo", "deploy", "verify", "notify")
RETRY_DELAYS_S = (30.0, 120.0, 480.0)
VERIFY_INTERVAL_S = 10.0
SCENES_DIR = "scenes"
PANORAMA_DIR = "panoramas"  # where PanoramaMaker puts the spheres it makes under a root

Sleep = Callable[[float], None]
StepOutput = dict[str, object]


class BuiltSite(Protocol):
    @property
    def site_dir(self) -> Path: ...
    @property
    def file_count(self) -> int: ...
    @property
    def total_bytes(self) -> int: ...


class SiteBuilder(Protocol):
    """The signature of ``staylens.tour.build.build_site``."""

    def __call__(
        self,
        config: TourConfig,
        media_root: Path,
        out_dir: Path,
        cfg: AppConfig,
        *,
        dist: Path | None = None,
        http: HttpFetcher | None = None,
    ) -> BuiltSite: ...


@dataclass
class ProvisionDeps:
    cfg: AppConfig
    workspace: Workspace
    build_site: SiteBuilder
    github: GitHubHost
    edge: EdgeHost
    http: HttpFetcher
    verify_client: httpx.Client
    mailer: Mailer | None = None
    panoramas: PanoramaMaker | None = None


@dataclass(frozen=True)
class _Context:
    db: Registry
    tour: TourRecord
    deps: ProvisionDeps
    sleep: Sleep

    @property
    def host(self) -> str:
        return hostname_for(self.tour.slug, self.deps.cfg)

    @property
    def tour_dir(self) -> Path:
        return self.deps.workspace.tour_dir(self.tour.slug)


# ------------------------------------------------------------ orders


def create_order(db: Registry, cfg: AppConfig, config: TourConfig, media_root: Path) -> TourRecord:
    """Store a tour order as queued. Assigns the tour id when the config has none."""
    tour_id = config.id or str(uuid.uuid4())
    validate_slug(config.slug, db, cfg)
    if db.get_tour(tour_id) is not None:
        raise ProvisionError("validate", f"tour {tour_id} is already ordered", retryable=False)
    stored = config.model_copy(update={"id": tour_id})
    return db.create_tour(tour_id, stored, str(media_root.resolve()))


# Steps a replaced order runs again. notify is left as it is: the owner was told the address
# once, and it does not change.
REBUILT_STEPS = ("validate", "media", "build", "repo", "deploy", "verify")


def replace_order(
    db: Registry, cfg: AppConfig, tour_id: str, config: TourConfig, media_root: Path
) -> TourRecord:
    """Make ``config`` the order of the existing tour ``tour_id`` and queue it to be built
    again: same id, address and repository. The current site stays online until the new one
    is deployed. ProvisionError when the tour does not exist or ``config`` is for another
    slug."""
    existing = db.get_tour(tour_id)
    if existing is None or existing.tour_id != tour_id:
        raise ProvisionError("validate", f"no tour with id {tour_id}", retryable=False)
    if config.slug != existing.slug:
        raise ProvisionError(
            "validate",
            f"tour {tour_id} lives at {existing.slug!r}; an order for {config.slug!r} cannot "
            "replace it",
            retryable=False,
        )
    stored = config.model_copy(update={"id": tour_id})
    if stored.owner is None and existing.config.owner is not None:
        # An order that names no owner keeps the one the tour was sold to.
        stored = stored.model_copy(update={"owner": existing.config.owner})
    db.update_tour(
        tour_id,
        config=stored,
        media_root=str(media_root.resolve()),
        status="queued",
        error=None,
    )
    for key in REBUILT_STEPS:
        db.set_step(tour_id, key, "pending", output={})
    record = db.get_tour(tour_id)
    assert record is not None
    return record


# ------------------------------------------------------------ steps


def _is_url(source: str) -> bool:
    return "://" in source


def _local_source(root: Path, source: str) -> Path:
    """The file a relative source names; it must exist and lie inside the media root."""
    base = root.resolve()
    path = (base / source).resolve()
    if not path.is_relative_to(base):
        raise ProvisionError("media", f"source {source!r} leaves the media root", retryable=False)
    if not path.is_file():
        raise ProvisionError("media", f"source {source!r} was not found in {base}", retryable=False)
    return path


def _sources(config: TourConfig) -> list[str]:
    sources = [scene.source for scene in config.scenes]
    if config.branding.logo:
        sources.append(config.branding.logo)
    if config.plan:
        sources.append(config.plan)
    return sources


def _validate(ctx: _Context) -> StepOutput:
    tour, db = ctx.tour, ctx.db
    host = ctx.host
    validate_slug(tour.slug, db, ctx.deps.cfg, own_tour_id=tour.tour_id)
    if tour.config.id != tour.tour_id or tour.config.slug != tour.slug:
        raise ProvisionError(
            "validate", "the stored configuration does not match its order", retryable=False
        )
    root = Path(tour.media_root)
    for source in _sources(tour.config):
        if _is_url(source):
            if not source.startswith("https://"):
                raise ProvisionError(
                    "validate", f"source {source!r} must be an https URL", retryable=False
                )
        else:
            _local_source(root, source)
    db.update_tour(tour.tour_id, hostname=host)
    return {"hostname": host}


def sniff_image_suffix(head: bytes) -> str | None:
    """File suffix for the image format the first bytes of a download announce."""
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return ".webp"
    if head[4:12] in (b"ftypavif", b"ftypavis"):
        return ".avif"
    if b"<svg" in head.lower():
        return ".svg"
    return None


def _media(ctx: _Context) -> StepOutput:
    tour, http = ctx.tour, ctx.deps.http
    root = Path(tour.media_root)
    media_dir = ctx.tour_dir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    downloaded = 0

    def localize(source: str, stem: str) -> str:
        """Bring one source to ``media/<stem>.<ext>``; returns its path relative to media/."""
        nonlocal downloaded
        if _is_url(source):
            part = media_dir / f"{stem}.download"
            http.download(source, part)
            with part.open("rb") as handle:
                suffix = sniff_image_suffix(handle.read(512))
            if suffix is None:
                part.unlink()
                raise ProvisionError("media", f"{source} is not an image", retryable=False)
            dest = media_dir / f"{stem}{suffix}"
            part.replace(dest)
            downloaded += 1
        else:
            src = _local_source(root, source)
            dest = media_dir / f"{stem}{src.suffix.lower()}"
            dest.parent.mkdir(parents=True, exist_ok=True)
            if src != dest.resolve():
                shutil.copyfile(src, dest)
        return dest.relative_to(media_dir).as_posix()

    (media_dir / SCENES_DIR).mkdir(exist_ok=True)
    scenes = [
        scene.model_copy(update={"source": localize(scene.source, f"{SCENES_DIR}/{scene.id}")})
        for scene in tour.config.scenes
    ]
    branding = tour.config.branding
    if branding.logo:
        branding = branding.model_copy(update={"logo": localize(branding.logo, "logo")})
    plan = localize(tour.config.plan, "plan") if tour.config.plan else None
    config = tour.config.model_copy(update={"scenes": scenes, "branding": branding, "plan": plan})
    spheres = 0
    if config.ai_360:
        config, spheres = _make_spheres(ctx, config, media_dir)

    kept = {(media_dir / source).resolve() for source in _sources(config)}
    for path in media_dir.rglob("*"):
        if path.is_file() and path.resolve() not in kept and not _is_sphere_cache(path, media_dir):
            path.unlink()
    ctx.db.update_tour(tour.tour_id, config=config, media_root=str(media_dir))
    return {
        "media_root": str(media_dir),
        "files": len(kept),
        "downloaded": downloaded,
        "spheres": spheres,
    }


def _is_sphere_cache(path: Path, media_dir: Path) -> bool:
    """Files the panorama maker keeps beside a sphere (its record and the generated image),
    so a repeated media step does not generate the same sphere again."""
    return path.parent == media_dir / PANORAMA_DIR and path.suffix in (".json", ".png")


def _make_spheres(ctx: _Context, config: TourConfig, media_dir: Path) -> tuple[TourConfig, int]:
    """Every flat scene turned into a 360 sphere generated around its photo (``ai_360``)."""
    maker = ctx.deps.panoramas
    if maker is None:
        raise ProvisionError(
            "media",
            "the order asks for 360 spheres (ai_360) but panorama.enabled is off",
            retryable=False,
        )
    cfg = ctx.deps.cfg
    context = config.context or config.description or ""
    scenes = []
    made = 0
    for position, scene in enumerate(config.scenes):
        if scene.kind != "flat":
            scenes.append(scene)
            continue
        info = probe_image(cfg.tools.ffprobe, media_dir / scene.source)
        photo = LocalPhoto(
            index=position,
            path=scene.source,
            url=scene.source,
            width=info.width,
            height=info.height,
        )
        outdoor = scene.outdoor
        if outdoor is None:
            outdoor = classify_room(scene.title) in OUTDOOR_ROOMS
        sphere = maker.make(
            photo,
            media_dir,
            SceneContext(
                title=scene.title,
                outdoor=outdoor,
                surroundings=scene.surroundings or "",
                property_context=context,
            ),
            hfov=scene.hfov or cfg.tour.default_flat_hfov,
        )
        scenes.append(
            scene.model_copy(
                update={
                    "kind": "equirect",
                    "source": sphere.path,
                    "generated": True,
                    "initial_yaw": sphere.photo_yaw,
                    "initial_pitch": sphere.photo_pitch,
                }
            )
        )
        made += 1
    return config.model_copy(update={"scenes": scenes}), made


def _build(ctx: _Context) -> StepOutput:
    tour = ctx.tour
    built = ctx.deps.build_site(
        tour.config, Path(tour.media_root), ctx.tour_dir / "site", ctx.deps.cfg, http=ctx.deps.http
    )
    manifest = built.site_dir / "tour.json"
    if not manifest.is_file() or read_json(manifest).get("id") != tour.tour_id:
        raise ProvisionError(
            "build", f"the built site in {built.site_dir} does not carry this tour's id",
            retryable=False,
        )  # fmt: skip
    return {
        "site_dir": str(built.site_dir),
        "file_count": built.file_count,
        "total_bytes": built.total_bytes,
    }


def _repo(ctx: _Context) -> StepOutput:
    tour, github = ctx.tour, ctx.deps.github
    name = f"{ctx.deps.cfg.github.repo_prefix}{tour.slug}"
    full_name = github.ensure_repo(name, f"Virtual tour: {tour.config.title}", tour.tour_id)
    ctx.db.update_tour(tour.tour_id, repo=full_name)
    snapshot = write_snapshot(
        tour.config, Path(tour.media_root), ctx.tour_dir / "repo", live_url=f"https://{ctx.host}/"
    )
    commit = github.push_snapshot(
        name, snapshot, f"Publish tour {tour.slug}: configuration and media"
    )
    return {"repo": full_name, "commit": commit}


def _deploy(ctx: _Context) -> StepOutput:
    tour, db, edge = ctx.tour, ctx.db, ctx.deps.edge
    site_dir = db.get_step(tour.tour_id, "build").output.get("site_dir")
    if not isinstance(site_dir, str):
        raise ProvisionError("deploy", "the build step recorded no site", retryable=False)
    files = edge.put_site(tour.slug, Path(site_dir))
    others = _routed_hosts(db, tour.tour_id)
    edge.prepare(sorted(others | {ctx.host}), db.list_previews())
    # A tour that went live before owns its host: coming back from offline, its DNS record
    # is still there and must not be mistaken for somebody else's.
    own = {ctx.host} if tour.live_at is not None else set()
    output = edge.deploy(known_hosts=others | own)
    return {"files": files, "hosts": len(others) + 1, "wrangler": tail(output, 12)}


def _routed_hosts(db: Registry, except_tour: str) -> set[str]:
    """Hosts whose site is in the Worker: live tours, and tours deployed but not verified yet.
    Leaving the latter out would detach them again; offline tours are left out on purpose."""
    return {
        other.hostname
        for other in db.list_tours()
        if other.tour_id != except_tour
        and other.hostname
        and other.status != "offline"
        and (other.status == "live" or db.get_step(other.tour_id, "deploy").status == "done")
    }


def take_offline(db: Registry, tour_id: str, edge: EdgeHost) -> str:
    """Take a tour off the web and keep it: its site leaves the Worker, so the address answers
    404, while the order, the build and the repository stay. ``run_tour`` puts the same build
    back (deploy and verify run again); a replaced order rebuilds it first. When the deploy
    fails, the site is put back and the tour stays as it was. Returns wrangler's output."""
    tour = db.get_tour(tour_id)
    if tour is None or tour.tour_id != tour_id:
        raise ProvisionError("deploy", f"no tour with id {tour_id}", retryable=False)
    site_dir = db.get_step(tour_id, "build").output.get("site_dir")
    had_site = edge.remove_site(tour.slug)
    others = _routed_hosts(db, tour_id)
    try:
        edge.prepare(sorted(others), db.list_previews())
        output = edge.deploy(known_hosts=others)
    except StayLensError:
        if had_site and isinstance(site_dir, str) and Path(site_dir).is_dir():
            edge.put_site(tour.slug, Path(site_dir))
        raise
    for key in ("deploy", "verify"):
        db.set_step(tour_id, key, "pending", output={})
    db.update_tour(tour_id, status="offline", error=None)
    return output


def _verify(ctx: _Context) -> StepOutput:
    tour, client = ctx.tour, ctx.deps.verify_client
    url = f"https://{ctx.host}/tour.json"
    polls = max(1, int(ctx.deps.cfg.hosting.verify_timeout_s // VERIFY_INTERVAL_S) + 1)
    seen = "no answer"
    for poll in range(polls):
        if poll:
            ctx.sleep(VERIFY_INTERVAL_S)
        try:
            response = client.get(url, headers={"cache-control": "no-cache"})
        except httpx.HTTPError as exc:
            seen = f"{type(exc).__name__}: {exc}"
            continue
        if response.status_code != 200:
            seen = f"HTTP {response.status_code}"
            continue
        try:
            served = response.json().get("id")
        except (ValueError, AttributeError):
            seen = "HTTP 200 without a tour manifest"
            continue
        if served == tour.tour_id:
            return {"url": url, "polls": poll + 1}
        seen = f"a manifest with tour id {served!r}"
    raise ProvisionError(
        "verify",
        f"{url} did not serve this tour within "
        f"{ctx.deps.cfg.hosting.verify_timeout_s:.0f} s (last seen: {seen})",
    )


def _owner_email(ctx: _Context, owner: TourOwner) -> OutgoingEmail:
    tour, sender = ctx.tour, ctx.deps.cfg.sender
    url = f"https://{ctx.host}/"
    signature = "\n".join(
        part for part in (sender.sender_name, sender.company_name, sender.website) if part.strip()
    )
    if tour.config.locale == "id":
        subject = f"Tur virtual Anda sudah tayang: {tour.config.title}"
        text = (
            f"Halo {owner.name},\n\n"
            f"Tur virtual untuk {tour.config.title} sudah tayang di alamat berikut:\n\n"
            f"{url}\n\n"
            "Tautan ini bisa langsung dibagikan ke tamu, dipasang di situs web dan dipakai di "
            "listing Anda. Balas email ini bila ada yang perlu diubah.\n"
        )
    else:
        subject = f"Your virtual tour is live: {tour.config.title}"
        text = (
            f"Hello {owner.name},\n\n"
            f"The virtual tour of {tour.config.title} is now live at:\n\n"
            f"{url}\n\n"
            "You can share this link with guests, add it to your website and use it in your "
            "listings. Reply to this email if anything should be changed.\n"
        )
    if signature:
        text += f"\n{signature}\n"
    return OutgoingEmail(
        to=owner.email,
        subject=subject,
        text=text,
        reply_to=sender.reply_to.strip() or None,
    )


def _notify(ctx: _Context) -> StepOutput | None:
    owner, mailer = ctx.tour.config.owner, ctx.deps.mailer
    if owner is None or mailer is None:
        return None
    result = mailer.send(_owner_email(ctx, owner))
    return {"to": owner.email, "provider": result.provider, "provider_id": result.provider_id}


_STEP_FUNCTIONS: dict[str, Callable[[_Context], StepOutput | None]] = {
    "validate": _validate,
    "media": _media,
    "build": _build,
    "repo": _repo,
    "deploy": _deploy,
    "verify": _verify,
    "notify": _notify,
}


# ------------------------------------------------------------ runner


def _retryable(exc: StayLensError | OSError) -> bool:
    if isinstance(exc, ProvisionError):
        return exc.retryable
    if isinstance(exc, MailerError):
        return not exc.permanent
    return isinstance(exc, FetchError | OSError)


def run_tour(
    db: Registry, tour_id: str, deps: ProvisionDeps, *, sleep: Sleep = time.sleep
) -> TourRecord:
    """Run the pending steps of a tour in order and return its record: ``live`` when every
    step is done, ``failed`` (with ``error``) when a step gave up. Running a failed tour
    again resumes at the failed step."""

    def current() -> TourRecord:
        record = db.get_tour(tour_id)
        if record is None or record.tour_id != tour_id:
            raise ProvisionError("validate", f"no tour with id {tour_id}", retryable=False)
        return record

    if current().status == "live":
        return current()
    db.update_tour(tour_id, status="provisioning", error=None)

    for key in STEPS:
        if db.get_step(tour_id, key).status in ("done", "skipped"):
            continue
        for delay in (*RETRY_DELAYS_S, None):
            db.set_step(tour_id, key, "running", count_attempt=True)
            try:
                output = _STEP_FUNCTIONS[key](_Context(db, current(), deps, sleep))
            except (StayLensError, OSError) as exc:
                message = str(exc) if isinstance(exc, ProvisionError) else f"[{key}] {exc}"
                db.set_step(tour_id, key, "failed", error=message)
                if delay is None or not _retryable(exc):
                    db.update_tour(tour_id, status="failed", error=message)
                    return current()
                sleep(delay)
            except BaseException as exc:
                message = f"[{key}] {type(exc).__name__}: {exc}"
                db.set_step(tour_id, key, "failed", error=message)
                db.update_tour(tour_id, status="failed", error=message)
                raise
            else:
                if output is None:
                    db.set_step(tour_id, key, "skipped")
                else:
                    db.set_step(tour_id, key, "done", output=output)
                break

    db.update_tour(tour_id, status="live", error=None, live_at=utcnow())
    return current()
