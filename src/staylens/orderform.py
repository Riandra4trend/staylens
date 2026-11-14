"""The order form: a page on 127.0.0.1 where a purchased tour is entered and provisioned.

Fill in the property, pick a lead's photos or upload images (ordinary photos or 360 panoramas),
submit; the same provisioning steps as ``tours order`` then run in the background while the
page shows each step, and ends with the live address and the repository.

The server is for the operator's own machine only: it binds to loopback, rejects requests whose
Host header is not that loopback address (so a web page elsewhere cannot reach it through DNS
rebinding) and requires a custom header on every write (so a cross-site form post cannot
trigger it).
"""

from __future__ import annotations

import json
import logging
import re
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from pydantic import ValidationError

from staylens import pipeline
from staylens.app import App
from staylens.errors import StayLensError
from staylens.outreach.mailers import build_mailer
from staylens.provision.slugs import hostname_for, validate_slug
from staylens.schemas.tour import (
    TourBranding,
    TourConfig,
    TourContact,
    TourLink,
    TourOwner,
    TourScene,
)
from staylens.tour.draft import ARROW_PITCH, NEXT_YAW, PREVIOUS_YAW, default_slug, slugify

log = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 80_000_000
MAX_JSON_BYTES = 1_000_000
UPLOAD_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
SESSION_PATTERN = re.compile(r"^[a-f0-9]{16}$")
WRITE_HEADER = "X-StayLens-Form"


def plain(exc: Exception) -> str:
    """An error as the page shows it: without the provisioning step tag in front."""
    return re.sub(r"^\[\w+\]\s*", "", str(exc))


def safe_file_name(name: str) -> str | None:
    """A bare, harmless file name with an allowed image suffix, or None."""
    base = Path(name.replace("\\", "/")).name
    stem, suffix = Path(base).stem, Path(base).suffix.lower()
    stem = re.sub(r"[^A-Za-z0-9_-]+", "-", stem).strip("-")[:60]
    if not stem or suffix not in UPLOAD_SUFFIXES:
        return None
    return f"{stem}{suffix}"


def scenes_from_uploads(items: list[dict[str, Any]]) -> list[TourScene]:
    """Scenes in the given order, each linked to the next and the previous one."""
    used: set[str] = set()
    ids: list[str] = []
    for position, item in enumerate(items):
        base = slugify(str(item.get("title") or ""), max_length=32) or "scene"
        candidate = base if base not in used else f"{base}-{position + 1}"
        used.add(candidate)
        ids.append(candidate)
    scenes: list[TourScene] = []
    for position, item in enumerate(items):
        links = []
        if position + 1 < len(items):
            links.append(
                TourLink(
                    to=ids[position + 1],
                    yaw=NEXT_YAW,
                    pitch=ARROW_PITCH,
                    label=str(items[position + 1].get("title") or "") or None,
                )
            )
        if position > 0:
            links.append(
                TourLink(
                    to=ids[position - 1],
                    yaw=PREVIOUS_YAW,
                    pitch=ARROW_PITCH,
                    label=str(items[position - 1].get("title") or "") or None,
                )
            )
        scenes.append(
            TourScene(
                id=ids[position],
                title=str(item.get("title") or f"Scene {position + 1}"),
                kind=item.get("kind") or "flat",
                source=str(item["file"]),
                links=links,
                surroundings=str(item.get("around") or "").strip()[:600] or None,
            )
        )
    return scenes


