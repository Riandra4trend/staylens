"""Pipeline: the steps that move a lead from discovered to drafted, and a purchased tour live.

Each step is a function over the registry that can be re-run at any time: a lead already past
a step is left alone, expensive work (downloads, renders, model calls) is cached by the module
that does it, and one lead failing never stops the others (the failure is returned in the
step's report). Nothing here sends a message: drafting ends with a draft for a person to review.
"""

from __future__ import annotations

import functools
import logging
import shutil
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

import httpx

from staylens.app import App
from staylens.brief import load_brief, merge_brief, save_brief, store_layout
from staylens.enrich.website import find_contacts, is_own_website
from staylens.errors import ConfigError, FetchError, StayLensError
from staylens.fetch.browser import BrowserSession
from staylens.outreach.send import draft_for_lead
from staylens.panorama import SceneContext
from staylens.panorama.context import property_context, scene_infos
from staylens.previews import build_preview, new_token, preview_url
from staylens.provision.edge import EdgeHost
from staylens.provision.github import GitHubHost
from staylens.provision.runner import ProvisionDeps, create_order, replace_order, run_tour
from staylens.provision.slugs import PublicDnsTransport, validate_slug
from staylens.reasoning.engine import ReasoningEngine
from staylens.schemas.brief import LeadBrief
from staylens.schemas.common import utcnow
from staylens.schemas.leads import (
    Contact,
    LeadRecord,
    LeadStage,
    Listing,
    PreviewRecord,
    SearchQuery,
)
from staylens.schemas.media import LocalPanorama, LocalPhoto, RenderedVideo, Shot, Storyboard
from staylens.schemas.outreach import Mailer
from staylens.schemas.tour import TourConfig, TourContact, TourOwner, TourRecord
from staylens.scoring import score_listing
from staylens.sources.base import PlaceFinder, SourceContext, get_source
from staylens.tour.build import build_site
from staylens.tour.draft import config_from_lead, default_slug
from staylens.video.photos import prepare_photos
from staylens.video.render import render_video, shots_in
from staylens.video.storyboard import build_storyboard

log = logging.getLogger(__name__)

TIER_ORDER = "ABCD"
CONFIRM_INTERVAL_S = 10.0

_STAGE_RANK: dict[LeadStage, int] = {
    "new": 0,
    "detailed": 1,
    "no_contact": 2,
    "contactable": 2,
    "media_ready": 3,
    "published": 4,
    "drafted": 5,
    "contacted": 6,
    "replied": 7,
    "won": 8,
    "lost": 9,
    "opted_out": 9,
}


def advance_stage(app: App, lead: LeadRecord, target: LeadStage) -> None:
    """Move a lead forward; never back from a later stage (re-running an early step is safe).
    The two enrichment outcomes (contactable / no_contact) may replace each other."""
    current, wanted = _STAGE_RANK[lead.stage], _STAGE_RANK[target]
    if wanted > current or (wanted == current == 2 and lead.stage != target):
        app.db.set_stage(lead.lead_id, target)


def tier_at_least(lead: LeadRecord, minimum: str) -> bool:
    return lead.score is not None and TIER_ORDER.index(lead.score.tier) <= TIER_ORDER.index(minimum)


def source_context(app: App, session: BrowserSession, source: str) -> SourceContext:
    return SourceContext(
        cfg=app.cfg, browser=session, http=app.http, raw_dir=app.workspace.raw_dir(source)
    )


def rescore(app: App, lead_id: str) -> LeadRecord:
    lead = app.db.get_lead(lead_id)
    if lead is None:
        raise ConfigError(f"unknown lead {lead_id!r}")
    score = score_listing(lead.listing, app.db.contacts_for(lead_id), app.cfg.scoring)
    app.db.set_score(lead_id, score)
    lead.score = score
    return lead


# ---------------------------------------------------------------- discover


@dataclass
class DiscoverReport:
    source: str
    location: str
    found: int = 0
    new: int = 0
    filtered_out: int = 0


def _matches(listing: Listing, query: SearchQuery) -> bool:
    """Post-filter on what the listing states. Unknown values pass: a filter must not drop a
    property just because the source did not say."""
    if (
        query.property_types
        and listing.property_type is not None
        and listing.property_type not in query.property_types
    ):
        return False
    if (
        query.min_price is not None
        and listing.price_per_night is not None
        and (listing.currency or "").upper() == query.currency.upper()
        and listing.price_per_night < query.min_price
    ):
        return False
    return not (
        query.min_stars is not None
        and listing.star_rating is not None
        and listing.star_rating < query.min_stars
    )


