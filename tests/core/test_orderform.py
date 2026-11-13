"""The local order form: what it accepts, what it refuses and who may talk to it."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.client import HTTPConnection
from pathlib import Path
from typing import Any

import pytest

from staylens.app import App
from staylens.config import AppConfig
from staylens.orderform import (
    OrderService,
    make_server,
    safe_file_name,
    scenes_from_uploads,
)

SESSION = "0123456789abcdef"


@pytest.fixture
def app(tmp_path: Path) -> Iterator[App]:
    cfg = AppConfig.model_validate(
        {
            "paths": {"workspace": str(tmp_path / "workspace")},
            "hosting": {"base_domain": "example.com"},
        }
    )
    with App(cfg) as loaded:
        yield loaded


@pytest.fixture
def server(app: App) -> Iterator[tuple[str, int]]:
    httpd = make_server(app, 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield "127.0.0.1", httpd.server_address[1]
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=5)


def call(
    server: tuple[str, int],
    method: str,
    path: str,
    *,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, Any]:
    connection = HTTPConnection(*server, timeout=10)
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        raw = response.read()
    finally:
        connection.close()
    is_json = response.getheader("Content-Type", "").startswith("application/json")
    return response.status, json.loads(raw) if is_json else raw


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("Pool View.JPG", "Pool-View.jpg"),
        ("../../etc/passwd.png", "passwd.png"),
        ("C:\\Users\\me\\living room.webp", "living-room.webp"),
        ("..png", None),
        ("shell.php", None),
        ("photo.jpg.exe", None),
        ("", None),
    ],
)
def test_upload_names_are_reduced_to_a_harmless_image_name(
    given: str, expected: str | None
) -> None:
    assert safe_file_name(given) == expected


def test_uploaded_scenes_form_a_walk_in_the_given_order() -> None:
    scenes = scenes_from_uploads(
        [
            {"file": "a.jpg", "title": "Pool"},
            {"file": "b.jpg", "title": "Pool", "kind": "equirect"},
            {"file": "c.jpg", "title": ""},
        ]
    )
    assert [scene.id for scene in scenes] == ["pool", "pool-2", "scene"]
    assert [scene.kind for scene in scenes] == ["flat", "equirect", "flat"]
    assert scenes[2].title == "Scene 3"
    assert [link.to for link in scenes[0].links] == ["pool-2"]
    assert [link.to for link in scenes[1].links] == ["scene", "pool"]
    assert [link.to for link in scenes[2].links] == ["pool-2"]


def test_slug_state_explains_why_a_slug_cannot_be_used(app: App) -> None:
    service = OrderService(app)
    assert service.slug_state("villa-sol") == {
        "available": True,
        "hostname": "villa-sol.example.com",
    }
    for slug in ("www", "Villa Sol", "a"):
        state = service.slug_state(slug)
        assert state["available"] is False
        assert state["reason"].startswith("slug ")


def test_the_page_and_the_api_answer_on_loopback(server: tuple[str, int]) -> None:
    status, page = call(server, "GET", "/")
    assert status == 200 and b"New virtual tour" in page
    status, info = call(server, "GET", "/api/info")
    assert status == 200 and info["base_domain"] == "example.com"
    status, state = call(server, "GET", "/api/slug?slug=villa-sol")
    assert status == 200 and state["available"] is True
    assert call(server, "GET", "/api/orders/unknown")[0] == 404


def test_requests_for_another_host_name_are_refused(server: tuple[str, int]) -> None:
    status, body = call(server, "GET", "/api/info", headers={"Host": "attacker.example"})
    assert status == 403 and "Host" in body["error"]


def test_writes_need_the_form_header(server: tuple[str, int], app: App) -> None:
    status, _ = call(server, "POST", f"/api/uploads/{SESSION}/pool.jpg", body=b"\xff\xd8\xff")
    assert status == 403
    assert not (app.workspace.root / "tours" / "_uploads").exists()


def test_an_upload_is_stored_under_its_session_with_a_safe_name(
    server: tuple[str, int], app: App
) -> None:
    headers = {"X-StayLens-Form": "1"}
    status, saved = call(
        server, "POST", f"/api/uploads/{SESSION}/Pool%20View.JPG", body=b"\xff\xd8\xffdata",
        headers=headers,
    )  # fmt: skip
    assert status == 200 and saved == {"file": "Pool-View.jpg"}
    stored = app.workspace.root / "tours" / "_uploads" / SESSION / "Pool-View.jpg"
    assert stored.read_bytes() == b"\xff\xd8\xffdata"

    assert (
        call(server, "POST", "/api/uploads/not-a-session/x.jpg", body=b"x", headers=headers)[0]
        == 422
    )
    assert (
        call(server, "POST", f"/api/uploads/{SESSION}/x.php", body=b"x", headers=headers)[0] == 422
    )


def test_an_order_with_problems_is_rejected_with_the_reason(
    server: tuple[str, int], app: App
) -> None:
    headers = {"X-StayLens-Form": "1", "Content-Type": "application/json"}

    def order(form: dict[str, Any]) -> tuple[int, Any]:
        return call(server, "POST", "/api/orders", body=json.dumps(form).encode(), headers=headers)

    status, body = order({"title": "Villa Sol", "slug": "villa-sol"})
    assert status == 422 and "upload the images first" in body["error"]

    scenes = [{"file": "pool.jpg", "title": "Pool"}]
    status, body = order(
        {"title": "Villa Sol", "slug": "www", "upload_session": SESSION, "scenes": scenes}
    )
    assert status == 422 and "www" in body["error"]

    status, body = order(
        {"title": "Villa Sol", "slug": "villa-sol", "upload_session": SESSION, "scenes": []}
    )
    assert status == 422 and "scenes" in body["error"]

    traversal = [{"file": "../secret.jpg", "title": "Pool"}]
    status, body = order(
        {"title": "Villa Sol", "slug": "villa-sol", "upload_session": SESSION, "scenes": traversal}
    )
    assert status == 422 and "unexpected image name" in body["error"]
    assert app.db.list_tours() == []
