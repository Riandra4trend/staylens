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
from staylens.fetch.http import HttpFetcher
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

    def close(self) -> None:
        if "http" in self.__dict__:
            self.http.close()
        if "db" in self.__dict__:
            self.db.close()

    def __enter__(self) -> App:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
