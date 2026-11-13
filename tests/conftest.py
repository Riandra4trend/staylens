"""Repository-wide test setup."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _no_local_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests use the built-in defaults: a developer's own staylens.yaml in the working
    directory is never picked up."""
    monkeypatch.setattr("staylens.config.DEFAULT_CONFIG_NAME", "staylens.not-used-in-tests.yaml")
