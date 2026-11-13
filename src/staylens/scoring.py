"""Lead scoring: is this property worth a rendered preview and a message?

Four parts add up to 100 and every point comes with a reason, so a tier can be checked by eye:
fit (is it the kind of property the offer is for), standard (price, stars, guest score),
material (enough photos for a film and a tour) and reach (can the owner be written to).
Deterministic on purpose: scoring runs on every lead and must cost nothing.
"""

from __future__ import annotations

from typing import Literal

from staylens.config import ScoringConfig
from staylens.schemas.leads import Contact, LeadScore, Listing

FIT_POINTS = 30.0
STANDARD_POINTS = 30.0
MATERIAL_POINTS = 20.0
REACH_POINTS = 20.0


def _fit(listing: Listing, cfg: ScoringConfig) -> tuple[float, str]:
    kind = listing.property_type
    if kind is None:
        return FIT_POINTS * 0.5, "type unknown"
    if kind in cfg.target_types:
        return FIT_POINTS, kind
    if kind == "hotel":
        return FIT_POINTS * 0.4, "hotel (not the core audience)"
    return FIT_POINTS * 0.2, f"{kind} (outside the target types)"


def _standard(listing: Listing, cfg: ScoringConfig) -> tuple[float, str]:
    notes: list[str] = []
    price_points = 7.0  # neutral when the nightly price is unknown or not comparable
    if listing.price_per_night is not None and (listing.currency or "").upper() == "USD":
        ratio = min(1.0, listing.price_per_night / max(1.0, cfg.luxury_price_usd))
        price_points = 15.0 * ratio
        notes.append(f"${listing.price_per_night:.0f}/night")
    stars = 0.0
    if listing.star_rating is not None:
        stars = 8.0 if listing.star_rating >= 4.5 else 5.0 if listing.star_rating >= 4 else 0.0
        notes.append(f"{listing.star_rating:g} stars")
    reviews = 0.0
    if listing.review_score is not None:
        if listing.review_score >= 9:
            reviews = 7.0
        elif listing.review_score >= 8.5:
            reviews = 5.0
        elif listing.review_score >= 8:
            reviews = 3.0
        notes.append(f"guest score {listing.review_score:g}")
    return price_points + stars + reviews, ", ".join(notes) or "no price, stars or guest score"


def _material(listing: Listing, cfg: ScoringConfig) -> tuple[float, str]:
    count = len(listing.photos)
    share = min(1.0, count / max(1, cfg.min_photos))
    return MATERIAL_POINTS * share, f"{count} photos (need {cfg.min_photos})"


def _reach(listing: Listing, contacts: list[Contact]) -> tuple[float, str]:
    if any(contact.kind != "named" for contact in contacts):
        return REACH_POINTS, "business address found"
    if contacts:
        return REACH_POINTS * 0.6, "only a personal address found"
    if listing.website:
        return REACH_POINTS * 0.3, "website but no address yet"
    return 0.0, "no website or address yet"


def score_listing(listing: Listing, contacts: list[Contact], cfg: ScoringConfig) -> LeadScore:
    parts = (
        ("fit", _fit(listing, cfg)),
        ("standard", _standard(listing, cfg)),
        ("material", _material(listing, cfg)),
        ("reach", _reach(listing, contacts)),
    )
    total = round(sum(points for _, (points, _) in parts), 1)
    tier: Literal["A", "B", "C", "D"]
    if total >= cfg.tier_a:
        tier = "A"
    elif total >= cfg.tier_b:
        tier = "B"
    elif total >= cfg.tier_c:
        tier = "C"
    else:
        tier = "D"
    reasons = [f"+{points:.0f} {name}: {why}" for name, (points, why) in parts]
    return LeadScore(score=total, tier=tier, reasons=reasons)
