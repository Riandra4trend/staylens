from __future__ import annotations

import dataclasses
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from staylens.config import AppConfig
from staylens.errors import FetchError, MailerError, ProvisionError
from staylens.fetch.http import HttpFetcher
from staylens.media.ffmpeg import run_ffmpeg
from staylens.panorama import PanoramaMaker, SceneContext
from staylens.provision import CommandResult
from staylens.provision.edge import EdgeHost
from staylens.provision.github import GitHubHost
from staylens.provision.runner import (
    STEPS,
    ProvisionDeps,
    create_order,
    replace_order,
    run_tour,
    take_offline,
)
from staylens.schemas.leads import Listing, PreviewRecord
from staylens.schemas.media import LocalPanorama, LocalPhoto
from staylens.schemas.outreach import OutgoingEmail, SendResult
from staylens.schemas.tour import TourConfig, TourRecord
from staylens.storage.db import Registry
from staylens.storage.workspace import Workspace
from support.cloudflare import ZonesApi, whoami_result

ConfigFactory = Callable[..., AppConfig]
TourFactory = Callable[..., TourConfig]

JPEG = b"\xff\xd8\xff\xe0jpeg-bytes"
PNG = b"\x89PNG\r\n\x1a\npng-bytes"
OWNER = {"name": "Maya Owner", "email": "maya@villa-sol.example"}


@dataclass
class BuiltSite:
    site_dir: Path
    file_count: int
    total_bytes: int


class World:
    """Every collaborator of the runner as a controllable fake, plus what they observed."""

    def __init__(self, cfg: AppConfig, workspace: Workspace, worker_source: Path) -> None:
        self.cfg = cfg
        self.workspace = workspace
        self.sleeps: list[float] = []
        self.builds: list[tuple[TourConfig, Path]] = []
        self.repo_calls: list[tuple[str, ...]] = []
        self.snapshots: list[set[str]] = []
        self.sent: list[OutgoingEmail] = []
        self.downloads: list[str] = []
        self.wrangler_runs = 0
        # Scripted behaviour, consumed front to back; the last entry repeats.
        self.wrangler_results = [CommandResult(0, "Deployed", "")]
        self.repo_error: Exception | None = None
        self.build_error: Exception | None = None
        self.download_error: Exception | None = None
        self.mail_error: Exception | None = None
        self.served: list[Callable[[str], httpx.Response]] = []
        self.verify_requests: list[str] = []
        self.resolving: set[str] = set()
        self.edge = EdgeHost(
            cfg,
            workspace,
            self._command,
            dns_client=httpx.Client(transport=httpx.MockTransport(self._dns)),
            api_client=ZonesApi().client,
            source_dir=worker_source,
        )

    # --- fakes

    def _command(self, argv: Any, cwd: Path | None, env: Any) -> CommandResult:
        if argv[0] == "npm":
            assert cwd is not None
            marker = cwd / "node_modules" / "wrangler" / "package.json"
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text("{}", encoding="utf-8")
            return CommandResult(0, "", "")
        if argv[-1] == "whoami":
            assert cwd is not None
            return whoami_result(cwd)
        self.wrangler_runs += 1
        results = self.wrangler_results
        return results.pop(0) if len(results) > 1 else results[0]

    def _dns(self, request: httpx.Request) -> httpx.Response:
        if request.url.params["name"] in self.resolving:
            return httpx.Response(200, json={"Status": 0, "Answer": [{"data": "192.0.2.1"}]})
        return httpx.Response(200, json={"Status": 3})

    def _verify(self, request: httpx.Request) -> httpx.Response:
        self.verify_requests.append(str(request.url))
        host = request.url.host
        if self.served:
            behaviour = self.served.pop(0) if len(self.served) > 1 else self.served[0]
            return behaviour(host)
        # Default: the edge serves whatever tour.json is published for that host's slug.
        manifest = self.workspace.edge_sites_dir / host.split(".")[0] / "tour.json"
        if request.url.path == "/tour.json" and manifest.is_file():
            return httpx.Response(200, content=manifest.read_bytes())
        return httpx.Response(404)

    def build_site(
        self,
        config: TourConfig,
        media_root: Path,
        out_dir: Path,
        cfg: AppConfig,
        *,
        dist: Path | None = None,
        http: HttpFetcher | None = None,
    ) -> BuiltSite:
        if self.build_error is not None:
            raise self.build_error
        self.builds.append((config, media_root))
        for scene in config.scenes:
            assert (media_root / scene.source).is_file()
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "index.html").write_text("<!doctype html>", encoding="utf-8")
        (out_dir / "tour.json").write_text(json.dumps({"id": config.id}), encoding="utf-8")
        return BuiltSite(out_dir, 2, 64)

    def ensure_repo(self, name: str, description: str, tour_id: str) -> str:
        if self.repo_error is not None:
            raise self.repo_error
        self.repo_calls.append(("ensure", name, tour_id))
        return f"riandra/{name}"

    def push_snapshot(self, name: str, files_dir: Path, message: str) -> str:
        self.repo_calls.append(("push", name, message))
        self.snapshots.append(
            {
                path.relative_to(files_dir).as_posix()
                for path in files_dir.rglob("*")
                if path.is_file()
            }
        )
        return "c0ffee"

    def download(self, url: str, dest: Path, *, max_bytes: int = 0) -> int:
        if self.download_error is not None:
            raise self.download_error
        self.downloads.append(url)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"<html>not an image</html>" if "broken" in url else JPEG)
        return len(JPEG)

    name = "fake-mailer"

    def send(self, email: OutgoingEmail) -> SendResult:
        if self.mail_error is not None:
            raise self.mail_error
        self.sent.append(email)
        return SendResult(provider="fake-mailer", provider_id="msg-1")

    # --- wiring

    def deps(self, *, mailer: bool = True) -> ProvisionDeps:
        return ProvisionDeps(
            cfg=self.cfg,
            workspace=self.workspace,
            build_site=self.build_site,
            github=cast(GitHubHost, self),
            edge=self.edge,
            http=cast(HttpFetcher, self),
            verify_client=httpx.Client(transport=httpx.MockTransport(self._verify)),
            mailer=self if mailer else None,
        )

    def run(self, db: Registry, tour_id: str, *, mailer: bool = True) -> TourRecord:
        return run_tour(db, tour_id, self.deps(mailer=mailer), sleep=self.sleeps.append)

    def wrangler_config(self) -> dict[str, Any]:
        return cast(dict[str, Any], json.loads(self.edge.config_path.read_text(encoding="utf-8")))

    def routed_hosts(self) -> list[str]:
        return [route["pattern"] for route in self.wrangler_config()["routes"]]