class OrderService:
    """What the form can do, independent of HTTP."""

    def __init__(self, app: App) -> None:
        self.app = app
        self.uploads_root = app.workspace.root / "tours" / "_uploads"
        self._threads: dict[str, threading.Thread] = {}

    def info(self) -> dict[str, Any]:
        hosting, github = self.app.cfg.hosting, self.app.cfg.github
        return {
            "base_domain": hosting.base_domain,
            "mode": hosting.mode,
            "repo_prefix": github.repo_prefix,
            "github_owner": github.owner,
            "panorama_enabled": self.app.cfg.panorama.enabled,
        }

    def slug_state(self, slug: str) -> dict[str, Any]:
        try:
            validate_slug(slug, self.app.db, self.app.cfg)
            return {"available": True, "hostname": hostname_for(slug, self.app.cfg)}
        except StayLensError as exc:
            return {"available": False, "reason": plain(exc)}

    def leads(self) -> list[dict[str, Any]]:
        """Leads whose photos are already on disk, so a tour can be built from them."""
        rows = []
        for lead in self.app.db.list_leads():
            if "tour" not in self.app.db.media_for(lead.lead_id):
                continue
            rows.append(
                {
                    "lead_id": lead.lead_id,
                    "name": lead.listing.name,
                    "slug": default_slug(lead.listing),
                    "place": ", ".join(
                        p for p in (lead.listing.city, lead.listing.country_code) if p
                    ),
                }
            )
        return rows

    def save_upload(self, session: str, name: str, body: bytes) -> str:
        safe = safe_file_name(name)
        if not SESSION_PATTERN.fullmatch(session) or safe is None:
            raise ValueError("upload needs a session id and a .jpg, .png or .webp file name")
        target = self.uploads_root / session / safe
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
        return safe

    def create(self, form: dict[str, Any]) -> dict[str, Any]:
        """Validate the form, store the order and start provisioning in the background."""
        owner = None
        if form.get("owner_email"):
            owner = TourOwner(
                name=str(form.get("owner_name") or form.get("title") or "Owner"),
                email=str(form["owner_email"]),
            )
        contact = TourContact(
            cta_label=str(form.get("cta_label") or "Book this stay"),
            booking_url=form.get("booking_url") or None,
            whatsapp=form.get("whatsapp") or None,
            email=form.get("contact_email") or None,
            website=form.get("website") or None,
        )
        slug = str(form.get("slug") or "")
        lead_id = form.get("lead_id")
        if lead_id:
            lead = self.app.db.get_lead(str(lead_id))
            if lead is None:
                raise ValueError(f"unknown lead {lead_id!r}")
            tour = pipeline.order_from_lead(
                self.app,
                lead,
                slug=slug or None,
                owner=owner,
                contact=contact,
                title=str(form.get("title") or "") or None,
                subtitle=str(form.get("subtitle") or "") or None,
                with_spheres=bool(form.get("ai_360", True)),
            )
        else:
            session = str(form.get("upload_session") or "")
            if not SESSION_PATTERN.fullmatch(session):
                raise ValueError("upload the images first")
            items = [item for item in form.get("scenes") or [] if isinstance(item, dict)]
            for item in items:
                if safe_file_name(str(item.get("file") or "")) != item.get("file"):
                    raise ValueError(f"unexpected image name {item.get('file')!r}")
            branding = TourBranding(
                primary_color=str(form.get("primary_color") or TourBranding().primary_color),
                accent_color=str(form.get("accent_color") or TourBranding().accent_color),
            )
            plan = form.get("plan_file") or None
            if plan is not None and safe_file_name(str(plan)) != plan:
                raise ValueError(f"unexpected floor plan name {plan!r}")
            config = TourConfig(
                slug=slug,
                title=str(form.get("title") or ""),
                subtitle=form.get("subtitle") or None,
                description=form.get("description") or None,
                locale=form.get("locale") or "en",
                scenes=scenes_from_uploads(items),
                branding=branding,
                contact=contact,
                owner=owner,
                plan=plan,
                ai_360=bool(form.get("ai_360")),
                context=str(form.get("context") or "").strip() or None,
            )
            tour = pipeline.order_from_config(self.app, config, self.uploads_root / session)
        thread = threading.Thread(
            target=self._provision, args=(tour.tour_id,), name=f"tour-{tour.slug}", daemon=True
        )
        self._threads[tour.tour_id] = thread
        thread.start()
        return {"tour_id": tour.tour_id, "slug": tour.slug}

    def _provision(self, tour_id: str) -> None:
        try:
            mailer = build_mailer(self.app.cfg, self.app.workspace)
            pipeline.provision(self.app, tour_id, mailer=mailer)
        except Exception as exc:  # recorded so the page can show it; the server stays up
            log.exception("provisioning %s crashed", tour_id)
            self.app.db.update_tour(tour_id, status="failed", error=f"{type(exc).__name__}: {exc}")

    def status(self, tour_id: str) -> dict[str, Any] | None:
        tour = self.app.db.get_tour(tour_id)
        if tour is None:
            return None
        steps = self.app.db.steps_for(tour.tour_id)
        return {
            "tour_id": tour.tour_id,
            "slug": tour.slug,
            "status": tour.status,
            "url": f"https://{tour.hostname}/" if tour.hostname else None,
            "repo": f"https://github.com/{tour.repo}" if tour.repo else None,
            "error": tour.error,
            "steps": [
                {
                    "key": key,
                    "status": steps[key].status if key in steps else "pending",
                    "attempts": steps[key].attempts if key in steps else 0,
                    "error": steps[key].error if key in steps else None,
                }
                for key in pipeline_steps()
            ],
        }


