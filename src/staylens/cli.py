"""Command line interface (run with ``python -m staylens``)."""

from __future__ import annotations

import json
import logging
import shutil
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Literal, cast, get_args

import typer
from rich.console import Console
from rich.logging import RichHandler
from rich.markup import escape
from rich.table import Table

from staylens import pipeline
from staylens.app import App
from staylens.brief import (
    BriefInput,
    manual_listing,
    note_from_option,
    photo_files,
    read_brief_file,
)
from staylens.config import DEFAULT_CONFIG_NAME, load_yaml
from staylens.doctor import run_checks
from staylens.errors import ConfigError, QuotaExceededError, StayLensError
from staylens.fetch.browser import BrowserSession
from staylens.provision.runner import STEPS
from staylens.regions import REGIONS, region_locations
from staylens.schemas.common import utcnow
from staylens.schemas.leads import LeadRecord, LeadStage, Listing, PropertyType, SearchQuery
from staylens.schemas.outreach import MessageStatus
from staylens.schemas.tour import TourConfig, TourContact, TourOwner
from staylens.sources.base import listing_for_url, source_names

app = typer.Typer(
    no_args_is_help=True,
    add_completion=False,
    help="Leads, 360-style media and reviewed outreach for luxury stays.",
)
leads_app = typer.Typer(no_args_is_help=True, help="Inspect discovered leads.")
outreach_app = typer.Typer(no_args_is_help=True, help="Draft, review and send messages.")
suppress_app = typer.Typer(no_args_is_help=True, help="The do-not-contact list.")
tours_app = typer.Typer(no_args_is_help=True, help="Order and provision purchased tours.")
edge_app = typer.Typer(no_args_is_help=True, help="The Cloudflare Worker that hosts everything.")
app.add_typer(leads_app, name="leads")
app.add_typer(outreach_app, name="outreach")
app.add_typer(suppress_app, name="suppress")
app.add_typer(tours_app, name="tours")
app.add_typer(edge_app, name="edge")

console = Console()
log = logging.getLogger("staylens")
EXAMPLE_CONFIG = Path(__file__).resolve().parents[2] / "staylens.example.yaml"


@dataclass
class State:
    config: Path | None = None
    set_options: list[str] = field(default_factory=list)