@pytest.fixture
def world(make_cfg: ConfigFactory, workspace: Workspace, worker_source: Path) -> World:
    return World(make_cfg(hosting={"verify_timeout_s": 30.0}), workspace, worker_source)


@pytest.fixture
def media_root(tmp_path: Path) -> Path:
    root = tmp_path / "delivered"
    (root / "photos").mkdir(parents=True)
    (root / "photos" / "pool.jpg").write_bytes(JPEG)
    (root / "photos" / "Suite.PNG").write_bytes(PNG)
    (root / "brand.png").write_bytes(PNG)
    return root


def statuses(db: Registry, tour_id: str) -> dict[str, str]:
    return {key: db.get_step(tour_id, key).status for key in STEPS}


def order(
    world: World, db: Registry, media_root: Path, make_tour: TourFactory, **overrides: Any
) -> TourRecord:
    overrides.setdefault("owner", OWNER)
    return create_order(db, world.cfg, make_tour(**overrides), media_root)


# ------------------------------------------------------------ create_order


def test_an_order_gets_a_uuid4_and_waits_in_the_queue(
    world: World, db: Registry, media_root: Path, make_tour: TourFactory
) -> None:
    record = order(world, db, media_root, make_tour)

    assert uuid.UUID(record.tour_id).version == 4
    assert record.config.id == record.tour_id
    assert (record.status, record.slug, record.hostname, record.live_at) == (
        "queued", "villa-sol", None, None,
    )  # fmt: skip
    assert Path(record.media_root) == media_root.resolve()
    assert db.get_tour(record.tour_id) == record


def test_an_order_keeps_an_id_it_already_has(
    world: World, db: Registry, media_root: Path, make_tour: TourFactory
) -> None:
    given = "5f0c2f0e-6c1b-4d0a-9d55-0d6e1f3a7b21"

    assert order(world, db, media_root, make_tour, id=given).tour_id == given
    with pytest.raises(ProvisionError, match="already ordered"):
        order(world, db, media_root, make_tour, id=given, slug="casa-luna")


