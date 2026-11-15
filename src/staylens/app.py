"""Application context: one place that wires config, workspace, database and shared services."""

from __future__ import annotations

from functools import cached_property
from pathlib import Path
from typing import Any

from staylens.config import (
    ENV_FILE_NAME,
    AppConfig,
    load_config,
    load_env_file,
    parse_set_options,
)
from staylens.errors import MediaError, ProvisionError
from staylens.fetch.http import HttpFetcher
from staylens.panorama import LocalSphereGenerator, PanoramaMaker, WorkersAiGenerator
from staylens.provision.edge import EdgeHost
from staylens.reasoning.engine import ReasoningEngine
from staylens.storage.db import Registry
from staylens.storage.workspace import Workspace


class App:
    """Lazily built services for one command run. Use as a context manager."""

    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self.workspace = Workspace(cfg.workspace_dir).ensure()

    @classmethod
    def load(cls, config_path: Path | None = None, set_options: list[str] | None = None) -> App:
        """Configuration from the file and overrides. Secrets come from the environment; a
        git-ignored ``.env`` next to the config file (or in the working directory) fills in
        variables the shell does not set."""
        folder = config_path.parent if config_path is not None else Path()
        load_env_file(folder / ENV_FILE_NAME)
        overrides: dict[str, Any] = parse_set_options(set_options or [])
        return cls(load_config(config_path, overrides))

    @cached_property
    def db(self) -> Registry:
        return Registry(self.workspace.db_path)

    @cached_property
    def http(self) -> HttpFetcher:
        return HttpFetcher(self.cfg)

    @cached_property
    def engine(self) -> ReasoningEngine:
        return ReasoningEngine(self.cfg.reasoning, self.db, self.workspace.reasoning_dir)

    @cached_property
    def panoramas(self) -> PanoramaMaker:
        """Makes 360 spheres on this machine's GPU (``panorama.generator: local``) or with the
        Workers AI model of the Cloudflare account that owns ``hosting.base_domain``, signed in
        the way deploys are."""
        if self.cfg.panorama.generator == "local":
            return PanoramaMaker(self.cfg, LocalSphereGenerator(self.cfg))
        generator = WorkersAiGenerator(
            self._cloudflare_credentials,
            self.cfg.panorama.model,
            timeout_s=self.cfg.panorama.timeout_s,
        )
        return PanoramaMaker(self.cfg, generator)

    def _cloudflare_credentials(self) -> tuple[str, str]:
        edge = EdgeHost(self.cfg, self.workspace)
        hosts = [tour.hostname for tour in self.db.list_tours(status="live") if tour.hostname]
        try:
            edge.prepare(hosts, self.db.list_previews())
            return edge.api_credentials()
        except ProvisionError as exc:
            raise MediaError(
                f"360 spheres are made with Workers AI in the Cloudflare account of "
                f"{self.cfg.hosting.base_domain or 'hosting.base_domain'}: {exc}. Or set "
                "panorama.enabled: false to work from the photos alone"
            ) from exc

    def close(self) -> None:
        if "http" in self.__dict__:
            self.http.close()
        if "db" in self.__dict__:
            self.db.close()

    def __enter__(self) -> App:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
