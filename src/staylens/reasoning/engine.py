"""Reasoning engine: backend selection, response caching, schema validation with bounded
repair, usage accounting, budgets and quota handling.

Every logical call is identified by ``sha256(backend, model, task, system, prompt, schema,
image hashes)``. Validated answers are cached in SQLite, so re-running a command (or resuming
after a usage-limit stop) never pays twice for the same question.

``is_llm`` is False when no backend is configured or found; callers then use their
deterministic templates instead, so the whole pipeline also runs with zero model usage.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError

from staylens.config import ReasoningConfig
from staylens.errors import (
    BudgetExceededError,
    QuotaExceededError,
    ReasoningError,
    ReasoningValidationError,
    StayLensError,
)
from staylens.reasoning.base import (
    BackendResponse,
    ReasoningBackend,
    ReasoningRequest,
    TransientBackendError,
)
from staylens.reasoning.schema_utils import strict_json_schema
from staylens.schemas.common import utcnow
from staylens.schemas.usage import CallStatus, LLMCallRecord, TokenUsage
from staylens.storage.db import Registry
from staylens.storage.io import canonical_json, sha256_file, sha256_text

log = logging.getLogger(__name__)

ENGINE_VERSION = "1"
TEMPLATE = "template"
TRANSIENT_DELAYS_S = (5.0, 20.0)


@dataclass
class CallResult[T: BaseModel]:
    value: T
    key: str
    cache_hit: bool
    usage: TokenUsage
    attempts: int
    model: str | None


def _sum_usage(a: TokenUsage, b: TokenUsage) -> TokenUsage:
    def add(x: Any, y: Any) -> Any:
        if x is None:
            return y
        if y is None:
            return x
        return x + y

    return TokenUsage(
        input_tokens=add(a.input_tokens, b.input_tokens),
        output_tokens=add(a.output_tokens, b.output_tokens),
        cached_input_tokens=add(a.cached_input_tokens, b.cached_input_tokens),
        reasoning_tokens=add(a.reasoning_tokens, b.reasoning_tokens),
        cost_usd=add(a.cost_usd, b.cost_usd),
    )


def _format_validation(exc: ValidationError) -> list[str]:
    out = []
    for err in exc.errors()[:12]:
        loc = ".".join(str(p) for p in err.get("loc", ()))
        out.append(f"{loc or '<root>'}: {err.get('msg')}")
    return out


def build_backend(cfg: ReasoningConfig) -> ReasoningBackend | None:
    """Instantiate the configured backend; None means the deterministic templates (no LLM)."""
    from staylens.reasoning.claude_code import ClaudeCodeBackend
    from staylens.reasoning.command import CommandBackend

    if cfg.backend == TEMPLATE:
        return None
    if cfg.backend == "claude-code":
        return ClaudeCodeBackend(cfg.claude_code)
    if cfg.backend == "command":
        return CommandBackend(cfg.command)
    backend = ClaudeCodeBackend(cfg.claude_code)
    if backend.available()[0]:
        return backend
    log.warning("Claude Code CLI not found; using the deterministic templates (no LLM)")
    return None


class ReasoningEngine:
    def __init__(
        self,
        cfg: ReasoningConfig,
        db: Registry,
        workdir: Path,
        *,
        backend: ReasoningBackend | str | None = "build",
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.cfg = cfg
        self.db = db
        self.workdir = workdir
        self._sleep = sleep
        self._backend: ReasoningBackend | None = (
            build_backend(cfg) if isinstance(backend, str) else backend
        )
        if self._backend is not None:
            ok, detail = self._backend.available()
            if not ok:
                raise ReasoningError(f"reasoning backend {self._backend.name!r}: {detail}")
        self._lock = threading.Lock()
        self.calls_made = 0
        self.prompt_chars = 0

    # ------------------------------------------------------------ identity

    @property
    def is_llm(self) -> bool:
        return self._backend is not None

    @property
    def backend_name(self) -> str:
        return self._backend.name if self._backend else TEMPLATE

    @property
    def can_see_images(self) -> bool:
        return self._backend is not None and self._backend.supports_images and self.cfg.vision

    def model_for(self, task: str) -> str | None:
        if self._backend is None:
            return None
        return self.cfg.task_models.get(task) or self._backend.default_model()

    # ------------------------------------------------------------ calls

    def _key(
        self,
        task: str,
        model: str | None,
        system: str,
        prompt: str,
        schema: Any,
        images: Sequence[Path],
    ) -> str:
        return sha256_text(
            canonical_json(
                {
                    "v": ENGINE_VERSION,
                    "backend": self.backend_name,
                    "model": model,
                    "task": task,
                    "system": system,
                    "prompt": prompt,
                    "schema": schema,
                    "images": [sha256_file(image) for image in images],
                }
            )
        )

    def _reserve_budget(self, chars: int) -> None:
        with self._lock:
            if self.calls_made + 1 > self.cfg.max_calls_per_run:
                raise BudgetExceededError(
                    f"reasoning budget exhausted: {self.calls_made} calls this run "
                    f"(reasoning.max_calls_per_run={self.cfg.max_calls_per_run})"
                )
            if self.prompt_chars + chars > self.cfg.max_prompt_chars_per_run:
                raise BudgetExceededError(
                    f"reasoning budget exhausted: {self.prompt_chars + chars} prompt chars "
                    f"(reasoning.max_prompt_chars_per_run={self.cfg.max_prompt_chars_per_run})"
                )
            self.calls_made += 1
            self.prompt_chars += chars

    def call[M: BaseModel](
        self,
        task: str,
        system: str,
        prompt: str,
        response_model: type[M],
        *,
        validate: Callable[[M], list[str]] | None = None,
        images: Sequence[Path] = (),
        lead_id: str | None = None,
    ) -> CallResult[M]:
        """Ask the backend for a ``response_model``. ``validate`` returns problems in plain
        words; they are fed back to the model for up to ``max_repair_attempts`` corrections."""
        if self._backend is None:
            raise StayLensError(f"task {task!r} needs an LLM backend; none is configured")
        if images and not self.can_see_images:
            raise StayLensError(f"task {task!r} sends images, which this backend cannot read")
        schema = strict_json_schema(response_model)
        model = self.model_for(task)
        key = self._key(task, model, system, prompt, schema, images)

        def record(
            status: CallStatus,
            *,
            chars: int,
            usage: TokenUsage,
            started: float | None,
            cache_hit: bool = False,
            attempts: int = 0,
            used_model: str | None = None,
            error: str | None = None,
        ) -> None:
            self.db.record_llm_call(
                LLMCallRecord(
                    key=key,
                    lead_id=lead_id,
                    task=task,
                    backend=self.backend_name,
                    model=used_model or model,
                    prompt_chars=chars,
                    usage=usage,
                    duration_s=0.0 if started is None else round(time.perf_counter() - started, 3),
                    cache_hit=cache_hit,
                    attempts=attempts,
                    status=status,
                    error=error,
                    created_at=utcnow(),
                )
            )

        if self.cfg.cache:
            cached = self.db.cache_get(key)
            if cached is not None:
                data, usage_raw = cached
                try:
                    value = response_model.model_validate(data)
                    problems = validate(value) if validate else []
                except ValidationError:
                    problems = ["cached answer no longer validates"]
                if not problems:
                    usage = TokenUsage.model_validate(usage_raw) if usage_raw else TokenUsage()
                    record(
                        "ok",
                        chars=len(system) + len(prompt),
                        usage=TokenUsage(),
                        started=None,
                        cache_hit=True,
                    )
                    return CallResult(value, key, True, usage, 0, model)

        total = TokenUsage()
        attempts = 0
        current_prompt = prompt
        last_errors: list[str] = []
        started = time.perf_counter()
        chars_total = 0
        max_attempts = 1 + max(0, self.cfg.max_repair_attempts)
        while attempts < max_attempts:
            attempts += 1
            chars = len(system) + len(current_prompt)
            try:
                self._reserve_budget(chars)
            except BudgetExceededError as exc:
                record(
                    "budget",
                    chars=chars_total,
                    usage=total,
                    started=started,
                    attempts=attempts - 1,
                    error=str(exc),
                )
                raise
            chars_total += chars
            request = ReasoningRequest(
                task=task,
                system=system,
                prompt=current_prompt,
                schema=schema,
                model=model,
                images=tuple(images),
            )
            try:
                response = self._complete_with_retry(request)
            except QuotaExceededError as exc:
                record(
                    "quota",
                    chars=chars_total,
                    usage=total,
                    started=started,
                    attempts=attempts,
                    error=str(exc),
                )
                raise
            except ReasoningError as exc:
                record(
                    "error",
                    chars=chars_total,
                    usage=total,
                    started=started,
                    attempts=attempts,
                    error=str(exc),
                )
                raise
            total = _sum_usage(total, response.usage)
            if response.data is None:
                last_errors = ["the answer was not a JSON object"]
            else:
                try:
                    value = response_model.model_validate(response.data)
                    last_errors = validate(value) if validate else []
                except ValidationError as exc:
                    last_errors = _format_validation(exc)
                if not last_errors:
                    if self.cfg.cache:
                        self.db.cache_put(
                            key,
                            self.backend_name,
                            response.model or model,
                            task,
                            response.data,
                            total.model_dump(),
                        )
                    record(
                        "ok",
                        chars=chars_total,
                        usage=total,
                        started=started,
                        attempts=attempts,
                        used_model=response.model,
                    )
                    return CallResult(value, key, False, total, attempts, response.model or model)
            log.warning("%s: invalid answer (attempt %d): %s", task, attempts, last_errors[:3])
            previous = (response.text or "")[:4000]
            current_prompt = (
                f"{prompt}\n\n### Correction required\nYour previous answer was rejected by the "
                f"validator:\n" + "\n".join(f"- {e}" for e in last_errors) + "\nPrevious answer "
                f"(truncated):\n{previous}\n\nReturn a corrected, complete JSON object only."
            )
        record(
            "invalid",
            chars=chars_total,
            usage=total,
            started=started,
            attempts=attempts,
            error="; ".join(last_errors)[:1000],
        )
        raise ReasoningValidationError(
            f"{task}: no valid answer after {attempts} attempts: {last_errors[:5]}"
        )

    def _complete_with_retry(self, request: ReasoningRequest) -> BackendResponse:
        assert self._backend is not None
        self.workdir.mkdir(parents=True, exist_ok=True)
        for delay in (*TRANSIENT_DELAYS_S, None):
            try:
                return self._backend.complete(request, self.workdir)
            except TransientBackendError as exc:
                if delay is None:
                    raise
                log.warning(
                    "%s: transient backend error, retrying in %.0fs: %s", request.task, delay, exc
                )
                self._sleep(delay)
        raise AssertionError("unreachable")