@pytest.mark.parametrize("slug", ["www", "view", "villa-sol"])
def test_orders_with_reserved_or_taken_slugs_are_refused(
    slug: str, world: World, db: Registry, media_root: Path, make_tour: TourFactory
) -> None:
    order(world, db, media_root, make_tour, slug="villa-sol")

    with pytest.raises(ProvisionError) as caught:
        order(world, db, media_root, make_tour, slug=slug)
    assert (caught.value.step, caught.value.retryable) == ("validate", False)
    assert len(db.list_tours()) == 1


# ------------------------------------------------------------ happy path


def test_a_queued_order_becomes_a_live_tour(
    world: World, db: Registry, media_root: Path, make_tour: TourFactory, workspace: Workspace
) -> None:
    tour_id = order(world, db, media_root, make_tour).tour_id

    record = world.run(db, tour_id)

    assert record.status == "live"
    assert record.error is None
    assert record.live_at is not None
    assert record.hostname == "villa-sol.example.com"
    assert record.repo == "riandra/staylens-tour-villa-sol"
    assert statuses(db, tour_id) == dict.fromkeys(STEPS, "done")
    assert all(db.get_step(tour_id, key).attempts == 1 for key in STEPS)
    assert world.sleeps == []
    # The site is published and routed.
    published = workspace.edge_sites_dir / "villa-sol"
    assert json.loads((published / "tour.json").read_text(encoding="utf-8")) == {"id": tour_id}
    assert world.routed_hosts() == ["view.example.com", "villa-sol.example.com"]
    assert world.wrangler_runs == 1
    assert world.verify_requests == ["https://villa-sol.example.com/tour.json"]
    # Repository: ensured for this tour, then one snapshot push.
    assert [call[:2] for call in world.repo_calls] == [
        ("ensure", "staylens-tour-villa-sol"),
        ("push", "staylens-tour-villa-sol"),
    ]
    assert world.repo_calls[0][2] == tour_id
    assert world.snapshots == [
        {
            "tour.json",
            "README.md",
            ".gitattributes",
            "media/scenes/pool.jpg",
            "media/scenes/suite.png",
        }
    ]


def test_media_makes_the_order_self_contained(
    world: World, db: Registry, media_root: Path, make_tour: TourFactory, workspace: Workspace
) -> None:
    scenes = [
        {"id": "pool", "title": "Pool", "source": "photos/pool.jpg"},
        {"id": "suite", "title": "Suite", "source": "photos/Suite.PNG"},
        {"id": "view", "title": "View", "source": "https://cdn.example.net/img/9912?w=2400"},
    ]
    tour_id = order(
        world, db, media_root, make_tour, scenes=scenes, branding={"logo": "brand.png"}
    ).tour_id

    record = world.run(db, tour_id)

    media_dir = workspace.tour_dir("villa-sol") / "media"
    assert Path(record.media_root) == media_dir
    assert [scene.source for scene in record.config.scenes] == [
        "scenes/pool.jpg", "scenes/suite.png", "scenes/view.jpg",
    ]  # fmt: skip
    assert record.config.branding.logo == "logo.png"
    assert (media_dir / "scenes/pool.jpg").read_bytes() == JPEG
    assert (media_dir / "scenes/suite.png").read_bytes() == PNG
    assert (media_dir / "scenes/view.jpg").read_bytes() == JPEG
    assert (media_dir / "logo.png").read_bytes() == PNG
    assert world.downloads == ["https://cdn.example.net/img/9912?w=2400"]
    # The builder saw the rewritten config against the tour's own media directory.
    built_config, built_root = world.builds[0]
    assert built_root == media_dir
    assert built_config == record.config
    assert {path.name for path in media_dir.rglob("*") if path.is_file()} == {
        "pool.jpg", "suite.png", "view.jpg", "logo.png",
    }  # fmt: skip


class FakeSpheres:
    """Stands in for PanoramaMaker: writes one sphere file per photo, records the contexts."""

    def __init__(self) -> None:
        self.made: list[tuple[str, SceneContext, float | None]] = []

    def make(
        self,
        photo: LocalPhoto,
        root: Path,
        context: SceneContext,
        *,
        hfov: float | None = None,
        pitch: float = 0.0,
    ) -> LocalPanorama:
        self.made.append((photo.path, context, hfov))
        path = f"panoramas/{Path(photo.path).stem}.jpg"
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(JPEG)
        (root / "panoramas" / f"{Path(photo.path).stem}.json").write_text("{}", encoding="utf-8")
        return LocalPanorama(
            photo=photo.index,
            path=path,
            width=4096,
            height=2048,
            photo_hfov=hfov or 90.0,
            photo_vfov=61.9,
            model="fake",
            prompt="fake",
        )


