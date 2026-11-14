"""WorkersAiGenerator against a mocked Cloudflare API."""

from __future__ import annotations

import base64
from collections.abc import Callable

import httpx
import pytest

from staylens.errors import MediaError
from staylens.panorama.generator import RETRY_DELAYS_S, WorkersAiGenerator

IMAGE = b"\x89PNG\r\n\x1a\nfake image"
CANVAS = b"\x89PNG\r\n\x1a\ncanvas bytes"


def ok() -> httpx.Response:
    image = base64.b64encode(IMAGE).decode()
    return httpx.Response(200, json={"success": True, "result": {"image": image}})


def failure(status: int, message: str) -> httpx.Response:
    return httpx.Response(
        status, json={"success": False, "errors": [{"message": message, "code": 1}]}
    )


class Api:
    """Answers requests from a script and records what was sent."""

    def __init__(self, *answers: httpx.Response) -> None:
        self.answers = list(answers)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        request.read()
        self.requests.append(request)
        return self.answers.pop(0)


class Credentials:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> tuple[str, str]:
        self.calls += 1
        return "acc123", f"token-{self.calls}"


def generator(
    api: Api,
    credentials: Callable[[], tuple[str, str]],
    sleeps: list[float],
    model: str = "@cf/black-forest-labs/flux-2-dev",
) -> WorkersAiGenerator:
    client = httpx.Client(transport=httpx.MockTransport(api))
    return WorkersAiGenerator(
        credentials, model, timeout_s=30.0, client=client, sleep=sleeps.append
    )


def run(gen: WorkersAiGenerator) -> bytes:
    return gen.generate(CANVAS, "the prompt", width=1920, height=960, seed=7, steps=25)


def test_sends_a_multipart_form_with_the_canvas() -> None:
    api, credentials, sleeps = Api(ok()), Credentials(), []
    assert run(generator(api, credentials, sleeps)) == IMAGE
    request = api.requests[0]
    assert request.method == "POST"
    assert str(request.url) == (
        "https://api.cloudflare.com/client/v4/accounts/acc123/ai/run/"
        "@cf/black-forest-labs/flux-2-dev"
    )
    assert request.headers["Authorization"] == "Bearer token-1"
    assert request.headers["Content-Type"].startswith("multipart/form-data")
    body = request.content
    for name, value in (
        ("prompt", b"the prompt"),
        ("width", b"1920"),
        ("height", b"960"),
        ("steps", b"25"),
        ("seed", b"7"),
    ):
        assert f'name="{name}"\r\n\r\n'.encode() + value in body, name
    assert b'name="input_image_0"; filename="canvas.png"' in body
    assert b"Content-Type: image/png\r\n\r\n" + CANVAS in body
    assert b"input_image_1" not in body
    assert sleeps == []


def test_model_without_prefix_gets_it() -> None:
    api = Api(ok())
    gen = generator(api, Credentials(), [], model="black-forest-labs/flux-2-dev")
    assert gen.model == "@cf/black-forest-labs/flux-2-dev"
    run(gen)
    assert api.requests[0].url.path.endswith("/ai/run/@cf/black-forest-labs/flux-2-dev")


def test_credentials_are_asked_lazily_and_once() -> None:
    api, credentials = Api(ok(), ok()), Credentials()
    gen = generator(api, credentials, [])
    assert credentials.calls == 0
    run(gen)
    run(gen)
    assert credentials.calls == 1


def test_refused_token_is_refreshed_once() -> None:
    api, credentials, sleeps = Api(failure(401, "Authentication error"), ok()), Credentials(), []
    assert run(generator(api, credentials, sleeps)) == IMAGE
    assert credentials.calls == 2
    assert [r.headers["Authorization"] for r in api.requests] == [
        "Bearer token-1",
        "Bearer token-2",
    ]
    assert sleeps == []


def test_spent_daily_allocation_fails_without_waiting() -> None:
    message = (
        "AiError: AiError: you have used up your daily free allocation of 10,000 neurons, "
        "please upgrade to Cloudflare's Workers Paid plan if you would like to continue usage."
    )
    api, sleeps = Api(failure(429, message)), []
    with pytest.raises(
        MediaError,
        match="daily free allocation of the Cloudflare account is used up; it resets at 00:00 UTC",
    ):
        run(generator(api, Credentials(), sleeps))
    assert sleeps == []
    assert len(api.requests) == 1


def test_token_refused_twice_asks_for_a_login() -> None:
    api = Api(failure(401, "Authentication error"), failure(403, "Forbidden"))
    with pytest.raises(MediaError, match="staylens edge login") as excinfo:
        run(generator(api, Credentials(), []))
    assert "Forbidden" in str(excinfo.value)


def test_rate_limit_is_retried_after_the_planned_waits() -> None:
    api, sleeps = Api(failure(429, "Too many requests"), failure(503, "busy"), ok()), []
    assert run(generator(api, Credentials(), sleeps)) == IMAGE
    assert sleeps == list(RETRY_DELAYS_S[:2])


def test_persistent_server_error_names_the_last_message() -> None:
    answers = [failure(500, f"AiError: Internal server error {n}") for n in range(4)]
    api, sleeps = Api(*answers), []
    with pytest.raises(MediaError, match="Internal server error 3"):
        run(generator(api, Credentials(), sleeps))
    assert sleeps == [5.0, 20.0, 60.0]
    assert len(api.requests) == 4


def test_bad_request_fails_at_once() -> None:
    api, sleeps = Api(failure(400, "width must be at most 1920")), []
    with pytest.raises(MediaError, match="width must be at most 1920"):
        run(generator(api, Credentials(), sleeps))
    assert sleeps == []
    assert len(api.requests) == 1


def test_success_without_an_image_is_an_error() -> None:
    api = Api(httpx.Response(200, json={"success": True, "result": {}}))
    with pytest.raises(MediaError, match="without an image"):
        run(generator(api, Credentials(), []))


def test_non_json_error_body_is_quoted() -> None:
    api = Api(httpx.Response(418, text="teapot says no"))
    with pytest.raises(MediaError, match="teapot says no"):
        run(generator(api, Credentials(), []))


def test_network_errors_are_retried() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectError("connection reset", request=request)
        return ok()

    sleeps: list[float] = []
    gen = WorkersAiGenerator(
        Credentials(),
        "@cf/black-forest-labs/flux-2-dev",
        timeout_s=30.0,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=sleeps.append,
    )
    assert run(gen) == IMAGE
    assert sleeps == [5.0]