@app.callback()
def main(
    ctx: typer.Context,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help=f"Config file (default {DEFAULT_CONFIG_NAME})"),
    ] = None,
    set_: Annotated[
        list[str] | None,
        typer.Option("--set", help="Config override key.path=value (repeatable)"),
    ] = None,
    verbose: Annotated[bool, typer.Option("--verbose", "-v")] = False,
) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(message)s",
        handlers=[RichHandler(console=console, show_path=False, rich_tracebacks=verbose)],
    )
    for noisy in ("httpx", "httpcore", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    ctx.obj = State(config=config, set_options=list(set_ or []))


@contextmanager
def open_app(ctx: typer.Context) -> Iterator[App]:
    """The App for one command; expected failures become a one-line message and exit code 1."""
    state = ctx.obj
    assert isinstance(state, State)
    try:
        with App.load(state.config, state.set_options) as loaded:
            yield loaded
    except QuotaExceededError as exc:
        console.print(
            f"[yellow]Usage limit reached:[/] {escape(str(exc))}\nFinished reasoning calls are "
            "cached; run the same command again later to continue."
        )
        raise typer.Exit(code=1) from exc
    except StayLensError as exc:
        console.print(f"[red]Error:[/] {escape(str(exc))}", highlight=False)
        raise typer.Exit(code=1) from exc


def _leads(
    loaded: App,
    lead_ids: list[str] | None,
    *,
    stages: tuple[LeadStage, ...],
    min_tier: str | None,
    limit: int | None,
) -> list[LeadRecord]:
    """Named leads, or the best leads currently in ``stages`` (optionally from a tier up)."""
    if lead_ids:
        found = []
        for lead_id in lead_ids:
            lead = loaded.db.get_lead(lead_id)
            if lead is None:
                raise ConfigError(f"unknown lead {lead_id!r} (see `leads list`)")
            found.append(lead)
        return found
    selected = [
        lead
        for stage in stages
        for lead in loaded.db.list_leads(stage=stage)
        if min_tier is None or pipeline.tier_at_least(lead, min_tier)
    ]
    selected.sort(key=lambda lead: -(lead.score.score if lead.score else 0.0))
    return selected[:limit] if limit is not None else selected


LeadArgs = Annotated[
    list[str] | None, typer.Argument(help="Lead ids; default: the best ready ones")
]
LimitOpt = Annotated[int, typer.Option("--limit", "-n", help="How many leads to process")]


# ---------------------------------------------------------------- setup


@app.command()
def init(
    force: Annotated[bool, typer.Option("--force", help="Overwrite an existing file")] = False,
) -> None:
    """Write staylens.yaml from the example."""
    target = Path(DEFAULT_CONFIG_NAME)
    if target.exists() and not force:
        console.print(f"{target} already exists (use --force to overwrite)")
        raise typer.Exit(code=1)
    shutil.copyfile(EXAMPLE_CONFIG, target)
    console.print(f"Wrote {target}. Fill in the sender and hosting sections, then run `doctor`.")


@app.command()
def doctor(
    ctx: typer.Context,
    probe: Annotated[
        bool, typer.Option("--probe", help="Make one tiny real reasoning call")
    ] = False,
) -> None:
    """Check tools, sign-ins and configuration."""
    colours = {"ok": "green", "warn": "yellow", "fail": "red"}
    with open_app(ctx) as loaded:
        checks = run_checks(loaded, probe=probe)
    table = Table("check", "status", "detail")
    for check in checks:
        table.add_row(check.name, f"[{colours[check.status]}]{check.status}[/]", check.detail)
    console.print(table)
    if any(check.status == "fail" for check in checks):
        raise typer.Exit(code=1)


# ---------------------------------------------------------------- discover


@app.command()
def discover(
    ctx: typer.Context,
    source: Annotated[str, typer.Argument(help=f"One of: {', '.join(source_names())}, maps")],
    location: Annotated[
        list[str] | None, typer.Option("--location", "-l", help="City or area (repeatable)")
    ] = None,
    region: Annotated[
        str | None, typer.Option("--region", "-r", help=f"Preset: {', '.join(sorted(REGIONS))}")
    ] = None,
    types: Annotated[
        list[str] | None,
        typer.Option("--type", "-t", help="villa, apartment, resort ... (repeatable)"),
    ] = None,
    keywords: Annotated[str | None, typer.Option("--keywords", "-k")] = None,
    limit: Annotated[int, typer.Option("--limit", "-n", help="Listings per location")] = 40,
    min_price: Annotated[float | None, typer.Option("--min-price", help="Per night, USD")] = None,
    min_stars: Annotated[float | None, typer.Option("--min-stars")] = None,
) -> None:
    """Find properties on an OTA or Google Maps and store them as leads."""
    with open_app(ctx) as loaded:
        locations = list(location or [])
        if region:
            locations += region_locations(region)
        if not locations:
            raise ConfigError("give --location or --region")
        table = Table("location", "found", "new", "filtered out")
        with BrowserSession(loaded.cfg) as session:
            for place in locations:
                query = SearchQuery(
                    location=place,
                    property_types=cast(list[PropertyType], list(types or [])),
                    keywords=keywords,
                    limit=limit,
                    min_price=min_price,
                    min_stars=min_stars,
                )
                try:
                    report = pipeline.discover(loaded, source, query, session)
                except StayLensError as exc:
                    table.add_row(place, "-", "-", f"[red]{escape(str(exc))}[/]")
                    continue
                table.add_row(place, str(report.found), str(report.new), str(report.filtered_out))
        console.print(table)


@app.command()
def add(
    ctx: typer.Context,
    urls: Annotated[
        list[str] | None,
        typer.Argument(help="Airbnb room addresses (airbnb.<domain>/rooms/<id>)"),
    ] = None,
    photos: Annotated[
        list[Path] | None,
        typer.Option(
            "--photos", help="Photo files or folders of a property, instead of an address"
        ),
    ] = None,
    name: Annotated[
        str | None, typer.Option("--name", help="Property name (with --photos)")
    ] = None,
    location: Annotated[
        str | None, typer.Option("--location", help="Where it is, e.g. 'Dago, Bandung'")
    ] = None,
    kind: Annotated[
        str | None, typer.Option("--type", help="villa, apartment, house ... (with --photos)")
    ] = None,
    prompt: Annotated[
        str | None, typer.Option("--prompt", help="About the property, in your own words")
    ] = None,
    layout: Annotated[Path | None, typer.Option("--layout", help="Floor plan image")] = None,
    layout_note: Annotated[
        str | None, typer.Option("--layout-note", help="The layout in words")
    ] = None,
    notes: Annotated[
        list[str] | None,
        typer.Option(
            "--note",
            help="NUMBER=text or FILE=text: what lies around the camera of one photo (repeatable)",
        ),
    ] = None,
    brief_file: Annotated[
        Path | None, typer.Option("--brief", help="Address or photos and their context, as YAML")
    ] = None,
) -> None:
    """Store a property as a lead: by its Airbnb address or as photos from disk. --prompt,
    --note, --layout or --brief tell the film and the 360 spheres what the photos cannot."""
    with open_app(ctx) as loaded:
        given = read_brief_file(brief_file) if brief_file is not None else BriefInput()
        files = photo_files(photos) if photos else given.files
        addresses = list(urls or ([given.url] if given.url else []))
        if files and addresses:
            raise ConfigError("give an address or photos, not both")
        if not files and not addresses:
            raise ConfigError("give an Airbnb room address, --photos or --brief")
        brief = given.brief.model_copy(
            update={
                "prompt": prompt or given.brief.prompt,
                "layout_note": layout_note or given.brief.layout_note,
                "notes": [*given.brief.notes, *(note_from_option(n, files) for n in notes or [])],
            }
        )
        floor_plan = layout or given.layout
        has_context = bool(brief.prompt or brief.layout_note or brief.notes or floor_plan)
        if len(addresses) > 1 and has_context:
            raise ConfigError(
                "context (--prompt, --note, --layout, --brief) goes with one property"
            )
        if kind is not None and kind not in get_args(PropertyType):
            raise ConfigError(f"--type must be one of {', '.join(get_args(PropertyType))}")
        table = Table("lead", "name", "type", "place", "tier", "photos")

        def show(lead: LeadRecord) -> None:
            found = lead.listing
            table.add_row(
                lead.lead_id,
                escape(found.name[:42]),
                found.property_type or "-",
                escape(", ".join(p for p in (found.city, found.country_code) if p)[:28]) or "-",
                lead.score.tier if lead.score else "-",
                str(len(found.photos)),
            )

        added: list[LeadRecord] = []
        failed = False
        if files:
            title = name or given.name
            if not title:
                raise ConfigError("photos from disk need --name")
            given_listing = manual_listing(
                title,
                files,
                location or given.location,
                cast(PropertyType | None, kind) or given.property_type,
            )
            added.append(pipeline.add_photos(loaded, given_listing))
        else:
            listings = []
            for url in addresses:
                listing = listing_for_url(url)
                if listing is None:
                    raise ConfigError(
                        f"{url} is not an Airbnb room address. Agoda and Booking addresses do "
                        "not carry the property id; find those properties with `discover`"
                    )
                listings.append(listing)
            with BrowserSession(loaded.cfg) as session:
                for listing in listings:
                    try:
                        added.append(pipeline.add_listing(loaded, listing, session))
                    except StayLensError as exc:
                        failed = True
                        table.add_row(
                            listing.lead_id, f"[red]{escape(str(exc))}[/]", "", "", "", ""
                        )
        for lead in added:
            show(lead)
        console.print(table)
        if has_context and len(added) == 1:
            kept = pipeline.attach_brief(loaded, added[0], brief, floor_plan)
            plan = f", floor plan {kept.layout}" if kept.layout else ""
            console.print(
                f"brief kept: {len(kept.notes)} photo notes{plan}"
                + (", the film and tour follow your order" if kept.follow_order else ""),
                highlight=False,
            )
        if failed:
            raise typer.Exit(code=1)


# ---------------------------------------------------------------- leads


@leads_app.command("list")
def leads_list(
    ctx: typer.Context,
    stage: Annotated[str | None, typer.Option("--stage")] = None,
    tier: Annotated[str | None, typer.Option("--tier", help="This tier or better (A-D)")] = None,
    source: Annotated[str | None, typer.Option("--source")] = None,
    country: Annotated[str | None, typer.Option("--country")] = None,
    limit: Annotated[int, typer.Option("--limit", "-n")] = 50,
) -> None:
    """Leads, best first."""
    with open_app(ctx) as loaded:
        rows = loaded.db.list_leads(
            source=source, stage=stage, tier_at_least=tier, country_code=country, limit=limit
        )
        table = Table("lead", "name", "type", "place", "tier", "score", "stage", "photos")
        for lead in rows:
            listing = lead.listing
            table.add_row(
                lead.lead_id,
                escape(listing.name[:42]),
                listing.property_type or "-",
                escape(", ".join(p for p in (listing.city, listing.country_code) if p)[:28]) or "-",
                lead.score.tier if lead.score else "-",
                f"{lead.score.score:g}" if lead.score else "-",
                lead.stage,
                str(len(listing.photos)),
            )
        console.print(table)


@leads_app.command("photos")
def leads_photos(ctx: typer.Context, lead_id: str) -> None:
    """The lead's photos with their numbers (for --note NUMBER=...) and a contact sheet."""
    from staylens.video.photos import contact_sheet, prepare_photos

    with open_app(ctx) as loaded:
        lead = loaded.db.get_lead(lead_id)
        if lead is None:
            raise ConfigError(f"unknown lead {lead_id!r}")
        lead_dir = loaded.workspace.lead_dir(lead.lead_id)
        photos = prepare_photos(lead.listing, lead_dir, loaded.http, loaded.cfg)
        table = Table("number", "size", "room", "caption")
        for photo in photos:
            table.add_row(
                str(photo.index),
                f"{photo.width}x{photo.height}",
                photo.room or "-",
                escape((photo.caption or "")[:50]) or "-",
            )
        console.print(table)
        sheet = contact_sheet(photos, lead_dir, loaded.cfg)
        console.print(f"contact sheet: {sheet}", markup=False, highlight=False, soft_wrap=True)


@leads_app.command("show")
def leads_show(ctx: typer.Context, lead_id: str) -> None:
    """Everything known about one lead."""
    with open_app(ctx) as loaded:
        lead = loaded.db.get_lead(lead_id)
        if lead is None:
            raise ConfigError(f"unknown lead {lead_id!r}")
        listing = lead.listing.model_dump(mode="json", exclude={"photos", "description"})
        console.print_json(json.dumps({**listing, "photo_count": len(lead.listing.photos)}))
        console.print(f"stage [bold]{lead.stage}[/], consent {lead.consent}")
        if lead.score:
            console.print(f"tier [bold]{lead.score.tier}[/] ({lead.score.score:g})")
            for reason in lead.score.reasons:
                console.print(f"  {escape(reason)}", highlight=False)
        for contact in loaded.db.contacts_for(lead_id):
            console.print(f"contact {contact.email} ({contact.kind}, score {contact.score})")
        preview = loaded.db.get_preview(lead_id)
        if preview:
            state = "live" if preview.published_at else "staged"
            console.print(f"preview {preview.url} ({state}, until {preview.expires_at:%Y-%m-%d})")
        for message in loaded.db.list_messages(lead_id=lead_id):
            console.print(f"message #{message.id} {message.channel} {message.status}")
        for kind, data, at in loaded.db.events_for(lead_id):
            console.print(f"[dim]{at[:16]} {kind} {json.dumps(data)[:120]}[/]", highlight=False)


# ---------------------------------------------------------------- enrich / media / publish


@app.command()
def enrich(
    ctx: typer.Context,
    lead_ids: LeadArgs = None,
    limit: LimitOpt = 20,
    no_browser: Annotated[
        bool, typer.Option("--no-browser", help="Skip detail pages and the Maps lookup")
    ] = False,
) -> None:
    """Read detail pages, find each property's own website and its contact address."""
    with open_app(ctx) as loaded:
        selected = _leads(loaded, lead_ids, stages=("new", "detailed"), min_tier=None, limit=limit)
        table = Table("lead", "website", "contacts", "tier", "note")

        def run(session: BrowserSession | None) -> None:
            for lead in selected:
                try:
                    outcome = pipeline.enrich_lead(loaded, lead, session)
                except StayLensError as exc:
                    table.add_row(lead.lead_id, "-", "-", "-", f"[red]{escape(str(exc))}[/]")
                    continue
                fresh = loaded.db.get_lead(lead.lead_id)
                tier = fresh.score.tier if fresh and fresh.score else "-"
                table.add_row(
                    lead.lead_id,
                    outcome.website or "-",
                    str(outcome.contacts),
                    tier,
                    escape(outcome.note[:70]),
                )

        if no_browser:
            run(None)
        else:
            with BrowserSession(loaded.cfg) as session:
                run(session)
        console.print(table)


@app.command()
def media(
    ctx: typer.Context,
    lead_ids: LeadArgs = None,
    limit: LimitOpt = 5,
    include_no_contact: Annotated[
        bool,
        typer.Option("--include-no-contact", help="Also leads without an email (manual channels)"),
    ] = False,
) -> None:
    """Download photos, plan the storyboard, make the 360 spheres (panorama.enabled), render
    the teaser films and build the preview tour."""
    with open_app(ctx) as loaded:
        stages: tuple[LeadStage, ...] = (
            ("contactable", "no_contact") if include_no_contact else ("contactable",)
        )
        selected = _leads(
            loaded, lead_ids, stages=stages, min_tier=loaded.cfg.outreach.min_tier, limit=limit
        )
        table = Table("lead", "photos", "storyboard", "360 spheres", "films", "tour scenes")
        for lead in selected:
            started = time.perf_counter()
            try:
                outcome = pipeline.build_media(loaded, lead)
            except QuotaExceededError:
                raise
            except StayLensError as exc:
                table.add_row(lead.lead_id, "-", "-", "-", f"[red]{escape(str(exc))}[/]", "-")
                continue
            table.add_row(
                lead.lead_id,
                str(outcome.photos),
                outcome.storyboard,
                str(outcome.spheres),
                f"{len(outcome.videos)} in {time.perf_counter() - started:.0f}s",
                str(outcome.tour_scenes),
            )
        console.print(table)


@app.command()
def film(
    ctx: typer.Context,
    lead_ids: Annotated[list[str], typer.Argument(help="Leads whose owner bought the film")],
    title: Annotated[
        str | None,
        typer.Option(
            "--title", help="Name on the opening and end cards (default: the storyboard's)"
        ),
    ] = None,
) -> None:
    """Render the finished film for a sale: up to video.full_shots shots, no preview mark,
    landscape and portrait. Preview pages never show it; deliver the files to the owner."""
    with open_app(ctx) as loaded:
        failed = False
        for lead in _leads(loaded, lead_ids, stages=(), min_tier=None, limit=None):
            started = time.perf_counter()
            try:
                films = pipeline.render_film(loaded, lead, title=title)
            except QuotaExceededError:
                raise
            except StayLensError as exc:
                failed = True
                console.print(f"[red]{lead.lead_id}[/]: {escape(str(exc))}", highlight=False)
                continue
            lead_dir = loaded.workspace.lead_dir(lead.lead_id)
            console.print(
                f"[bold]{lead.lead_id}[/] rendered in {time.perf_counter() - started:.0f} s",
                highlight=False,
            )
            for video in films:
                path = lead_dir / video.path
                console.print(
                    f"  {video.aspect:5} {video.duration_s:4.0f} s "
                    f"{path.stat().st_size / 1_000_000:5.1f} MB  {path}",
                    markup=False,
                    highlight=False,
                    soft_wrap=True,
                )
        if failed:
            raise typer.Exit(code=1)


@app.command()
def publish(
    ctx: typer.Context,
    lead_ids: LeadArgs = None,
    limit: LimitOpt = 20,
    no_deploy: Annotated[
        bool, typer.Option("--no-deploy", help="Stage the pages without deploying")
    ] = False,
) -> None:
    """Build preview pages and deploy them to the edge."""
    with open_app(ctx) as loaded:
        selected = _leads(loaded, lead_ids, stages=("media_ready",), min_tier=None, limit=limit)
        report = pipeline.publish(loaded, selected, deploy=not no_deploy)
        for lead_id in report.published:
            preview = loaded.db.get_preview(lead_id)
            console.print(f"[green]live[/] {lead_id} {preview.url if preview else ''}")
        for lead_id, reason in report.failed.items():
            console.print(f"[red]failed[/] {lead_id}: {escape(reason)}", highlight=False)
        if report.expired_removed:
            console.print(f"removed {report.expired_removed} expired previews")
        if no_deploy:
            console.print("Staged only. Run `edge deploy` to put the pages online.")


# ---------------------------------------------------------------- outreach


@outreach_app.command("draft")
def outreach_draft(ctx: typer.Context, lead_ids: LeadArgs = None, limit: LimitOpt = 20) -> None:
    """Write one message per published lead and leave it for review."""
    with open_app(ctx) as loaded:
        selected = _leads(loaded, lead_ids, stages=("published",), min_tier=None, limit=limit)
        for lead_id, result in pipeline.draft(loaded, selected).items():
            console.print(f"{lead_id}: {escape(result)}", highlight=False)
        console.print("Review with `report` or `outreach list`, then `outreach approve <id>`.")


@outreach_app.command("list")
def outreach_list(
    ctx: typer.Context,
    status: Annotated[str | None, typer.Option("--status")] = None,
) -> None:
    """Messages and their state."""
    with open_app(ctx) as loaded:
        table = Table("id", "lead", "channel", "to", "status", "subject / first line")
        for message in loaded.db.list_messages(status=cast(MessageStatus | None, status)):
            headline = message.subject or message.body_text.strip().splitlines()[0]
            table.add_row(
                str(message.id),
                message.lead_id,
                message.channel,
                message.to_address or "-",
                message.status,
                escape(headline[:60]),
            )
        console.print(table)


@outreach_app.command("show")
def outreach_show(ctx: typer.Context, message_id: int) -> None:
    """One message in full, with the compliance decision behind it."""
    with open_app(ctx) as loaded:
        message = loaded.db.get_message(message_id)
        if message is None:
            raise ConfigError(f"no message #{message_id}")
        console.print(
            f"#{message.id} {message.channel} [bold]{message.status}[/] lead {message.lead_id}"
        )
        if message.compliance:
            decision = message.compliance
            console.print(
                f"{decision.market_code} {decision.level}: {decision.reason}", highlight=False
            )
        if message.to_address:
            console.print(f"To: {message.to_address}")
        if message.subject:
            console.print(f"Subject: {message.subject}", highlight=False)
        console.print(message.body_text, markup=False, highlight=False)


def _set_status(ctx: typer.Context, ids: list[int], status: MessageStatus) -> None:
    with open_app(ctx) as loaded:
        for message_id in ids:
            message = loaded.db.get_message(message_id)
            if message is None:
                raise ConfigError(f"no message #{message_id}")
            if message.status not in ("draft", "approved", "skipped"):
                raise ConfigError(f"message #{message_id} is already {message.status}")
            fields: dict[str, object] = {"status": status}
            if status == "approved":
                fields["approved_at"] = utcnow()
            loaded.db.update_message(message_id, **fields)
            loaded.db.add_event(message.lead_id, f"message_{status}", {"id": message_id})
            console.print(f"#{message_id} {status}")


@outreach_app.command("approve")
def outreach_approve(ctx: typer.Context, ids: list[int]) -> None:
    """Approve drafts you have read. Only approved messages are sent."""
    _set_status(ctx, ids, "approved")


@outreach_app.command("reject")
def outreach_reject(ctx: typer.Context, ids: list[int]) -> None:
    """Drop drafts; the lead gets no message."""
    _set_status(ctx, ids, "skipped")


@outreach_app.command("edit")
def outreach_edit(
    ctx: typer.Context,
    message_id: int,
    subject: Annotated[str | None, typer.Option("--subject")] = None,
    body_file: Annotated[
        Path | None, typer.Option("--body-file", help="Plain text file with the new body")
    ] = None,
) -> None:
    """Change a draft's subject or body. An edited message goes back to draft."""
    with open_app(ctx) as loaded:
        message = loaded.db.get_message(message_id)
        if message is None:
            raise ConfigError(f"no message #{message_id}")
        if message.status not in ("draft", "approved"):
            raise ConfigError(f"message #{message_id} is already {message.status}")
        fields: dict[str, object] = {"status": "draft", "approved_at": None}
        if subject is not None:
            fields["subject"] = subject.strip()
        if body_file is not None:
            body = body_file.read_text(encoding="utf-8").strip()
            if message.channel == "email":
                address = loaded.cfg.sender.postal_address.strip()
                if "unsubscribe" not in body.lower() or (address and address not in body):
                    raise ConfigError(
                        "the edited body must keep the footer: the postal address and the "
                        "unsubscribe instruction"
                    )
            fields["body_text"] = body
            fields["body_html"] = None
        loaded.db.update_message(message_id, **fields)
        console.print(f"#{message_id} updated; approve it again when it reads right")


@outreach_app.command("send")
def outreach_send(
    ctx: typer.Context,
    limit: Annotated[int | None, typer.Option("--limit", "-n")] = None,
) -> None:
    """Send approved emails within the daily cap, the send window and every other guard."""
    from staylens.outreach.mailers import build_mailer
    from staylens.outreach.send import send_approved

    with open_app(ctx) as loaded:
        mailer = build_mailer(loaded.cfg, loaded.workspace)
        report = send_approved(
            loaded.db,
            loaded.cfg,
            mailer,
            limit=limit,
            now=utcnow,
            sleep=time.sleep,
            url_ok=pipeline.url_ok,
        )
        console.print(f"provider [bold]{mailer.name}[/]: {len(report.sent)} sent")
        for message_id, reason in report.skipped.items():
            console.print(f"  #{message_id} not sent: {escape(reason)}", highlight=False)
        if report.stopped_reason:
            console.print(f"stopped: {escape(report.stopped_reason)}", highlight=False)


@outreach_app.command("assist")
def outreach_assist(ctx: typer.Context) -> None:
    """Walk through approved listing-inbox and contact-form messages; you press send."""
    from staylens.outreach.assist import assist_session

    with open_app(ctx) as loaded:
        done = assist_session(loaded.db, loaded.cfg, loaded.workspace, ask=typer.prompt)
        console.print(f"{done} messages handled")


@outreach_app.command("mark")
def outreach_mark(
    ctx: typer.Context,
    lead_id: str,
    outcome: Annotated[str, typer.Argument(help="replied | won | lost")],
) -> None:
    """Record what happened after a message (replies arrive in your own inbox)."""
    if outcome not in ("replied", "won", "lost"):
        raise typer.BadParameter("outcome must be replied, won or lost")
    with open_app(ctx) as loaded:
        if loaded.db.get_lead(lead_id) is None:
            raise ConfigError(f"unknown lead {lead_id!r}")
        loaded.db.set_stage(lead_id, cast(Literal["replied", "won", "lost"], outcome))
        loaded.db.add_event(lead_id, f"marked_{outcome}", {})
        console.print(f"{lead_id} -> {outcome}")


@outreach_app.command("consent")
def outreach_consent(
    ctx: typer.Context,
    lead_id: str,
    state: Annotated[str, typer.Argument(help="granted | declined | unknown")],
) -> None:
    """Record that an owner agreed (or refused) to hear from you by email."""
    if state not in ("granted", "declined", "unknown"):
        raise typer.BadParameter("state must be granted, declined or unknown")
    with open_app(ctx) as loaded:
        if loaded.db.get_lead(lead_id) is None:
            raise ConfigError(f"unknown lead {lead_id!r}")
        loaded.db.set_consent(lead_id, cast(Literal["granted", "declined", "unknown"], state))
        loaded.db.add_event(lead_id, f"consent_{state}", {})
        console.print(f"{lead_id}: consent {state}")


@outreach_app.command("optout")
def outreach_optout(
    ctx: typer.Context,
    address: Annotated[str, typer.Argument(help="Email address, or @domain for a whole domain")],
    remove_preview: Annotated[
        bool, typer.Option("--remove-preview/--keep-preview", help="Delete their preview page")
    ] = True,
    deploy: Annotated[
        bool, typer.Option("--deploy/--no-deploy", help="Take the removed pages offline now")
    ] = True,
) -> None:
    """Someone asked not to be contacted: suppress them and take their preview down."""
    from staylens.outreach.send import record_opt_out

    with open_app(ctx) as loaded:
        record_opt_out(loaded.db, address)
        removed = 0
        if remove_preview:
            edge = pipeline.edge_host(loaded)
            for lead in loaded.db.list_leads(stage="opted_out"):
                preview = loaded.db.get_preview(lead.lead_id)
                if preview is not None:
                    pipeline.remove_preview(loaded, edge, preview)
                    removed += 1
        console.print(
            f"{address} suppressed; {removed} preview pages removed from the deploy folder"
        )
        if removed and deploy:
            pipeline.deploy_edge(loaded, pipeline.edge_host(loaded))
            console.print("Deployed. The pages now answer 404.")
        elif removed:
            console.print("Run `edge deploy` now so the pages go offline.")


# ---------------------------------------------------------------- suppressions


@suppress_app.command("add")
def suppress_add(
    ctx: typer.Context,
    address: str,
    reason: Annotated[str, typer.Option("--reason")] = "manual",
) -> None:
    """Never contact an address (or @domain)."""
    with open_app(ctx) as loaded:
        loaded.db.suppress(address, reason)
        console.print(f"{address.lower()} suppressed")


@suppress_app.command("remove")
def suppress_remove(ctx: typer.Context, address: str) -> None:
    """Take an address off the list (only when it was added by mistake)."""
    with open_app(ctx) as loaded:
        console.print("removed" if loaded.db.unsuppress(address) else "not on the list")


@suppress_app.command("list")
def suppress_list(ctx: typer.Context) -> None:
    with open_app(ctx) as loaded:
        table = Table("address", "reason", "since")
        for address, reason, since in loaded.db.list_suppressions():
            table.add_row(address, reason, since[:16])
        console.print(table)


# ---------------------------------------------------------------- tours


def _booking_address(listing: Listing) -> str | None:
    """Where the booking button points by default: the property's site or the listing, when
    that is a web address (photos from disk have none)."""
    own = listing.website or listing.url
    return own if own.startswith(("https://", "http://")) else None


def _print_tour(loaded: App, tour_id: str) -> None:
    tour = loaded.db.get_tour(tour_id)
    if tour is None:
        raise ConfigError(f"unknown tour {tour_id!r}")
    colour = {"live": "green", "failed": "red", "offline": "dim"}.get(tour.status, "yellow")
    console.print(f"[bold]{tour.slug}[/] [{colour}]{tour.status}[/] id {tour.tour_id}")
    if tour.hostname:
        console.print(f"  https://{tour.hostname}/")
    if tour.repo:
        console.print(f"  https://github.com/{tour.repo}")
    if tour.error:
        console.print(f"  [red]{escape(tour.error)}[/]", highlight=False)
    steps = loaded.db.steps_for(tour.tour_id)
    for key in STEPS:
        step = steps.get(key)
        if step is None:
            console.print(f"  {key:9} pending", highlight=False)
            continue
        note = f" ({escape(step.error)})" if step.error else ""
        console.print(f"  {key:9} {step.status} x{step.attempts}{note}", highlight=False)


@tours_app.command("order")
def tours_order(
    ctx: typer.Context,
    lead: Annotated[
        str | None, typer.Option("--lead", help="Build the tour from this lead")
    ] = None,
    config_file: Annotated[
        Path | None, typer.Option("--config-file", "-f", help="Order form (YAML or JSON)")
    ] = None,
    media_dir: Annotated[
        Path | None, typer.Option("--media", help="Folder the order's image paths refer to")
    ] = None,
    slug: Annotated[str | None, typer.Option("--slug", help="<slug>.<base domain>")] = None,
    title: Annotated[
        str | None,
        typer.Option("--title", help="Property name on the tour (default: the listing's name)"),
    ] = None,
    owner_name: Annotated[str | None, typer.Option("--owner-name")] = None,
    owner_email: Annotated[str | None, typer.Option("--owner-email")] = None,
    booking_url: Annotated[str | None, typer.Option("--booking-url")] = None,
    whatsapp: Annotated[str | None, typer.Option("--whatsapp")] = None,
    go: Annotated[bool, typer.Option("--provision/--queue", help="Provision right away")] = True,
    replace: Annotated[
        bool,
        typer.Option(
            "--replace",
            help="The slug already has a tour: rebuild that tour from this order. Same address "
            "and repository; the current version stays online until the new one is deployed",
        ),
    ] = False,
) -> None:
    """Record a purchased tour, from a lead's photos or from an order form, and provision it."""
    with open_app(ctx) as loaded:
        if (lead is None) == (config_file is None):
            raise ConfigError("give exactly one of --lead or --config-file")
        if config_file is not None:
            data = load_yaml(config_file.read_text(encoding="utf-8"))
            try:
                order = TourConfig.model_validate(data)
            except ValueError as exc:
                raise ConfigError(f"invalid order form {config_file}: {exc}") from exc
            tour = pipeline.order_from_config(
                loaded, order, media_dir or config_file.parent, replace=replace
            )
        else:
            record = loaded.db.get_lead(lead or "")
            if record is None:
                raise ConfigError(f"unknown lead {lead!r}")
            owner = None
            if owner_email:
                owner = TourOwner(name=owner_name or record.listing.name, email=owner_email)
            contact = None
            if booking_url or whatsapp or owner_email:
                contact = TourContact(
                    booking_url=booking_url or _booking_address(record.listing),
                    whatsapp=whatsapp,
                    email=owner_email,
                )
            tour = pipeline.order_from_lead(
                loaded,
                record,
                slug=slug,
                owner=owner,
                contact=contact,
                title=title,
                replace=replace,
            )
        verb = "rebuild of" if tour.live_at is not None else "order"
        console.print(f"{verb} {tour.tour_id} queued for [bold]{tour.slug}[/]")
        if go:
            _provision(loaded, tour.tour_id, notify=True)


def _provision(loaded: App, tour_id: str, *, notify: bool) -> None:
    from staylens.outreach.mailers import build_mailer

    mailer = build_mailer(loaded.cfg, loaded.workspace) if notify else None
    tour = pipeline.provision(loaded, tour_id, mailer=mailer)
    _print_tour(loaded, tour.tour_id)
    if tour.status != "live":
        raise typer.Exit(code=1)


@tours_app.command("provision")
def tours_provision(
    ctx: typer.Context,
    tour: Annotated[str, typer.Argument(help="Tour id or slug")],
    notify: Annotated[bool, typer.Option("--notify/--no-notify")] = True,
) -> None:
    """Run or resume a tour's provisioning steps."""
    with open_app(ctx) as loaded:
        record = loaded.db.get_tour(tour)
        if record is None:
            raise ConfigError(f"unknown tour {tour!r}")
        _provision(loaded, record.tour_id, notify=notify)


@tours_app.command("list")
def tours_list(ctx: typer.Context) -> None:
    with open_app(ctx) as loaded:
        table = Table("slug", "status", "host", "repository", "live since")
        for tour in loaded.db.list_tours():
            table.add_row(
                tour.slug,
                tour.status,
                tour.hostname or "-",
                tour.repo or "-",
                f"{tour.live_at:%Y-%m-%d %H:%M}" if tour.live_at else "-",
            )
        console.print(table)


@tours_app.command("status")
def tours_status(ctx: typer.Context, tour: str) -> None:
    """One tour with the state of every provisioning step."""
    with open_app(ctx) as loaded:
        _print_tour(loaded, tour)


def _gone(loaded: App, hostname: str | None) -> str:
    """What happens to a tour's address once a deploy no longer serves it."""
    if loaded.cfg.hosting.mode == "custom_domain":
        return f"Its Custom Domain was detached, so {hostname or 'its address'} no longer resolves."
    return f"https://{hostname}/ answers 404."


@tours_app.command("offline")
def tours_offline(
    ctx: typer.Context,
    tour: Annotated[str, typer.Argument(help="Tour id or slug")],
) -> None:
    """Take a tour off the web and keep it: the order, the build and the repository stay.
    `tours provision` puts it back as it was, `tours order ... --replace` rebuilds it first."""
    from staylens.provision.runner import take_offline

    with open_app(ctx) as loaded:
        record = loaded.db.get_tour(tour)
        if record is None:
            raise ConfigError(f"unknown tour {tour!r}")
        if record.status == "offline":
            console.print(f"{record.slug} is already offline")
            return
        take_offline(loaded.db, record.tour_id, pipeline.edge_host(loaded))
        loaded.db.add_event(record.lead_id, "tour_offline", {"slug": record.slug})
        console.print(
            f"{record.slug} is offline. {_gone(loaded, record.hostname)} Back online as it "
            f"was: `tours provision {record.slug}`; rebuilt: `tours order ... --replace`",
            highlight=False,
        )


@tours_app.command("remove")
def tours_remove(
    ctx: typer.Context,
    tour: Annotated[str, typer.Argument(help="Tour id or slug")],
    deploy: Annotated[bool, typer.Option("--deploy/--no-deploy")] = True,
) -> None:
    """Take a tour offline. Its repository and its files under workspace/tours are kept."""
    with open_app(ctx) as loaded:
        record = loaded.db.get_tour(tour)
        if record is None:
            raise ConfigError(f"unknown tour {tour!r}")
        edge = pipeline.edge_host(loaded)
        edge.remove_site(record.slug)
        loaded.db.delete_tour(record.tour_id)
        loaded.db.add_event(record.lead_id, "tour_removed", {"slug": record.slug})
        console.print(f"{record.slug} removed from the deploy folder; the slug is free again")
        if deploy:
            pipeline.deploy_edge(loaded, edge)
            console.print(f"Deployed. {_gone(loaded, record.hostname)}", highlight=False)
        else:
            console.print("Run `edge deploy` to take it offline.")
        if record.repo:
            console.print(
                f"Repository kept: https://github.com/{record.repo}. It belongs to the removed "
                "tour, so a new tour under this slug needs it renamed or removed first; to "
                "update a tour, order it again with --replace instead of removing it",
                highlight=False,
            )


@tours_app.command("form")
def tours_form(
    ctx: typer.Context,
    port: Annotated[int, typer.Option("--port")] = 8765,
    open_browser: Annotated[bool, typer.Option("--open/--no-open")] = True,
) -> None:
    """Open the local order form: fill it in, submit, and the tour is built and hosted."""
    from staylens.orderform import serve

    with open_app(ctx) as loaded:
        serve(loaded, port=port, open_browser=open_browser)


# ---------------------------------------------------------------- edge


@edge_app.command("deploy")
def edge_deploy(ctx: typer.Context) -> None:
    """Deploy everything staged: previews and live tours."""
    with open_app(ctx) as loaded:
        edge = pipeline.edge_host(loaded)
        console.print(pipeline.deploy_edge(loaded, edge), markup=False, highlight=False)
        pending = [p for p in loaded.db.list_previews() if p.published_at is None]
        live = pipeline.confirm_previews(loaded, pending)
        for preview in pending:
            if preview.lead_id in live:
                console.print(f"[green]live[/] {preview.url}")
            else:
                console.print(f"[yellow]not answering yet[/] {preview.url}")


@edge_app.command("login")
def edge_login(ctx: typer.Context) -> None:
    """Sign in to the Cloudflare account that owns hosting.base_domain (opens the browser)."""
    with open_app(ctx) as loaded:
        edge = pipeline.edge_host(loaded)
        edge.prepare(pipeline.live_tour_hosts(loaded), loaded.db.list_previews())
        if edge.auth_mode() == "project":
            console.print(
                "This sign-in is kept for StayLens only; the machine-wide wrangler login of "
                "your other projects is not touched.",
                highlight=False,
            )
        identity = edge.login()
        if not identity.signed_in:
            raise ConfigError(f"the sign-in did not complete: {identity.detail}")
        console.print(f"Signed in as [bold]{identity.email}[/]", highlight=False)
        zone = edge.resolve_zone()
        console.print(
            f"[green]ok[/] zone {zone.name} is in account {zone.account_name or zone.account_id}; "
            "deploys go there",
            highlight=False,
        )


@edge_app.command("status")
def edge_status(ctx: typer.Context) -> None:
    """What is staged and where it is served."""
    with open_app(ctx) as loaded:
        hosting = loaded.cfg.hosting
        edge = pipeline.edge_host(loaded)
        console.print(f"worker [bold]{hosting.worker_name}[/], mode {hosting.mode}")
        console.print(f"tours at <slug>.{hosting.base_domain or '?'}")
        console.print(f"previews at {hosting.previews_host or '?'}")
        console.print(f"{edge.file_count()} of {hosting.max_files} asset files staged")
        soon = utcnow() + timedelta(days=3)
        for preview in loaded.db.list_previews():
            state = "live" if preview.published_at else "staged"
            warn = " [yellow](expires within 3 days)[/]" if preview.expires_at < soon else ""
            console.print(f"  preview {preview.url} {state}{warn}")
        for host in pipeline.live_tour_hosts(loaded):
            console.print(f"  tour https://{host}/")


# ---------------------------------------------------------------- report / run


@app.command()
def report(ctx: typer.Context) -> None:
    """Write review.html: leads, films, drafts and the commands to act on them."""
    from staylens.report import write_report

    with open_app(ctx) as loaded:
        console.print(f"Wrote {write_report(loaded)}")


@app.command()
def run(
    ctx: typer.Context,
    source: Annotated[str, typer.Argument(help=f"One of: {', '.join(source_names())}, maps")],
    location: Annotated[str, typer.Option("--location", "-l")],
    types: Annotated[list[str] | None, typer.Option("--type", "-t")] = None,
    keywords: Annotated[str | None, typer.Option("--keywords", "-k")] = None,
    limit: Annotated[int, typer.Option("--limit", "-n", help="Listings to discover")] = 30,
    enrich_top: Annotated[int, typer.Option("--enrich", help="Leads to enrich")] = 10,
    media_top: Annotated[int, typer.Option("--media", help="Leads to build media for")] = 3,
    deploy: Annotated[bool, typer.Option("--deploy/--no-deploy")] = True,
) -> None:
    """Discover, enrich, build media, publish previews and draft messages. Sends nothing."""
    from staylens.report import write_report

    with open_app(ctx) as loaded:
        query = SearchQuery(
            location=location,
            property_types=cast(list[PropertyType], list(types or [])),
            keywords=keywords,
            limit=limit,
        )
        with BrowserSession(loaded.cfg) as session:
            found = pipeline.discover(loaded, source, query, session)
            console.print(f"discover: {found.found} found, {found.new} new")
            fresh = _leads(
                loaded, None, stages=("new", "detailed"), min_tier=None, limit=enrich_top
            )
            for lead in fresh:
                try:
                    outcome = pipeline.enrich_lead(loaded, lead, session)
                    console.print(
                        f"enrich {lead.lead_id}: {outcome.contacts} contacts "
                        f"{escape(outcome.note)}",
                        highlight=False,
                    )
                except StayLensError as exc:
                    console.print(
                        f"enrich {lead.lead_id}: [red]{escape(str(exc))}[/]", highlight=False
                    )
        ready = _leads(
            loaded,
            None,
            stages=("contactable",),
            min_tier=loaded.cfg.outreach.min_tier,
            limit=media_top,
        )
        built: list[LeadRecord] = []
        for lead in ready:
            try:
                made = pipeline.build_media(loaded, lead)
                console.print(
                    f"media {lead.lead_id}: {len(made.videos)} films, {made.tour_scenes} scenes"
                )
                built.append(lead)
            except QuotaExceededError:
                raise
            except StayLensError as exc:
                console.print(f"media {lead.lead_id}: [red]{escape(str(exc))}[/]", highlight=False)
        published = pipeline.publish(loaded, built, deploy=deploy)
        for lead_id, reason in published.failed.items():
            console.print(f"publish {lead_id}: [red]{escape(reason)}[/]", highlight=False)
        drafted = pipeline.draft(
            loaded, [lead for lead in built if lead.lead_id in published.published]
        )
        for lead_id, result in drafted.items():
            console.print(f"draft {lead_id}: {escape(result)}", highlight=False)
        console.print(f"Review everything in {write_report(loaded)}")