@pytest.mark.media
def test_an_ai_360_order_gets_generated_spheres_and_its_floor_plan(
    world: World, db: Registry, media_root: Path, make_tour: TourFactory, workspace: Workspace
) -> None:
    for name in ("pool.jpg", "Suite.PNG"):  # probed, so they must be real images
        run_ffmpeg(
            "ffmpeg",
            ["-f", "lavfi", "-i", "color=c=teal:s=300x200", "-frames:v", "1", f"photos/{name}"],
            cwd=media_root,
        )
    scenes = [
        {"id": "pool", "title": "Pool", "source": "photos/pool.jpg", "hfov": 100},
        {
            "id": "suite",
            "title": "Suite",
            "source": "photos/Suite.PNG",
            "surroundings": "The bathroom door is behind the camera",
        },
    ]
    tour_id = order(
        world,
        db,
        media_root,
        make_tour,
        scenes=scenes,
        ai_360=True,
        context="A stone villa on a hill",
        plan="brand.png",
    ).tour_id
    spheres = FakeSpheres()
    deps = dataclasses.replace(world.deps(), panoramas=cast(PanoramaMaker, spheres))

    record = run_tour(db, tour_id, deps, sleep=world.sleeps.append)

    assert record.status == "live", record.error
    media_dir = workspace.tour_dir("villa-sol") / "media"
    assert [(scene.kind, scene.source, scene.generated) for scene in record.config.scenes] == [
        ("equirect", "panoramas/pool.jpg", True),
        ("equirect", "panoramas/suite.jpg", True),
    ]
    assert record.config.plan == "plan.png"
    assert (media_dir / "plan.png").read_bytes() == PNG
    pool, suite = spheres.made
    assert (pool[0], pool[1].outdoor, pool[2]) == ("scenes/pool.jpg", True, 100)
    assert (suite[1].title, suite[1].outdoor) == ("Suite", False)
    assert suite[1].surroundings == "The bathroom door is behind the camera"
    assert suite[1].property_context == "A stone villa on a hill"
    assert {path.relative_to(media_dir).as_posix() for path in media_dir.rglob("*.jpg")} == {
        "panoramas/pool.jpg", "panoramas/suite.jpg",
    }  # fmt: skip


def test_an_ai_360_order_without_the_panorama_maker_fails_at_media(
    world: World, db: Registry, media_root: Path, make_tour: TourFactory
) -> None:
    tour_id = order(world, db, media_root, make_tour, ai_360=True).tour_id

    record = world.run(db, tour_id)

    assert record.status == "failed"
    assert "panorama.enabled is off" in (record.error or "")
    assert statuses(db, tour_id)["build"] == "pending"


def test_the_owner_is_told_the_live_url(
    world: World, db: Registry, media_root: Path, make_tour: TourFactory
) -> None:
    tour_id = order(world, db, media_root, make_tour).tour_id

    world.run(db, tour_id)

    (email,) = world.sent
    assert email.to == "maya@villa-sol.example"
    assert "Villa Sol" in email.subject
    assert "https://villa-sol.example.com/" in email.text
    assert "Maya Owner" in email.text
    assert db.get_step(tour_id, "notify").output["provider_id"] == "msg-1"


@pytest.mark.parametrize(("owner", "mailer"), [(None, True), (OWNER, False)])
def test_notify_is_skipped_without_an_owner_or_a_mailer(
    owner: dict[str, str] | None, mailer: bool, world: World, db: Registry, media_root: Path,
    make_tour: TourFactory,
) -> None:  # fmt: skip
    tour_id = order(world, db, media_root, make_tour, owner=owner).tour_id

    record = world.run(db, tour_id, mailer=mailer)

    assert record.status == "live"
    assert db.get_step(tour_id, "notify").status == "skipped"
    assert world.sent == []


def test_running_a_live_tour_again_does_nothing(
    world: World, db: Registry, media_root: Path, make_tour: TourFactory
) -> None:
    tour_id = order(world, db, media_root, make_tour).tour_id
    first = world.run(db, tour_id)

    second = world.run(db, tour_id)

    assert second == first
    assert (len(world.builds), world.wrangler_runs, len(world.sent)) == (1, 1, 1)