def discover(
    app: App, source_name: str, query: SearchQuery, session: BrowserSession
) -> DiscoverReport:
    source = get_source(source_name)
    report = DiscoverReport(source=source.name, location=query.location)
    listings = source.search(query, source_context(app, session, source.name))
    report.found = len(listings)
    for listing in listings:
        if not _matches(listing, query):
            report.filtered_out += 1
            continue
        if app.db.upsert_listing(listing):
            report.new += 1
        rescore(app, listing.lead_id)
    app.db.add_event(None, "discover", report.__dict__)
    return report


def add_listing(app: App, listing: Listing, session: BrowserSession) -> LeadRecord:
    """Read the detail page of one listing given by its address (``listing_for_url``) and
    store it as a lead. A lead already known is read again from its stored listing, so what
    its search found stays."""
    known = app.db.get_lead(listing.lead_id)
    source = get_source(listing.source)
    detailed = source.detail(
        known.listing if known else listing, source_context(app, session, source.name)
    )
    app.db.upsert_listing(detailed)
    advance_stage(app, rescore(app, detailed.lead_id), "detailed")
    app.db.add_event(detailed.lead_id, "added", {"url": detailed.url})
    lead = app.db.get_lead(detailed.lead_id)
    assert lead is not None
    return lead


def add_photos(app: App, listing: Listing) -> LeadRecord:
    """Store a property given as photos from disk (``brief.manual_listing``) as a lead. The
    photos are copied in by ``media``/``film`` like downloads; adding more photos to the same
    name later appends them."""
    known = app.db.get_lead(listing.lead_id)
    if known is not None:
        urls = {photo.url for photo in listing.photos}
        kept = [photo for photo in known.listing.photos if photo.url not in urls]
        listing = listing.model_copy(update={"photos": [*kept, *listing.photos]})
    app.db.upsert_listing(listing)
    advance_stage(app, rescore(app, listing.lead_id), "detailed")
    app.db.add_event(listing.lead_id, "added", {"photos": len(listing.photos)})
    lead = app.db.get_lead(listing.lead_id)
    assert lead is not None
    return lead


def attach_brief(app: App, lead: LeadRecord, brief: LeadBrief, layout: Path | None) -> LeadBrief:
    """Lay ``brief`` over what the lead's brief already says and keep it; ``layout`` is copied
    into the lead directory as its floor plan."""
    lead_dir = app.workspace.lead_dir(lead.lead_id)
    if layout is not None:
        brief = brief.model_copy(update={"layout": store_layout(lead_dir, layout)})
    merged = merge_brief(load_brief(lead_dir), brief)
    save_brief(lead_dir, merged)
    app.db.add_event(
        lead.lead_id,
        "brief",
        {"notes": len(merged.notes), "layout": merged.layout, "prompt": bool(merged.prompt)},
    )
    return merged


# ---------------------------------------------------------------- enrich


@dataclass
class EnrichOutcome:
    lead_id: str
    website: str | None = None
    contacts: int = 0
    note: str = ""


def _near(listing: Listing) -> str:
    return ", ".join(part for part in (listing.city, listing.region) if part) or (
        listing.country_code or ""
    )


def enrich_lead(app: App, lead: LeadRecord, session: BrowserSession | None) -> EnrichOutcome:
    """Read the detail page, find the property's own website, collect its contact addresses,
    then rescore. ``session`` is needed for the detail read and the Google Maps lookup; without
    it only an already-known website is crawled."""
    listing = lead.listing
    outcome = EnrichOutcome(lead_id=lead.lead_id)
    notes: list[str] = []

    if not listing.detail_fetched and session is not None:
        try:
            source = get_source(listing.source)
            listing = source.detail(listing, source_context(app, session, source.name))
            app.db.upsert_listing(listing)
            advance_stage(app, lead, "detailed")
        except StayLensError as exc:
            notes.append(f"detail page: {exc}")

    website = listing.website if listing.website and is_own_website(listing.website) else None
    if (
        website is None
        and session is not None
        and app.cfg.enrich.lookup_website_on_maps
        and listing.source != "google_maps"
    ):
        try:
            maps = get_source("google_maps")
            assert isinstance(maps, PlaceFinder)
            place = maps.find_place(
                listing.name, _near(listing), source_context(app, session, "google_maps")
            )
        except StayLensError as exc:
            place = None
            notes.append(f"maps lookup: {exc}")
        if place is not None and place.website and is_own_website(place.website):
            website = place.website
            listing = listing.model_copy(
                update={"website": website, "phone": listing.phone or place.phone}
            )
            app.db.upsert_listing(listing)

    contacts: list[Contact] = []
    for address in listing.emails:
        try:
            contacts.append(Contact(email=address, origin="source", source_url=listing.url))
        except ValueError:
            continue
    if website is not None:
        try:
            found = find_contacts(website, app.http, app.cfg.enrich)
            known = {contact.email for contact in contacts}
            contacts += [contact for contact in found.contacts if contact.email not in known]
            if found.whatsapp or found.phones or found.social:
                app.db.add_event(
                    lead.lead_id,
                    "website_channels",
                    {"whatsapp": found.whatsapp, "phones": found.phones, "social": found.social},
                )
        except FetchError as exc:
            notes.append(f"website: {exc}")
    else:
        notes.append("no own website found")

    app.db.replace_contacts(lead.lead_id, contacts)
    advance_stage(app, lead, "contactable" if contacts else "no_contact")
    rescore(app, lead.lead_id)
    outcome.website = website
    outcome.contacts = len(contacts)
    outcome.note = "; ".join(notes)
    return outcome


