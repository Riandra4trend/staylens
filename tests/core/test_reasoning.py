"""Reasoning engine: caching, validator-driven repair, budgets and the Claude Code envelope."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, Field

from staylens.config import ReasoningConfig
from staylens.errors import (
    BudgetExceededError,
    QuotaExceededError,
    ReasoningValidationError,
    StayLensError,
)
from staylens.reasoning.base import (
    BackendResponse,
    ReasoningBackend,
    ReasoningRequest,
    TransientBackendError,
    classify_failure,
    extract_json_object,
)
from staylens.reasoning.claude_code import parse_envelope, stage_images, usage_from_envelope
from staylens.reasoning.engine import ReasoningEngine
from staylens.reasoning.schema_utils import strict_json_schema
from staylens.storage.db import Registry


class Answer(BaseModel):
    title: str = Field(max_length=20)
    shots: list[int]


class ScriptedBackend(ReasoningBackend):
    """Returns queued answers (dicts) or raises queued exceptions; records every request."""

    name = "scripted"
    supports_images = True

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.requests: list[ReasoningRequest] = []

    def available(self) -> tuple[bool, str]:
        return True, "scripted"

    def default_model(self) -> str | None:
        return "test-model"

    def complete(self, request: ReasoningRequest, workdir: Path) -> BackendResponse:
        self.requests.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return BackendResponse(data=answer, text=str(answer))


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Registry]:
    registry = Registry(tmp_path / "t.db")
    yield registry
    registry.close()


def engine(db: Registry, tmp_path: Path, backend: ReasoningBackend, **cfg: Any) -> ReasoningEngine:
    return ReasoningEngine(
        ReasoningConfig(**cfg), db, tmp_path / "work", backend=backend, sleep=lambda _s: None
    )


def test_identical_question_is_answered_from_the_cache(db: Registry, tmp_path: Path) -> None:
    backend = ScriptedBackend({"title": "Pool villa", "shots": [1, 2]})
    eng = engine(db, tmp_path, backend)
    first = eng.call("storyboard", "sys", "prompt", Answer)
    second = eng.call("storyboard", "sys", "prompt", Answer)
    assert (first.cache_hit, second.cache_hit) == (False, True)
    assert second.value.shots == [1, 2]
    assert len(backend.requests) == 1


def test_validator_problems_are_fed_back_and_the_repair_is_used(
    db: Registry, tmp_path: Path
) -> None:
    backend = ScriptedBackend(
        {"title": "Pool villa", "shots": [9]}, {"title": "Pool villa", "shots": [1]}
    )
    eng = engine(db, tmp_path, backend)

    def validate(answer: Answer) -> list[str]:
        return [] if all(shot < 5 for shot in answer.shots) else ["photo 9 does not exist"]

    result = eng.call("storyboard", "sys", "prompt", Answer, validate=validate)
    assert result.value.shots == [1] and result.attempts == 2
    assert "photo 9 does not exist" in backend.requests[1].prompt


def test_schema_violation_counts_as_an_invalid_answer(db: Registry, tmp_path: Path) -> None:
    backend = ScriptedBackend({"title": "x" * 40, "shots": [1]}, {"title": "y" * 40, "shots": [1]})
    eng = engine(db, tmp_path, backend, max_repair_attempts=1)
    with pytest.raises(ReasoningValidationError):
        eng.call("storyboard", "sys", "prompt", Answer)
    assert (
        db.cache_get(
            eng._key("storyboard", "test-model", "sys", "prompt", strict_json_schema(Answer), ())
        )
        is None
    )


def test_call_budget_stops_before_the_backend_is_asked(db: Registry, tmp_path: Path) -> None:
    backend = ScriptedBackend({"title": "a", "shots": []}, {"title": "b", "shots": []})
    eng = engine(db, tmp_path, backend, max_calls_per_run=1)
    eng.call("t", "sys", "one", Answer)
    with pytest.raises(BudgetExceededError):
        eng.call("t", "sys", "two", Answer)
    assert len(backend.requests) == 1


def test_transient_failure_is_retried_and_quota_is_not(db: Registry, tmp_path: Path) -> None:
    backend = ScriptedBackend(TransientBackendError("overloaded"), {"title": "ok", "shots": []})
    assert engine(db, tmp_path, backend).call("t", "s", "p", Answer).value.title == "ok"
    limited = ScriptedBackend(QuotaExceededError("usage limit reached"))
    with pytest.raises(QuotaExceededError):
        engine(db, tmp_path, limited).call("t", "s", "other", Answer)
    assert len(limited.requests) == 1


def test_changing_an_image_changes_the_question(db: Registry, tmp_path: Path) -> None:
    sheet = tmp_path / "sheet.jpg"
    sheet.write_bytes(b"first")
    backend = ScriptedBackend({"title": "a", "shots": []}, {"title": "b", "shots": []})
    eng = engine(db, tmp_path, backend)
    assert eng.call("t", "s", "p", Answer, images=[sheet]).value.title == "a"
    sheet.write_bytes(b"second")
    assert eng.call("t", "s", "p", Answer, images=[sheet]).value.title == "b"


def test_without_a_backend_calls_are_refused_and_is_llm_is_false(
    db: Registry, tmp_path: Path
) -> None:
    eng = ReasoningEngine(ReasoningConfig(backend="template"), db, tmp_path / "work")
    assert eng.is_llm is False and eng.can_see_images is False
    with pytest.raises(StayLensError, match="needs an LLM backend"):
        eng.call("t", "s", "p", Answer)


def test_strict_schema_closes_objects_and_requires_every_property() -> None:
    class Outer(BaseModel):
        note: str = "x"
        inner: Answer

    schema = strict_json_schema(Outer)
    assert schema["additionalProperties"] is False and schema["required"] == ["note", "inner"]
    inner = schema["properties"]["inner"]
    assert inner["additionalProperties"] is False and "$ref" not in str(schema)
    assert "maxLength" not in inner["properties"]["title"]


def test_json_is_found_inside_prose_and_fences() -> None:
    assert extract_json_object('Sure:\n```json\n{"a": {"b": "}"}}\n```') == {"a": {"b": "}"}}
    assert extract_json_object('noise {"ok": true} trailing') == {"ok": True}
    assert extract_json_object("no json here") is None


def test_failures_are_classified_by_their_message() -> None:
    assert isinstance(classify_failure("You've hit your usage limit"), QuotaExceededError)
    assert isinstance(classify_failure("API error 529 overloaded"), TransientBackendError)
    assert not isinstance(
        classify_failure("invalid flag"), (QuotaExceededError, TransientBackendError)
    )


def test_claude_envelope_usage_adds_cached_and_fresh_input() -> None:
    stdout = (
        'warming up\n{"type":"result","subtype":"success","is_error":false,'
        '"structured_output":{"ok":true},"total_cost_usd":0.0003,'
        '"usage":{"input_tokens":2,"cache_creation_input_tokens":1170,'
        '"cache_read_input_tokens":30,"output_tokens":74},'
        '"modelUsage":{"claude-haiku":{}}}'
    )
    envelope = parse_envelope(stdout)
    usage, model = usage_from_envelope(envelope)
    assert envelope["structured_output"] == {"ok": True}
    assert (usage.input_tokens, usage.output_tokens, model) == (1202, 74, "claude-haiku")


def test_staged_images_get_neutral_names_in_order(tmp_path: Path) -> None:
    source = tmp_path / "Owner Name - villa.PNG"
    source.write_bytes(b"png")
    names = stage_images((source, source), tmp_path / "run")
    assert names == ["image-01.png", "image-02.png"]
    assert (tmp_path / "run" / "image-02.png").read_bytes() == b"png"