def test_an_unknown_tour_id_is_an_error(world: World, db: Registry) -> None:
    with pytest.raises(ProvisionError, match="no tour"):
        world.run(db, "missing")


# ------------------------------------------------------------ failures


def test_a_retryable_failure_backs_off_three_times_then_fails_and_a_new_run_resumes(
    world: World, db: Registry, media_root: Path, make_tour: TourFactory
) -> None:
    tour_id = order(world, db, media_root, make_tour).tour_id
    world.wrangler_results = [CommandResult(1, "", "X [ERROR] Cloudflare API unavailable")]

    failed = world.run(db, tour_id)

    assert failed.status == "failed"
    assert failed.live_at is None
    assert failed.error is not None
    assert failed.error.startswith("[deploy]")
    assert "Cloudflare API unavailable" in failed.error
    assert world.sleeps == [30.0, 120.0, 480.0]
    assert world.wrangler_runs == 4
    assert statuses(db, tour_id) == {
        "validate": "done", "media": "done", "build": "done", "repo": "done",
        "deploy": "failed", "verify": "pending", "notify": "pending",
    }  # fmt: skip
    step = db.get_step(tour_id, "deploy")
    assert (step.attempts, step.error) == (4, failed.error)
    assert failed.hostname == "villa-sol.example.com"
    assert failed.repo == "riandra/staylens-tour-villa-sol"

    world.wrangler_results = [CommandResult(0, "Deployed", "")]
    world.sleeps.clear()
    resumed = world.run(db, tour_id)

    assert resumed.status == "live"
    assert resumed.error is None
    assert resumed.live_at is not None
    assert world.sleeps == []
    assert statuses(db, tour_id) == dict.fromkeys(STEPS, "done")
    assert db.get_step(tour_id, "deploy").attempts == 5
    assert db.get_step(tour_id, "deploy").error is None
    # Finished steps were not repeated.
    assert len(world.builds) == 1
    assert [call[0] for call in world.repo_calls] == ["ensure", "push"]
    assert all(
        db.get_step(tour_id, key).attempts == 1 for key in ("validate", "media", "build", "repo")
    )


def test_a_failure_that_clears_up_is_retried_within_the_same_run(
    world: World, db: Registry, media_root: Path, make_tour: TourFactory
) -> None:
    tour_id = order(world, db, media_root, make_tour).tour_id
    world.wrangler_results = [
        CommandResult(1, "", "timeout"),
        CommandResult(1, "", "timeout"),
        CommandResult(0, "Deployed", ""),
    ]

    record = world.run(db, tour_id)

    assert record.status == "live"
    assert world.sleeps == [30.0, 120.0]
    assert db.get_step(tour_id, "deploy").attempts == 3


def test_a_non_retryable_failure_fails_at_once(
    world: World, db: Registry, media_root: Path, make_tour: TourFactory
) -> None:
    tour_id = order(world, db, media_root, make_tour).tour_id
    world.repo_error = ProvisionError(
        "repo",
        "riandra/staylens-tour-villa-sol already exists and does not belong",
        retryable=False,
    )

    record = world.run(db, tour_id)

    assert record.status == "failed"
    assert record.error is not None
    assert "does not belong" in record.error
    assert world.sleeps == []
    assert db.get_step(tour_id, "repo").attempts == 1
    assert statuses(db, tour_id)["repo"] == "failed"
    assert statuses(db, tour_id)["deploy"] == "pending"
    assert world.wrangler_runs == 0
    assert world.sent == []


def test_verify_gives_up_after_the_timeout_and_is_retried_as_a_step(
    world: World, db: Registry, media_root: Path, make_tour: TourFactory
) -> None:
    tour_id = order(world, db, media_root, make_tour).tour_id
    world.served = [lambda host: httpx.Response(404)]

    record = world.run(db, tour_id)

    # verify_timeout_s = 30 with a poll every 10 s: four polls per attempt, three waits.
    one_attempt = [10.0, 10.0, 10.0]
    assert world.sleeps == [
        *one_attempt,
        30.0,
        *one_attempt,
        120.0,
        *one_attempt,
        480.0,
        *one_attempt,
    ]
    assert len(world.verify_requests) == 16
    assert record.status == "failed"
    assert record.error is not None
    assert record.error.startswith("[verify]")
    assert "HTTP 404" in record.error
    assert record.live_at is None
    assert statuses(db, tour_id)["deploy"] == "done"
    assert statuses(db, tour_id)["notify"] == "pending"
    assert world.sent == []

    world.served = []
    world.sleeps.clear()
    assert world.run(db, tour_id).status == "live"
    assert world.wrangler_runs == 1