# ---------------------------------------------------------------- media


@dataclass
class MediaOutcome:
    lead_id: str
    photos: int = 0
    storyboard: str = ""
    videos: list[str] = field(default_factory=list)
    tour_scenes: int = 0
    spheres: int = 0


def _engine(app: App) -> ReasoningEngine | None:
    engine = app.engine
    return engine if engine.is_llm else None


def lead_material(app: App, lead: LeadRecord) -> tuple[Path, list[LocalPhoto], Storyboard]:
    """Photos on disk and the storyboard for a lead (downloads and model calls are cached).
    The lead's brief, when it has one, shapes the storyboard."""
    lead_dir = app.workspace.lead_dir(lead.lead_id)
    photos = prepare_photos(lead.listing, lead_dir, app.http, app.cfg)
    storyboard = build_storyboard(
        lead.listing, photos, _engine(app), app.cfg, lead_dir, load_brief(lead_dir)
    )
    return lead_dir, photos, storyboard


def _store_video(
    app: App, lead: LeadRecord, kind: str, lead_dir: Path, video: RenderedVideo
) -> None:
    root = app.workspace.root
    app.db.put_media(
        lead.lead_id,
        kind,
        (lead_dir / video.path).relative_to(root).as_posix(),
        {
            **video.model_dump(),
            "poster": (lead_dir / video.poster_path).relative_to(root).as_posix(),
        },
    )


@dataclass
class LeadSpheres:
    """360 spheres of a lead's photos by photo index, and the brief's floor plan with the
    positions of the scenes on it."""

    panoramas: dict[int, LocalPanorama] = field(default_factory=dict)
    positions: dict[int, tuple[float, float]] = field(default_factory=dict)
    plan: str | None = None


def lead_spheres(
    app: App,
    lead: LeadRecord,
    lead_dir: Path,
    photos: list[LocalPhoto],
    storyboard: Storyboard,
    shots: Sequence[Shot],
) -> LeadSpheres:
    """The spheres ``shots`` are shown from (none when ``panorama.enabled`` is off or no shot
    is asked for) and where the scenes sit on the brief's floor plan. What surrounds each
    camera is worked out once per lead for every shot the full film could use, so the teaser,
    the preview tour, the film and the purchased tour share one answer and one set of
    spheres. Without spheres, only the owner's notes place scenes on the plan."""
    brief = load_brief(lead_dir)
    plan = None
    if brief is not None and brief.layout and (lead_dir / brief.layout).is_file():
        plan = brief.layout
    spheres = LeadSpheres(plan=plan)
    if not app.cfg.panorama.enabled or not shots:
        if brief is not None:
            for photo in photos:
                note = brief.note_for(photo.index, photo.url)
                if note is not None and note.plan is not None:
                    spheres.positions[photo.index] = note.plan
        return spheres
    every_shot = storyboard.shots[: app.cfg.video.full_shots]
    infos = scene_infos(lead.listing, photos, every_shot, brief, _engine(app), app.cfg, lead_dir)
    context = property_context(lead.listing, brief)
    by_index = {photo.index: photo for photo in photos}
    for shot in shots:
        info, source = infos.get(shot.photo), by_index.get(shot.photo)
        if info is None or source is None or shot.photo in spheres.panoramas:
            continue
        spheres.panoramas[shot.photo] = app.panoramas.make(
            source,
            lead_dir,
            SceneContext(
                title=shot.label,
                outdoor=info.outdoor,
                surroundings=info.surroundings,
                property_context=context,
                directions=info.directions,
            ),
            hfov=info.hfov,
        )
        if info.plan_position is not None:
            spheres.positions[shot.photo] = info.plan_position
    return spheres