def pipeline_steps() -> tuple[str, ...]:
    from staylens.provision.runner import STEPS

    return tuple(STEPS)


def make_handler(service: OrderService, allowed_hosts: set[str]) -> type[BaseHTTPRequestHandler]:
    page = resources.files("staylens").joinpath("templates/orderform.html").read_bytes()

    class Handler(BaseHTTPRequestHandler):
        server_version = "StayLensOrderForm"

        def log_message(self, format: str, *args: Any) -> None:
            log.debug("order form: " + format, *args)

        def _send(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self' 'unsafe-inline'")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, payload: Any, status: HTTPStatus = HTTPStatus.OK) -> None:
            self._send(status, json.dumps(payload).encode("utf-8"), "application/json")

        def _guard(self, *, write: bool) -> bool:
            if self.headers.get("Host", "").lower() not in allowed_hosts:
                self._json({"error": "unexpected Host header"}, HTTPStatus.FORBIDDEN)
                return False
            if write and self.headers.get(WRITE_HEADER) != "1":
                self._json({"error": f"missing {WRITE_HEADER} header"}, HTTPStatus.FORBIDDEN)
                return False
            return True

        def _body(self, limit: int) -> bytes | None:
            try:
                length = int(self.headers.get("Content-Length") or "")
            except ValueError:
                self._json({"error": "Content-Length required"}, HTTPStatus.LENGTH_REQUIRED)
                return None
            if length > limit:
                self._json({"error": "body too large"}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
                return None
            return self.rfile.read(length)

        def do_GET(self) -> None:
            if not self._guard(write=False):
                return
            url = urlsplit(self.path)
            if url.path == "/":
                self._send(HTTPStatus.OK, page, "text/html; charset=utf-8")
            elif url.path == "/favicon.ico":
                self.send_response(HTTPStatus.NO_CONTENT)
                self.end_headers()
            elif url.path == "/api/info":
                self._json(service.info())
            elif url.path == "/api/leads":
                self._json(service.leads())
            elif url.path == "/api/slug":
                slug = (parse_qs(url.query).get("slug") or [""])[0]
                self._json(service.slug_state(slug))
            elif url.path.startswith("/api/orders/"):
                state = service.status(url.path.rsplit("/", 1)[-1])
                if state is None:
                    self._json({"error": "unknown order"}, HTTPStatus.NOT_FOUND)
                else:
                    self._json(state)
            else:
                self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            if not self._guard(write=True):
                return
            url = urlsplit(self.path)
            parts = url.path.strip("/").split("/")
            try:
                if len(parts) == 4 and parts[:2] == ["api", "uploads"]:
                    body = self._body(MAX_UPLOAD_BYTES)
                    if body is not None:
                        name = unquote(parts[3])
                        self._json({"file": service.save_upload(parts[2], name, body)})
                elif url.path == "/api/orders":
                    body = self._body(MAX_JSON_BYTES)
                    if body is not None:
                        form = json.loads(body)
                        if not isinstance(form, dict):
                            raise ValueError("the order must be a JSON object")
                        self._json(service.create(form), HTTPStatus.CREATED)
                else:
                    self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)
            except ValidationError as exc:
                problems = [
                    f"{'.'.join(str(p) for p in error['loc'])}: {error['msg']}"
                    for error in exc.errors()
                ]
                self._json({"error": "; ".join(problems)}, HTTPStatus.UNPROCESSABLE_ENTITY)
            except (ValueError, KeyError, StayLensError) as exc:
                self._json({"error": plain(exc)}, HTTPStatus.UNPROCESSABLE_ENTITY)

    return Handler


def make_server(app: App, port: int) -> ThreadingHTTPServer:
    """Server bound to loopback; ``port`` 0 picks a free one."""
    allowed: set[str] = set()
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(OrderService(app), allowed))
    bound = server.server_address[1]
    allowed.update({f"127.0.0.1:{bound}", f"localhost:{bound}"})
    return server


def serve(app: App, *, port: int, open_browser: bool) -> None:
    server = make_server(app, port)
    address = f"http://127.0.0.1:{server.server_address[1]}/"
    log.info("Order form at %s (Ctrl+C to stop)", address)
    if open_browser:
        webbrowser.open(address)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("order form stopped")
    finally:
        server.server_close()