def test_verify_waits_through_certificate_errors_and_stale_content(
    world: World, db: Registry, media_root: Path, make_tour: TourFactory
) -> None:
    tour_id = order(world, db, media_root, make_tour).tour_id

    def tls_not_ready(host: str) -> httpx.Response:
        raise httpx.ConnectError("certificate not yet issued")

    world.served = [
        tls_not_ready,
        lambda host: httpx.Response(200, json={"id": "some-other-tour"}),
        lambda host: httpx.Response(200, text="<html>parked</html>"),
        lambda host: httpx.Response(200, json={"id": tour_id}),
    ]

    record = world.run(db, tour_id)

    assert record.status == "live"
    assert world.sleeps == [10.0, 10.0, 10.0]
    assert db.get_step(tour_id, "verify").attempts == 1


def test_a_missing_source_fails_validation_without_touching_anything(
    world: World, db: Registry, media_root: Path, make_tour: TourFactory, workspace: Workspace
) -> None:
    (media_root / "photos" / "pool.jpg").unlink()
    tour_id = order(world, db, media_root, make_tour).tour_id

    record = world.run(db, tour_id)

    assert record.status == "failed"
    assert record.error is not None
    assert "photos/pool.jpg" in record.error
    assert world.sleeps == []
    assert statuses(db, tour_id)["validate"] == "failed"
    assert not workspace.tour_dir("villa-sol").exists()


@pytest.mark.parametrize(
    "source", ["../outside.jpg", "http://cdn.example.net/a.jpg", "ftp://cdn.example.net/a.jpg"]
)
def test_sources_outside_the_media_root_or_not_https_are_refused(
    source: str, world: World, db: Registry, media_root: Path, make_tour: TourFactory
) -> None:
    (media_root.parent / "outside.jpg").write_bytes(JPEG)
    scenes = [{"id": "pool", "title": "Pool", "source": source}]
    tour_id = order(world, db, media_root, make_tour, scenes=scenes).tour_id

    record = world.run(db, tour_id)

    assert record.status == "failed"
    assert statuses(db, tour_id)["validate"] == "failed"
    assert world.sleeps == []


def test_a_download_that_is_not_an_image_is_refused(
    world: World, db: Registry, media_root: Path, make_tour: TourFactory, workspace: Workspace
) -> None:
    scenes = [{"id": "pool", "title": "Pool", "source": "https://cdn.example.net/broken"}]
    tour_id = order(world, db, media_root, make_tour, scenes=scenes).tour_id

    record = world.run(db, tour_id)

    assert record.status == "failed"
    assert record.error is not None
    assert "is not an image" in record.error
    assert world.sleeps == []
    assert list((workspace.tour_dir("villa-sol") / "media").rglob("*.download")) == []


def test_a_failed_download_is_retried(
    world: World, db: Registry, media_root: Path, make_tour: TourFactory
) -> None:
    scenes = [{"id": "pool", "title": "Pool", "source": "https://cdn.example.net/pool"}]
    tour_id = order(world, db, media_root, make_tour, scenes=scenes).tour_id
    world.download_error = FetchError("HTTP 503: https://cdn.example.net/pool", status=503)

    record = world.run(db, tour_id)

    assert record.status == "failed"
    assert record.error == "[media] HTTP 503: https://cdn.example.net/pool"
    assert world.sleeps == [30.0, 120.0, 480.0]


@pytest.mark.parametrize(("permanent", "sleeps"), [(True, []), (False, [30.0, 120.0, 480.0])])
def test_mail_failures_follow_the_providers_verdict(
    permanent: bool, sleeps: list[float], world: World, db: Registry, media_root: Path,
    make_tour: TourFactory,
) -> None:  # fmt: skip
    tour_id = order(world, db, media_root, make_tour).tour_id
    world.mail_error = MailerError("mailbox rejected", permanent=permanent)

    record = world.run(db, tour_id)

    assert record.status == "failed"
    assert record.error == "[notify] mailbox rejected"
    assert world.sleeps == sleeps
    assert statuses(db, tour_id)["verify"] == "done"


