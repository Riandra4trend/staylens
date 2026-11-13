"""``review.html``: every lead with its score, contacts, teaser film and drafted message on one
page, next to the commands that approve or reject it. Written into ``<workspace>/reports`` and
opened from disk, so media is linked by relative path and nothing is uploaded.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

from jinja2 import Environment, PackageLoader, select_autoescape

from staylens.app import App
from staylens.schemas.common import utcnow

MAX_LEADS = 300

_ENV = Environment(
    loader=PackageLoader("staylens", "templates"),
    autoescape=select_autoescape(enabled_extensions=("html", "j2")),
    trim_blocks=True,
    lstrip_blocks=True,
)


def _relative(target: Path, start: Path) -> str:
    """POSIX path from the report directory to a workspace file."""
    return Path("..", target.relative_to(start.parent)).as_posix()


def write_report(app: App) -> Path:
    reports_dir = app.workspace.reports_dir
    reports_dir.mkdir(parents=True, exist_ok=True)
    root = app.workspace.root
    all_leads = app.db.list_leads()
    rows: list[dict[str, Any]] = []
    for lead in all_leads[:MAX_LEADS]:
        listing = lead.listing
        media = app.db.media_for(lead.lead_id)
        teaser = media.get("teaser:16:9") or next(
            (record for kind, record in media.items() if kind.startswith("teaser:")), None
        )
        poster = teaser.meta.get("poster") if teaser else None
        tour = media.get("tour")
        preview = app.db.get_preview(lead.lead_id)
        rows.append(
            {
                "lead_id": lead.lead_id,
                "name": listing.name,
                "url": listing.url,
                "website": listing.website,
                "place": ", ".join(p for p in (listing.city, listing.country_code) if p) or "-",
                "stage": lead.stage,
                "tier": lead.score.tier if lead.score else None,
                "score": f"{lead.score.score:g}" if lead.score else "",
                "reasons": lead.score.reasons if lead.score else [],
                "contacts": app.db.contacts_for(lead.lead_id),
                "video": _relative(root / teaser.path, reports_dir) if teaser else None,
                "poster": _relative(root / poster, reports_dir)
                if isinstance(poster, str)
                else None,
                "tour_index": (
                    _relative(root / tour.path / "index.html", reports_dir) if tour else None
                ),
                "preview_url": preview.url if preview else None,
                "preview_live": bool(preview and preview.published_at),
                "messages": app.db.list_messages(lead_id=lead.lead_id),
            }
        )
    counts = Counter(lead.stage for lead in all_leads)
    html = _ENV.get_template("report.html.j2").render(
        generated=f"{utcnow():%Y-%m-%d %H:%M} UTC",
        leads=rows,
        counts=sorted(counts.items()),
        provider=app.cfg.mail.provider,
        require_approval=str(app.cfg.outreach.require_approval).lower(),
    )
    path = reports_dir / "review.html"
    path.write_text(html, encoding="utf-8", newline="\n")
    return path
