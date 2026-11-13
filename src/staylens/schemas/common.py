"""Shared schema primitives."""

from __future__ import annotations

from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict


class Model(BaseModel):
    """Base for persisted artifacts and config: unknown fields are rejected so hand edits fail
    loudly."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class LenientModel(BaseModel):
    """Base for LLM responses: unknown fields are ignored instead of failing validation."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)


def utcnow() -> datetime:
    return datetime.now(UTC)