def build_media(app: App, lead: LeadRecord) -> MediaOutcome:
    """Teaser films in every configured aspect plus the preview tour for one lead, both made
    from 360 spheres when ``panorama.enabled`` is on."""
    root = app.workspace.root
    lead_dir, photos, storyboard = lead_material(app, lead)
    outcome = MediaOutcome(lead_id=lead.lead_id, photos=len(photos), storyboard=storyboard.source)
    known = {photo.index for photo in photos}
    teaser = shots_in(storyboard, app.cfg, "teaser")
    walk = [shot for shot in storyboard.shots if shot.photo in known][: app.cfg.tour.preview_scenes]
    spheres = (
        lead_spheres(app, lead, lead_dir, photos, storyboard, [*teaser, *walk])
        if app.cfg.panorama.previews
        else lead_spheres(app, lead, lead_dir, photos, storyboard, [])
    )
    outcome.spheres = len(spheres.panoramas)
    for aspect in app.cfg.video.aspects:
        video = render_video(
            storyboard,
            photos,
            lead_dir,
            app.cfg,
            variant="teaser",
            aspect=aspect,
            panoramas=spheres.panoramas,
        )
        _store_video(app, lead, f"teaser:{aspect}", lead_dir, video)
        outcome.videos.append(video.path)

    config = config_from_lead(
        lead.listing,
        photos,
        storyboard,
        app.cfg,
        slug=default_slug(lead.listing),
        preview=True,
        max_scenes=app.cfg.tour.preview_scenes,
        spheres=spheres.panoramas,
        positions=spheres.positions,
        plan=spheres.plan,
    ).model_copy(update={"id": str(uuid.uuid4())})
    tour_dir = lead_dir / "tour"
    built = build_site(config, lead_dir, tour_dir, app.cfg, http=app.http)
    app.db.put_media(
        lead.lead_id,
        "tour",
        tour_dir.relative_to(root).as_posix(),
        {"scenes": len(config.scenes), "files": built.file_count, "bytes": built.total_bytes},
    )
    outcome.tour_scenes = len(config.scenes)
    advance_stage(app, lead, "media_ready")
    return outcome


def render_film(app: App, lead: LeadRecord, *, title: str | None = None) -> list[RenderedVideo]:
    """The finished film a buyer receives: the storyboard's shots up to ``video.full_shots``,
    without the preview mark, in every configured aspect, turning inside 360 spheres when
    ``panorama.enabled`` is on. Kept as ``film:<aspect>`` media, which no preview page shows.
    ``title`` replaces the storyboard's title on the opening and end cards (an OTA title is
    rarely the name the owner uses)."""
    lead_dir, photos, storyboard = lead_material(app, lead)
    if title:
        try:
            storyboard = Storyboard.model_validate({**storyboard.model_dump(), "title": title})
        except ValueError as exc:
            raise ConfigError(f"film title {title!r} is not usable: {exc}") from exc
    shots = shots_in(storyboard, app.cfg, "full")
    spheres = lead_spheres(app, lead, lead_dir, photos, storyboard, shots)
    films: list[RenderedVideo] = []
    for aspect in app.cfg.video.aspects:
        video = render_video(
            storyboard,
            photos,
            lead_dir,
            app.cfg,
            variant="full",
            aspect=aspect,
            panoramas=spheres.panoramas,
        )
        _store_video(app, lead, f"film:{aspect}", lead_dir, video)
        films.append(video)
    return films


# ---------------------------------------------------------------- publish


@dataclass
class PublishReport:
    published: list[str] = field(default_factory=list)
    expired_removed: int = 0
    failed: dict[str, str] = field(default_factory=dict)
    deploy_output: str = ""


def edge_host(app: App) -> EdgeHost:
    return EdgeHost(app.cfg, app.workspace)


def live_tour_hosts(app: App) -> list[str]:
    return [tour.hostname for tour in app.db.list_tours(status="live") if tour.hostname]


def remove_preview(app: App, edge: EdgeHost, preview: PreviewRecord) -> None:
    edge.remove_site(f"_p/{preview.token}")
    shutil.rmtree(app.workspace.preview_dir(preview.token), ignore_errors=True)
    app.db.delete_preview(preview.lead_id)