def test_a_defect_in_a_collaborator_is_recorded_and_propagates(
    world: World, db: Registry, media_root: Path, make_tour: TourFactory
) -> None:
    tour_id = order(world, db, media_root, make_tour).tour_id
    world.build_error = RuntimeError("ffmpeg graph exploded")

    with pytest.raises(RuntimeError, match="exploded"):
        world.run(db, tour_id)

    record = db.get_tour(tour_id)
    assert record is not None
    assert record.status == "failed"
    assert record.error == "[build] RuntimeError: ffmpeg graph exploded"
    assert statuses(db, tour_id)["build"] == "failed"


def test_a_site_built_for_another_tour_is_not_deployed(
    world: World, db: Registry, media_root: Path, make_tour: TourFactory, workspace: Workspace
) -> None:
    tour_id = order(world, db, media_root, make_tour).tour_id
    real_build = world.build_site

    def wrong_id(config: TourConfig, *args: Any, **kwargs: Any) -> BuiltSite:
        return real_build(config.model_copy(update={"id": "someone-else"}), *args, **kwargs)

    deps = world.deps()
    deps.build_site = wrong_id
    record = run_tour(db, tour_id, deps, sleep=world.sleeps.append)

    assert record.status == "failed"
    assert statuses(db, tour_id)["build"] == "failed"
    assert not (workspace.edge_sites_dir / "villa-sol").exists()


# ------------------------------------------------------------ several tours


def test_a_new_tour_keeps_every_earlier_site_routed(
    world: World, db: Registry, media_root: Path, make_tour: TourFactory, workspace: Workspace
) -> None:
    first = order(world, db, media_root, make_tour, slug="villa-sol").tour_id
    stuck = order(world, db, media_root, make_tour, slug="casa-luna").tour_id
    queued = order(world, db, media_root, make_tour, slug="never-run").tour_id
    assert world.run(db, first).status == "live"
    world.resolving.add("villa-sol.example.com")  # the record its deploy created
    world.served = [lambda host: httpx.Response(525)]
    assert world.run(db, stuck).status == "failed"  # deployed, certificate never came up
    world.resolving.add("casa-luna.example.com")
    world.served = []

    third = order(world, db, media_root, make_tour, slug="bay-house").tour_id
    record = world.run(db, third)

    assert record.status == "live"
    assert world.routed_hosts() == [
        "view.example.com",
        "bay-house.example.com",
        "casa-luna.example.com",
        "villa-sol.example.com",
    ]
    assert {path.name for path in workspace.edge_sites_dir.iterdir()} == {
        "villa-sol", "casa-luna", "bay-house",
    }  # fmt: skip
    assert db.get_tour(queued) is not None


def test_a_tour_deploy_keeps_the_previews_online(
    world: World, db: Registry, media_root: Path, make_tour: TourFactory, workspace: Workspace
) -> None:
    db.upsert_listing(
        Listing.model_validate(
            {
                "source": "agoda",
                "source_id": "7",
                "url": "https://www.agoda.com/p/7",
                "name": "Villa Kayu Raja",
                "property_type": "villa",
            }
        )
    )
    db.put_preview(
        PreviewRecord(
            lead_id="agoda:7",
            token="Ab3_dE-9xYz0",
            url="https://view.example.com/Ab3_dE-9xYz0/",
            expires_at=datetime(2030, 1, 1, 12, tzinfo=UTC),
        )
    )
    tour_id = order(world, db, media_root, make_tour).tour_id

    assert world.run(db, tour_id).status == "live"

    listed = json.loads((workspace.edge_dir / "src" / "previews.json").read_text(encoding="utf-8"))
    assert listed == {"Ab3_dE-9xYz0": 1893499200}


def test_a_slug_whose_host_already_belongs_to_something_else_is_not_attached(
    world: World, db: Registry, media_root: Path, make_tour: TourFactory
) -> None:
    world.resolving.add("villa-sol.example.com")
    tour_id = order(world, db, media_root, make_tour).tour_id

    record = world.run(db, tour_id)

    assert record.status == "failed"
    assert record.error is not None
    assert "already resolve" in record.error
    assert world.sleeps == []
    assert world.wrangler_runs == 0


# ------------------------------------------------------------ replacing an order


