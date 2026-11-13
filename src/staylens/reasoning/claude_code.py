"""Claude Code backend: ``claude -p --output-format json --json-schema ...``.

Authentication is whatever the unmodified ``claude`` binary is logged into (Pro/Max/Team
subscription via ``claude login``). ``ANTHROPIC_API_KEY`` is stripped from the child
environment unless ``allow_api_key`` is set, so runs never silently switch to API billing.

Calls run in ``--safe-mode`` (no CLAUDE.md, hooks, plugins or MCP) with a dedicated system
prompt. Text-only requests get no tools at all. Requests with images get the ``Read`` tool and
a fresh working directory that holds nothing but copies of those images, so the only files the
model can open are the ones it is asked to look at.
"""

from __future__ import annotations

import json
import logging
import shutil
import uuid
from pathlib import Path
from typing import Any

from staylens.config import ClaudeCodeConfig
from staylens.errors import ReasoningError
from staylens.reasoning.base import (
    BackendResponse,
    ReasoningBackend,
    ReasoningRequest,
    child_env,
    classify_failure,
    extract_json_object,
    run_cli,
)
from staylens.reasoning.discovery import find_claude
from staylens.schemas.usage import TokenUsage

log = logging.getLogger(__name__)


def parse_envelope(stdout: str) -> dict[str, Any]:
    """The JSON result object printed by ``--output-format json`` (last JSON line wins)."""
    for line in reversed(stdout.strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                return value
    value = extract_json_object(stdout)
    if value is None:
        raise ReasoningError(f"claude printed no JSON result: {stdout.strip()[:300]!r}")
    return value


def usage_from_envelope(env: dict[str, Any]) -> tuple[TokenUsage, str | None]:
    usage = env.get("usage") or {}
    details = usage.get("output_tokens_details") or {}
    cache_read = usage.get("cache_read_input_tokens")
    cache_write = usage.get("cache_creation_input_tokens") or 0
    fresh = usage.get("input_tokens")
    total_in = None if fresh is None else int(fresh) + int(cache_write) + int(cache_read or 0)
    model_usage = env.get("modelUsage") or {}
    model = next(iter(model_usage), None) if isinstance(model_usage, dict) else None
    return (
        TokenUsage(
            input_tokens=total_in,
            output_tokens=usage.get("output_tokens"),
            cached_input_tokens=cache_read,
            reasoning_tokens=details.get("thinking_tokens"),
            cost_usd=env.get("total_cost_usd"),
        ),
        model,
    )


def stage_images(images: tuple[Path, ...], run_dir: Path) -> list[str]:
    """Copy ``images`` into ``run_dir`` under neutral names; returns those names in order."""
    run_dir.mkdir(parents=True, exist_ok=True)
    names: list[str] = []
    for position, image in enumerate(images, start=1):
        name = f"image-{position:02d}{image.suffix.lower() or '.jpg'}"
        shutil.copyfile(image, run_dir / name)
        names.append(name)
    return names


class ClaudeCodeBackend(ReasoningBackend):
    name = "claude-code"
    supports_images = True

    def __init__(self, cfg: ClaudeCodeConfig) -> None:
        self.cfg = cfg
        self.executable = find_claude(cfg.executable)

    def available(self) -> tuple[bool, str]:
        if self.executable is None:
            return False, "claude executable not found (install Claude Code or set its path)"
        return True, str(self.executable)

    def default_model(self) -> str | None:
        return self.cfg.model

    def complete(self, request: ReasoningRequest, workdir: Path) -> BackendResponse:
        if self.executable is None:
            raise ReasoningError(self.available()[1])
        prompt = request.prompt
        run_dir = workdir
        if request.images:
            run_dir = workdir / f"call-{uuid.uuid4().hex[:10]}"
            names = stage_images(request.images, run_dir)
            listing = "\n".join(f"- {name}" for name in names)
            prompt = (
                "Open every image file below with the Read tool before you answer. They are in "
                f"the current directory:\n{listing}\n\n{prompt}"
            )
        argv = [
            str(self.executable),
            "-p",
            "--output-format",
            "json",
            "--json-schema",
            json.dumps(request.schema, separators=(",", ":")),
            "--tools",
            "Read" if request.images else "",
            "--no-session-persistence",
            "--safe-mode",
            "--strict-mcp-config",
            "--disable-slash-commands",
            "--system-prompt",
            request.system,
        ]
        model = request.model or self.cfg.model
        if model:
            argv += ["--model", model]
        if self.cfg.effort:
            argv += ["--effort", self.cfg.effort]
        argv += self.cfg.extra_args
        strip = () if self.cfg.allow_api_key else ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
        run_dir.mkdir(parents=True, exist_ok=True)
        try:
            proc = run_cli(
                argv, stdin=prompt, cwd=run_dir, env=child_env(strip), timeout=self.cfg.timeout_s
            )
        finally:
            if request.images:
                shutil.rmtree(run_dir, ignore_errors=True)
        if not proc.stdout.strip():
            raise classify_failure(
                f"claude exited {proc.returncode} without output: {proc.stderr.strip()[-600:]}"
            )
        env = parse_envelope(proc.stdout)
        usage, used_model = usage_from_envelope(env)
        result_text = env.get("result")
        text = result_text if isinstance(result_text, str) else ""
        if env.get("is_error") or env.get("subtype") not in (None, "success"):
            detail = text or str(env.get("subtype")) or proc.stderr
            status = env.get("api_error_status")
            raise classify_failure(f"claude error ({env.get('subtype')}, {status}): {detail}")
        data = env.get("structured_output")
        if not isinstance(data, dict):
            data = extract_json_object(text)
        return BackendResponse(data=data, text=text, usage=usage, model=used_model or model)
