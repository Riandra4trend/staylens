"""Reasoning usage accounting."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from staylens.schemas.common import Model

CallStatus = Literal["ok", "invalid", "error", "quota", "budget"]


class TokenUsage(Model):
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_input_tokens: int | None = None
    reasoning_tokens: int | None = None
    cost_usd: float | None = None


class LLMCallRecord(Model):
    key: str
    lead_id: str | None
    task: str
    backend: str
    model: str | None
    prompt_chars: int
    usage: TokenUsage
    duration_s: float
    cache_hit: bool
    attempts: int
    status: CallStatus
    error: str | None = None
    created_at: datetime