@contextmanager
def live_check_client() -> Iterator[httpx.Client]:
    """A client for "is it online?" checks: hosts are resolved through public DNS
    (``PublicDnsTransport``), so a freshly attached host is seen as soon as the world sees it."""
    with (
        httpx.Client(timeout=15.0) as dns,
        httpx.Client(
            follow_redirects=True, timeout=20, transport=PublicDnsTransport(dns)
        ) as client,
    ):
        yield client


def url_ok(url: str, *, client: httpx.Client | None = None) -> bool:
    """True when ``url`` answers 200 right now; without ``client``, over a ``live_check_client``."""
    if client is None:
        with live_check_client() as own:
            return url_ok(url, client=own)
    try:
        response = client.get(url, follow_redirects=True, timeout=20)
    except httpx.HTTPError:
        return False
    return response.status_code == 200


def deploy_edge(app: App, edge: EdgeHost) -> str:
    """Deploy everything staged in the deploy directory; returns wrangler's output."""
    hosts = live_tour_hosts(app)
    edge.prepare(hosts, app.db.list_previews())
    return edge.deploy(known_hosts=hosts)


def confirm_previews(
    app: App,
    previews: list[PreviewRecord],
    *,
    sleep: Callable[[float], None] = time.sleep,
    check: Callable[[str], bool] | None = None,
) -> set[str]:
    """Mark the previews that answer as published and return their lead ids. A host attached
    for the first time needs minutes for its certificate, so unanswered pages are polled until
    ``hosting.verify_timeout_s`` has passed. ``check`` defaults to ``url_ok`` over one client."""
    pending = {record.lead_id: record for record in previews}
    live: set[str] = set()
    waited = 0.0
    with ExitStack() as stack:
        if check is None:
            client = stack.enter_context(live_check_client())
            check = functools.partial(url_ok, client=client)
        while pending:
            for lead_id, record in list(pending.items()):
                if not check(record.url):
                    continue
                app.db.put_preview(record.model_copy(update={"published_at": utcnow()}))
                lead = app.db.get_lead(lead_id)
                if lead is not None:
                    advance_stage(app, lead, "published")
                live.add(lead_id)
                del pending[lead_id]
            if not pending or waited >= app.cfg.hosting.verify_timeout_s:
                break
            sleep(CONFIRM_INTERVAL_S)
            waited += CONFIRM_INTERVAL_S
    return live


def publish(app: App, leads: list[LeadRecord], *, deploy: bool = True) -> PublishReport:
    """Build the preview page of each lead, drop expired previews and deploy the edge once.
    With ``deploy=False`` the pages are staged in the deploy directory only."""
    report = PublishReport()
    edge = edge_host(app)
    now = utcnow()
    for preview in app.db.list_previews():
        if preview.expires_at < now:
            remove_preview(app, edge, preview)
            report.expired_removed += 1

    staged: list[tuple[LeadRecord, PreviewRecord]] = []
    for lead in leads:
        try:
            existing = app.db.get_preview(lead.lead_id)
            token = existing.token if existing else new_token()
            expires_at = now + timedelta(days=app.cfg.outreach.preview_ttl_days)
            out_dir = build_preview(
                lead,
                app.db.media_for(lead.lead_id),
                app.workspace.root,
                app.workspace.preview_dir(token),
                app.cfg,
                expires_at=expires_at,
            )
            edge.put_site(f"_p/{token}", out_dir)
            record = PreviewRecord(
                lead_id=lead.lead_id,
                token=token,
                url=preview_url(app.cfg, token),
                published_at=None,
                expires_at=expires_at,
            )
            app.db.put_preview(record)
            staged.append((lead, record))
        except StayLensError as exc:
            report.failed[lead.lead_id] = str(exc)
    if not deploy:
        return report

    report.deploy_output = deploy_edge(app, edge)
    live = confirm_previews(app, [record for _, record in staged])
    for lead, record in staged:
        if record.lead_id in live:
            report.published.append(lead.lead_id)
        else:
            report.failed[lead.lead_id] = f"deployed, but {record.url} does not answer 200 yet"
    return report


# ---------------------------------------------------------------- draft


