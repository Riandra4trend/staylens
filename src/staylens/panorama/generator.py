"""Image models that complete a photo into a sphere.

``WorkersAiGenerator`` runs a Workers AI image model (FLUX.2 [dev] by default) in the
project's Cloudflare account. The canvas goes up as ``input_image_0`` of a multipart form;
the answer is JSON with the image in base64. Only the canvas is sent: a second reference
image with the original photo made the model copy objects from it into the surroundings.

A ``SphereGenerator`` (``staylens.panorama.local``) works from the photo itself instead of the
canvas: it paints the sphere view by view and needs the photo at full resolution.
"""

from __future__ import annotations

import base64
import binascii
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

import httpx

from staylens.errors import MediaError

if TYPE_CHECKING:
    from staylens.panorama.prompt import SceneContext

log = logging.getLogger(__name__)

API_BASE = "https://api.cloudflare.com/client/v4/accounts"
RETRY_DELAYS_S = (5.0, 20.0, 60.0)  # waits before the 2nd, 3rd and 4th attempt
LOGIN_HINT = "run `python -m staylens edge login` and try again"
# Part of the 429 message when the free daily neurons are spent (seen live): "you have used up
# your daily free allocation of 10,000 neurons".
QUOTA_HINT = "daily free allocation"


class Generator(Protocol):
    """Completes a canvas PNG into an equirectangular image of ``width`` x ``height``."""

    model: str

    def generate(
        self, canvas_png: bytes, prompt: str, *, width: int, height: int, seed: int, steps: int
    ) -> bytes: ...


@runtime_checkable
class SphereGenerator(Protocol):
    """Completes the sphere around a photo file; answers with a PNG ``width`` x ``width / 2``.
    ``method`` names how it paints, beyond the model: it is part of the cache key, so a
    changed method makes new spheres instead of returning the old ones."""

    model: str
    method: str

    def generate_sphere(
        self,
        photo: Path,
        context: SceneContext,
        *,
        hfov: float,
        pitch: float,
        width: int,
        seed: int,
    ) -> bytes: ...


def _error_message(response: httpx.Response) -> str:
    """The API's own error text, else the start of the body."""
    try:
        data = response.json()
    except ValueError:
        data = None
    if isinstance(data, dict):
        errors = data.get("errors")
        if isinstance(errors, list):
            messages = [
                str(error.get("message"))
                for error in errors
                if isinstance(error, dict) and error.get("message")
            ]
            if messages:
                return "; ".join(messages)
    text = response.text.strip()
    return text[:300] if text else response.reason_phrase or "no details"


class WorkersAiGenerator:
    """Workers AI image model. ``credentials`` returns (account id, bearer token); it is asked
    once, and once more after the API refused the token (OAuth tokens expire and a fresh call
    refreshes them). Rate limits and server errors are retried after 5, 20 and 60 seconds;
    network errors count as server errors. A 429 that says the daily allocation is spent fails
    at once."""

    def __init__(
        self,
        credentials: Callable[[], tuple[str, str]],
        model: str,
        *,
        timeout_s: float,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.model = model if model.startswith("@cf/") else f"@cf/{model}"
        self._credentials = credentials
        self._cached: tuple[str, str] | None = None
        self._timeout_s = timeout_s
        self._client = client
        self._sleep = sleep

    def _login(self, *, refresh: bool = False) -> tuple[str, str]:
        if self._cached is None or refresh:
            self._cached = self._credentials()
        return self._cached

    def generate(
        self, canvas_png: bytes, prompt: str, *, width: int, height: int, seed: int, steps: int
    ) -> bytes:
        fields = {
            "prompt": prompt,
            "width": str(width),
            "height": str(height),
            "steps": str(steps),
            "seed": str(seed),
        }
        files = {"input_image_0": ("canvas.png", canvas_png, "image/png")}
        if self._client is not None:
            return self._run(self._client, fields, files)
        with httpx.Client(timeout=self._timeout_s) as client:
            return self._run(client, fields, files)

    def _run(
        self,
        client: httpx.Client,
        fields: dict[str, str],
        files: dict[str, tuple[str, bytes, str]],
    ) -> bytes:
        account_id, token = self._login()
        refreshed = False
        delays = list(RETRY_DELAYS_S)
        while True:
            try:
                response = client.post(
                    f"{API_BASE}/{account_id}/ai/run/{self.model}",
                    headers={"Authorization": f"Bearer {token}"},
                    data=fields,
                    files=files,
                    timeout=self._timeout_s,
                )
            except httpx.TransportError as exc:
                problem = f"{type(exc).__name__}: {exc}"
            else:
                status = response.status_code
                if status in (401, 403):
                    if refreshed:
                        raise MediaError(
                            f"Workers AI refused the Cloudflare sign-in ({status}: "
                            f"{_error_message(response)}); {LOGIN_HINT}"
                        )
                    refreshed = True
                    account_id, token = self._login(refresh=True)
                    continue
                if status < 400:
                    return self._image(response)
                message = _error_message(response)
                problem = f"HTTP {status}: {message}"
                if status == 429 and QUOTA_HINT in message.lower():
                    # The account's daily allocation is gone: waiting a minute cannot help.
                    raise MediaError(
                        f"Workers AI {self.model}: the daily free allocation of the Cloudflare "
                        "account is used up; it resets at 00:00 UTC, and the Workers Paid plan "
                        f"lifts the cap ({message})"
                    )
                if status != 429 and status < 500:
                    raise MediaError(f"Workers AI {self.model} rejected the request ({problem})")
            if not delays:
                raise MediaError(
                    f"Workers AI {self.model} failed after {len(RETRY_DELAYS_S) + 1} attempts "
                    f"({problem})"
                )
            delay = delays.pop(0)
            log.warning("Workers AI %s: %s; retrying in %.0fs", self.model, problem, delay)
            self._sleep(delay)

    def _image(self, response: httpx.Response) -> bytes:
        try:
            data = response.json()
        except ValueError as exc:
            raise MediaError(f"Workers AI {self.model} answered without JSON") from exc
        result = data.get("result") if isinstance(data, dict) else None
        image = result.get("image") if isinstance(result, dict) else None
        if not isinstance(image, str) or not image:
            raise MediaError(
                f"Workers AI {self.model} answered without an image: {response.text[:300]}"
            )
        try:
            return base64.b64decode(image, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise MediaError(f"Workers AI {self.model} sent an image that is not base64") from exc
