"""Preview pages: what an owner sees, and what must never be missing from it."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from staylens.config import AppConfig, OfferConfig, load_config, parse_set_options
from staylens.errors import ConfigError, MediaError
from staylens.previews import build_preview, new_token, preview_url, price_label
from staylens.schemas.leads import LeadRecord, Listing, MediaRecord

EXPIRES = datetime(2027, 1, 15, tzinfo=UTC)
NOW = datetime(2026, 12, 25, tzinfo=UTC)


def cfg(*extra: str) -> AppConfig:
    return load_config(
        None,
        parse_set_options(
            [
                "sender.company_name=Northlight Films",
                "sender.sender_name=Dewi Lestari",
                "sender.email_from=dewi@northlight.test",
                "sender.postal_address=Jl. Sunset 5, Seminyak, Bali",
                "hosting.base_domain=northlight.test",
                *extra,
            ]
        ),
    )


def lead(name: str = "Villa Kayu Raja") -> LeadRecord:
    listing = Listing(source="agoda", source_id="7", url="https://www.agoda.com/p/7", name=name)
    return LeadRecord(listing=listing, created_at=NOW, updated_at=NOW)


def media(root: Path, *, film: bool = True, tour: bool = True) -> dict[str, MediaRecord]:
    records: dict[str, MediaRecord] = {}
    lead_dir = root / "leads" / "agoda-7"
    if film:
        (lead_dir / "video").mkdir(parents=True)
        (lead_dir / "video" / "teaser_1920x1080.mp4").write_bytes(b"mp4-wide")
        (lead_dir / "video" / "teaser_1920x1080.jpg").write_bytes(b"jpg")
        records["teaser:16:9"] = MediaRecord(
            lead_id="agoda:7",
            kind="teaser:16:9",
            path="leads/agoda-7/video/teaser_1920x1080.mp4",
            meta={"poster": "leads/agoda-7/video/teaser_1920x1080.jpg"},
            created_at=NOW,
        )
    if tour:
        (lead_dir / "tour" / "scenes").mkdir(parents=True)
        (lead_dir / "tour" / "index.html").write_text("<html>tour</html>", encoding="utf-8")
        (lead_dir / "tour" / "scenes" / "pool.jpg").write_bytes(b"jpg")
        records["tour"] = MediaRecord(
            lead_id="agoda:7", kind="tour", path="leads/agoda-7/tour", meta={}, created_at=NOW
        )
    return records


def test_preview_holds_film_tour_offers_and_the_way_out(tmp_path: Path) -> None:
    out = build_preview(
        lead(), media(tmp_path), tmp_path, tmp_path / "previews" / "tok", cfg(), expires_at=EXPIRES
    )
    html = (out / "index.html").read_text(encoding="utf-8")
    assert (out / "film-16x9.mp4").read_bytes() == b"mp4-wide"
    assert (out / "poster.jpg").is_file() and (out / "tour" / "scenes" / "pool.jpg").is_file()
    assert 'src="film-16x9.mp4"' in html and 'src="./tour/"' in html
    assert 'name="robots" content="noindex' in html
    assert "$200" in html and "$300" in html
    assert "15 January 2027" in html
    assert "Jl. Sunset 5, Seminyak, Bali" in html and "Dewi Lestari" in html
    assert "mailto:dewi@northlight.test?subject=Remove%20the%20preview" in html
    assert "film-9x16.mp4" not in html


def test_a_finished_film_is_never_put_on_a_preview_page(tmp_path: Path) -> None:
    records = media(tmp_path, tour=False)
    video = tmp_path / "leads" / "agoda-7" / "video"
    for name, data in (("full_1920x1080.mp4", b"mp4-sold"), ("full_1080x1920.mp4", b"mp4-sold")):
        (video / name).write_bytes(data)
    for aspect, name in (("16:9", "full_1920x1080.mp4"), ("9:16", "full_1080x1920.mp4")):
        records[f"film:{aspect}"] = MediaRecord(
            lead_id="agoda:7",
            kind=f"film:{aspect}",
            path=f"leads/agoda-7/video/{name}",
            meta={},
            created_at=NOW,
        )

    out = build_preview(
        lead(), records, tmp_path, tmp_path / "p" / "tok", cfg(), expires_at=EXPIRES
    )

    assert (out / "film-16x9.mp4").read_bytes() == b"mp4-wide"
    assert not (out / "film-9x16.mp4").exists()
    assert all(path.read_bytes() != b"mp4-sold" for path in out.rglob("*") if path.is_file())


def test_each_film_shows_its_own_poster_and_the_email_poster_always_exists(tmp_path: Path) -> None:
    records = media(tmp_path, tour=False)
    video = tmp_path / "leads" / "agoda-7" / "video"
    (video / "teaser_1080x1920.mp4").write_bytes(b"mp4-tall")
    (video / "teaser_1080x1920.jpg").write_bytes(b"jpg-tall")
    records["teaser:9:16"] = MediaRecord(
        lead_id="agoda:7",
        kind="teaser:9:16",
        path="leads/agoda-7/video/teaser_1080x1920.mp4",
        meta={"poster": "leads/agoda-7/video/teaser_1080x1920.jpg"},
        created_at=NOW,
    )
    both = build_preview(
        lead(), records, tmp_path, tmp_path / "p" / "both", cfg(), expires_at=EXPIRES
    )
    html = (both / "index.html").read_text(encoding="utf-8")
    assert 'poster="poster.jpg"' in html and 'poster="poster-9x16.jpg"' in html
    assert (both / "poster.jpg").read_bytes() == b"jpg"
    assert (both / "poster-9x16.jpg").read_bytes() == b"jpg-tall"

    del records["teaser:16:9"]
    tall = build_preview(
        lead(), records, tmp_path, tmp_path / "p" / "tall", cfg(), expires_at=EXPIRES
    )
    assert (tall / "poster.jpg").read_bytes() == b"jpg-tall"


def test_property_name_is_escaped_in_the_page(tmp_path: Path) -> None:
    out = build_preview(
        lead('Villa <script>alert(1)</script> & "Sons"'),
        media(tmp_path),
        tmp_path,
        tmp_path / "previews" / "tok",
        cfg(),
        expires_at=EXPIRES,
    )
    html = (out / "index.html").read_text(encoding="utf-8")
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt; &amp;" in html


def test_reply_address_falls_back_to_the_from_address_and_is_required(tmp_path: Path) -> None:
    replies = cfg("sender.reply_to=hello@northlight.test")
    out = build_preview(
        lead(), media(tmp_path), tmp_path, tmp_path / "p" / "a", replies, expires_at=EXPIRES
    )
    assert "mailto:hello@northlight.test" in (out / "index.html").read_text(encoding="utf-8")
    with pytest.raises(ConfigError, match="reply_to"):
        build_preview(
            lead(),
            media(tmp_path / "x"),
            tmp_path / "x",
            tmp_path / "p" / "b",
            AppConfig(),
            expires_at=EXPIRES,
        )


def test_a_tour_alone_is_enough_but_nothing_at_all_is_an_error(tmp_path: Path) -> None:
    only_tour = media(tmp_path / "a", film=False)
    out = build_preview(
        lead(),
        only_tour,
        tmp_path / "a",
        tmp_path / "a" / "previews" / "t",
        cfg(),
        expires_at=EXPIRES,
    )
    html = (out / "index.html").read_text(encoding="utf-8")
    assert "<video" not in html and "<iframe" in html
    with pytest.raises(MediaError, match="no teaser film and no preview tour"):
        build_preview(
            lead(), {}, tmp_path, tmp_path / "previews" / "none", cfg(), expires_at=EXPIRES
        )
    assert not (tmp_path / "previews" / "none").exists()


def test_rebuilding_replaces_the_previous_page_completely(tmp_path: Path) -> None:
    target = tmp_path / "previews" / "tok"
    build_preview(lead(), media(tmp_path / "a"), tmp_path / "a", target, cfg(), expires_at=EXPIRES)
    (target / "stale.txt").write_text("old", encoding="utf-8")
    build_preview(
        lead(), media(tmp_path / "b", tour=False), tmp_path / "b", target, cfg(), expires_at=EXPIRES
    )
    assert not (target / "stale.txt").exists() and not (target / "tour").exists()


def test_preview_urls_and_tokens() -> None:
    token = new_token()
    assert len(token) == 12 and token != new_token()
    assert preview_url(cfg(), "abc") == "https://view.northlight.test/abc/"
    with pytest.raises(ConfigError, match="base_domain"):
        preview_url(AppConfig(), "abc")


def test_price_labels() -> None:
    assert price_label(OfferConfig(name="x", price=200)) == "$200"
    assert price_label(OfferConfig(name="x", price=1250.5)) == "$1,250.50"
    assert price_label(OfferConfig(name="x", price=3000000, currency="IDR")) == "3,000,000 IDR"