def test_a_replaced_order_rebuilds_the_live_tour_in_place(
    world: World, db: Registry, media_root: Path, make_tour: TourFactory, workspace: Workspace
) -> None:
    first = order(world, db, media_root, make_tour)
    assert world.run(db, first.tour_id).status == "live"
    world.resolving.add("villa-sol.example.com")  # the record its deploy created
    scenes = [{"id": "suite", "title": "Suite", "source": "photos/Suite.PNG"}]

    queued = replace_order(
        db, world.cfg, first.tour_id, make_tour(scenes=scenes, owner=None), media_root
    )

    assert (queued.tour_id, queued.status) == (first.tour_id, "queued")
    assert statuses(db, first.tour_id) == {
        "validate": "pending", "media": "pending", "build": "pending", "repo": "pending",
        "deploy": "pending", "verify": "pending", "notify": "done",
    }  # fmt: skip
    rebuilt = world.run(db, first.tour_id)

    assert rebuilt.status == "live", rebuilt.error
    assert [scene.id for scene in rebuilt.config.scenes] == ["suite"]
    # The owner the tour was sold to stays on it and is not told the same address twice.
    assert rebuilt.config.owner is not None and rebuilt.config.owner.email == OWNER["email"]
    assert len(world.sent) == 1
    # Same repository, adopted by its tour id, and the site in the Worker is the new one.
    ensured = [call for call in world.repo_calls if call[0] == "ensure"]
    assert ensured == [("ensure", "staylens-tour-villa-sol", first.tour_id)] * 2
    published = workspace.edge_sites_dir / "villa-sol"
    assert sorted(path.name for path in (published).iterdir()) == ["index.html", "tour.json"]
    assert world.builds[-1][0].scenes[0].source == "scenes/suite.png"


def test_an_order_for_another_slug_cannot_replace_a_tour(
    world: World, db: Registry, media_root: Path, make_tour: TourFactory
) -> None:
    first = order(world, db, media_root, make_tour)

    with pytest.raises(ProvisionError, match="lives at 'villa-sol'") as caught:
        replace_order(db, world.cfg, first.tour_id, make_tour("casa-luna"), media_root)
    assert caught.value.retryable is False
    assert db.get_tour(first.tour_id) == first


# ------------------------------------------------------------ offline


def test_an_offline_tour_leaves_the_worker_and_comes_back_as_it_was(
    world: World, db: Registry, media_root: Path, make_tour: TourFactory, workspace: Workspace
) -> None:
    keep = order(world, db, media_root, make_tour, slug="casa-luna").tour_id
    tour_id = order(world, db, media_root, make_tour).tour_id
    assert world.run(db, keep).status == "live"
    world.resolving.add("casa-luna.example.com")
    assert world.run(db, tour_id).status == "live"
    world.resolving.add("villa-sol.example.com")
    deploys = world.wrangler_runs

    take_offline(db, tour_id, world.edge)

    record = db.get_tour(tour_id)
    assert record is not None and record.status == "offline"
    assert world.wrangler_runs == deploys + 1
    assert not (workspace.edge_sites_dir / "villa-sol").exists()
    assert world.routed_hosts() == ["view.example.com", "casa-luna.example.com"]
    assert (statuses(db, tour_id)["deploy"], statuses(db, tour_id)["verify"]) == (
        "pending",
        "pending",
    )
    # Another tour's deploy does not bring it back.
    again = replace_order(db, world.cfg, keep, make_tour("casa-luna"), media_root)
    assert world.run(db, again.tour_id).status == "live"
    assert "villa-sol.example.com" not in world.routed_hosts()

    back = world.run(db, tour_id)

    assert back.status == "live"
    assert (workspace.edge_sites_dir / "villa-sol" / "tour.json").is_file()
    assert "villa-sol.example.com" in world.routed_hosts()
    assert len(world.sent) == 2  # each owner was told once, at the first launch


def test_a_failed_offline_deploy_leaves_the_tour_online(
    world: World, db: Registry, media_root: Path, make_tour: TourFactory, workspace: Workspace
) -> None:
    tour_id = order(world, db, media_root, make_tour).tour_id
    assert world.run(db, tour_id).status == "live"
    world.resolving.add("villa-sol.example.com")
    world.wrangler_results = [CommandResult(1, "", "Authentication error [code: 10000]")]

    with pytest.raises(ProvisionError):
        take_offline(db, tour_id, world.edge)

    record = db.get_tour(tour_id)
    assert record is not None and record.status == "live"
    assert (workspace.edge_sites_dir / "villa-sol" / "tour.json").is_file()
    assert statuses(db, tour_id)["deploy"] == "done"