def draft(app: App, leads: list[LeadRecord]) -> dict[str, str]:
    """One reviewed-before-send draft per lead. Returns lead id -> what happened."""
    results: dict[str, str] = {}
    for lead in leads:
        try:
            outcome = draft_for_lead(app.db, lead, app.cfg, _engine(app))
        except StayLensError as exc:
            results[lead.lead_id] = f"failed: {exc}"
            continue
        if outcome.message is None:
            results[lead.lead_id] = f"no draft: {outcome.reason}"
        else:
            results[lead.lead_id] = f"{outcome.message.channel} draft #{outcome.message.id}"
    return results


# ---------------------------------------------------------------- tours


def order_from_lead(
    app: App,
    lead: LeadRecord,
    *,
    slug: str | None,
    owner: TourOwner | None,
    contact: TourContact | None,
    title: str | None = None,
    subtitle: str | None = None,
    with_spheres: bool = True,
    replace: bool = False,
) -> TourRecord:
    """Order the full tour for a lead: every storyboard scene up to ``video.full_shots``, no
    preview mark, each scene a 360 sphere when ``panorama.enabled`` is on (and
    ``with_spheres``), placed on the brief's floor plan when there is one. The booking button
    defaults to the listing the lead came from (an http address; photos from disk have none).
    ``title`` replaces the listing's name (an OTA title is rarely the name the owner uses) and
    leads the default slug; ``subtitle`` replaces the storyboard's tagline. With ``replace``,
    the tour that already has the slug is rebuilt from this order in place (``replace_order``).
    The slug is checked before anything is downloaded or generated."""
    listing = lead.listing.model_copy(update={"name": title}) if title else lead.listing
    final_slug = slug or default_slug(listing)
    existing = _tour_to_replace(app, final_slug, replace)
    lead_dir, photos, storyboard = lead_material(app, lead)
    if contact is None:
        own = listing.website or listing.url
        contact = TourContact(booking_url=own if own.startswith(("https://", "http://")) else None)
    known = {photo.index for photo in photos}
    walk = [shot for shot in storyboard.shots if shot.photo in known][: app.cfg.video.full_shots]
    spheres = (
        lead_spheres(app, lead, lead_dir, photos, storyboard, walk)
        if with_spheres
        else LeadSpheres()
    )
    config = config_from_lead(
        listing,
        photos,
        storyboard,
        app.cfg,
        slug=final_slug,
        preview=False,
        max_scenes=app.cfg.video.full_shots,
        owner=owner,
        contact=contact,
        subtitle=subtitle,
        spheres=spheres.panoramas,
        positions=spheres.positions,
        plan=spheres.plan,
    )
    if existing is not None:
        return replace_order(app.db, app.cfg, existing.tour_id, config, lead_dir)
    return create_order(app.db, app.cfg, config, lead_dir)


def order_from_config(
    app: App, config: TourConfig, media_root: Path, *, replace: bool = False
) -> TourRecord:
    """Order a tour from a filled-in order form. With ``replace``, the tour that already has
    the slug is rebuilt from it in place."""
    existing = _tour_to_replace(app, config.slug, replace)
    if existing is not None:
        return replace_order(app.db, app.cfg, existing.tour_id, config, media_root)
    return create_order(app.db, app.cfg, config, media_root)


def _tour_to_replace(app: App, slug: str, replace: bool) -> TourRecord | None:
    """The tour an order for ``slug`` replaces, or None for a new tour. A slug that is in use
    is refused unless ``replace`` is set: a removed tour's repository still belongs to it, so
    building a tour in place is the way to update one."""
    existing = app.db.get_tour(slug)
    if existing is not None and existing.slug == slug:
        if replace:
            return existing
        raise ConfigError(
            f"slug {slug!r} belongs to tour {existing.tour_id} ({existing.status}); order with "
            "--replace to rebuild that tour from this order: its address and repository stay, "
            "and it stays online until the new version is deployed"
        )
    validate_slug(slug, app.db, app.cfg)
    return None


def provision(app: App, tour_id: str, *, mailer: Mailer | None) -> TourRecord:
    """Run (or resume) the provisioning steps of one tour until it is live or failed."""
    with live_check_client() as client:
        deps = ProvisionDeps(
            cfg=app.cfg,
            workspace=app.workspace,
            build_site=build_site,
            github=GitHubHost(app.cfg),
            edge=edge_host(app),
            http=app.http,
            verify_client=client,
            mailer=mailer,
            panoramas=app.panoramas if app.cfg.panorama.enabled else None,
        )
        tour = run_tour(app.db, tour_id, deps)
    if tour.status == "live" and tour.lead_id:
        lead = app.db.get_lead(tour.lead_id)
        if lead is not None:
            advance_stage(app, lead, "won")
    return tour
