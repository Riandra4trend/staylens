"""Shared fixtures for the provisioning tests: a temporary workspace and registry, a config
factory, a tour factory and stand-ins for the Worker source and built sites."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from staylens.config import AppConfig, deep_merge
from staylens.schemas.tour import TourConfig
from staylens.storage.db import Registry
from staylens.storage.workspace import Workspace

ConfigFactory = Callable[..., AppConfig]
TourFactory = Callable[..., TourConfig]


@pytest.fixture
def workspace(tmp_path: Path) -> Workspace:
    return Workspace(tmp_path / "workspace").ensure()


@pytest.fixture
def db(workspace: Workspace) -> Iterator[Registry]:
    registry = Registry(workspace.db_path)
    yield registry
    registry.close()


@pytest.fixture
def make_cfg(workspace: Workspace) -> ConfigFactory:
    def factory(**overrides: Any) -> AppConfig:
        base: dict[str, Any] = {
            "paths": {"workspace": str(workspace.root)},
            # The machine-wide login keeps these tests independent of sign-in state; the
            # project's own sign-in has its own tests.
            "hosting": {"base_domain": "example.com", "login": "global"},
        }
        return AppConfig.model_validate(deep_merge(base, overrides))

    return factory


@pytest.fixture
def make_tour() -> TourFactory:
    def factory(slug: str = "villa-sol", **overrides: Any) -> TourConfig:
        data: dict[str, Any] = {
            "slug": slug,
            "title": "Villa Sol",
            "scenes": [
                {"id": "pool", "title": "Pool", "source": "photos/pool.jpg"},
                {"id": "suite", "title": "Suite", "source": "photos/Suite.PNG"},
            ],
        }
        data.update(overrides)
        return TourConfig.model_validate(data)

    return factory


@pytest.fixture
def worker_source(tmp_path: Path) -> Path:
    """A stand-in for the repository's edge/ directory."""
    source = tmp_path / "edge-source"
    (source / "src").mkdir(parents=True)
    (source / "src" / "index.ts").write_text("export default {};\n", encoding="utf-8")
    (source / "package.json").write_text('{"name": "edge"}\n', encoding="utf-8")
    (source / "package-lock.json").write_text('{"lockfileVersion": 3}\n', encoding="utf-8")
    (source / "tsconfig.json").write_text("{}\n", encoding="utf-8")
    return source


@pytest.fixture
def make_site(tmp_path: Path) -> Callable[..., Path]:
    """Build a small site directory: index.html, tour.json and ``extra`` more files."""
    counter = iter(range(1000))

    def factory(tour_id: str = "t-1", extra: int = 0) -> Path:
        site = tmp_path / f"site-{next(counter)}"
        site.mkdir()
        (site / "index.html").write_text("<!doctype html><title>tour</title>", encoding="utf-8")
        (site / "tour.json").write_text(f'{{"id": "{tour_id}"}}', encoding="utf-8")
        for index in range(extra):
            path = site / "scenes" / f"scene-{index}.jpg"
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"\xff\xd8\xff" + bytes([index]))
        return site

    return factory
