"""Preview pages: one private landing page per lead with the teaser film, the preview tour
and the two offers.

A preview lives at ``https://<previews host>/<token>/``. The token is random and unguessable,
the page is marked noindex, and it expires (``outreach.preview_ttl_days``), because it shows a
property's listing photos to exactly one audience: that property's owner.
"""

from __future__ import annotations

import secrets
import shutil
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from jinja2 import Environment, PackageLoader, select_autoescape

from staylens.config import AppConfig, OfferConfig
from staylens.errors import ConfigError, MediaError
from staylens.schemas.leads import LeadRecord, MediaRecord

FILM_FILES = {"16:9": "film-16x9.mp4", "9:16": "film-9x16.mp4"}
POSTER_FILE = "poster.jpg"
TALL_POSTER_FILE = "poster-9x16.jpg"
TOUR_DIR = "tour"

_ENV = Environment(
    loader=PackageLoader("staylens", "templates"),
    autoescape=select_autoescape(enabled_extensions=("html", "j2")),
    trim_blocks=True,
    lstrip_blocks=True,
)


def new_token() -> str:
    """12 URL-safe characters (72 random bits)."""
    return secrets.token_urlsafe(9)


def preview_url(cfg: AppConfig, token: str) -> str:
    if not cfg.hosting.base_domain:
        raise ConfigError("hosting.base_domain is not set; previews have nowhere to live")
    return f"https://{cfg.hosting.previews_host}/{token}/"


def price_label(offer: OfferConfig) -> str:
    amount = f"{offer.price:,.0f}" if float(offer.price).is_integer() else f"{offer.price:,.2f}"
    return f"${amount}" if offer.currency.upper() == "USD" else f"{amount} {offer.currency}"


def _mailto(address: str, subject: str, body: str = "") -> str:
    query = f"subject={quote(subject)}"
    if body:
        query += f"&body={quote(body)}"
    return f"mailto:{address}?{query}"


def build_preview(
    lead: LeadRecord,
    media: dict[str, MediaRecord],
    workspace_root: Path,
    out_dir: Path,
    cfg: AppConfig,
    *,
    expires_at: datetime,
) -> Path:
    """Assemble the preview directory for ``lead`` from its built media. ``media`` paths are
    relative to ``workspace_root``. Raises MediaError when there is neither a film nor a tour."""
    reply_to = cfg.sender.reply_to.strip() or cfg.sender.email_from.strip()
    if not reply_to:
        raise ConfigError("sender.reply_to or sender.email_from is needed for the preview page")
    staging = out_dir.with_name(out_dir.name + ".building")
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)

    films: dict[str, str] = {}
    posters: dict[str, Path] = {}
    for aspect, file_name in FILM_FILES.items():
        record = media.get(f"teaser:{aspect}")
        if record is None:
            continue
        source = workspace_root / record.path
        if not source.is_file():
            raise MediaError(f"teaser film is missing on disk: {source}")
        shutil.copyfile(source, staging / file_name)
        films[aspect] = file_name
        poster_rel = record.meta.get("poster")
        if isinstance(poster_rel, str) and (workspace_root / poster_rel).is_file():
            posters[aspect] = workspace_root / poster_rel
    if posters:
        # poster.jpg is also the picture the outreach email links, so it always exists.
        shutil.copyfile(posters.get("16:9") or next(iter(posters.values())), staging / POSTER_FILE)
    if "9:16" in posters:
        shutil.copyfile(posters["9:16"], staging / TALL_POSTER_FILE)

    tour = media.get("tour")
    has_tour = tour is not None and (workspace_root / tour.path / "index.html").is_file()
    if has_tour and tour is not None:
        shutil.copytree(workspace_root / tour.path, staging / TOUR_DIR)
    if not films and not has_tour:
        shutil.rmtree(staging, ignore_errors=True)
        raise MediaError(f"{lead.lead_id} has no teaser film and no preview tour to publish")

    name = lead.listing.name
    website = cfg.sender.website.strip()
    html = _ENV.get_template("preview.html.j2").render(
        property_name=name,
        company=cfg.sender.company_name,
        sender_name=cfg.sender.sender_name,
        postal_address=cfg.sender.postal_address,
        website=website,
        website_label=website.removeprefix("https://").removeprefix("http://").rstrip("/"),
        expires_on=f"{expires_at:%d %B %Y}",
        film_wide=films.get("16:9"),
        film_tall=films.get("9:16"),
        tall_poster=TALL_POSTER_FILE if "9:16" in posters else POSTER_FILE,
        has_tour=has_tour,
        offers=[
            {"name": offer.name, "blurb": offer.blurb, "price_label": price_label(offer)}
            for offer in (cfg.offers.video, cfg.offers.tour)
        ],
        order_mailto=_mailto(reply_to, f"{name}: film and virtual tour"),
        remove_mailto=_mailto(reply_to, f"Remove the preview of {name}", "unsubscribe"),
    )
    (staging / "index.html").write_text(html, encoding="utf-8", newline="\n")

    shutil.rmtree(out_dir, ignore_errors=True)
    staging.replace(out_dir)
    return out_dir
