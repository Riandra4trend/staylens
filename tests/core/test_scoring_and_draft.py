"""Lead scoring tiers, config overrides and tours drafted from a storyboard."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from staylens.config import (
    AppConfig,
    ScoringConfig,
    load_config,
    load_env_file,
    parse_set_options,
)
from staylens.errors import ConfigError
from staylens.regions import region_locations
from staylens.schemas.leads import Contact, Listing, Photo
from staylens.schemas.media import LocalPhoto, Shot, Storyboard
from staylens.scoring import score_listing
from staylens.tour.draft import config_from_lead, default_slug, slugify


def villa(**fields: object) -> Listing:
    base: dict[str, object] = {
        "source": "agoda",
        "source_id": "7",
        "url": "https://www.agoda.com/p/7",
        "name": "Villa Kayu Raja",
        "property_type": "villa",
        "price_per_night": 400.0,
        "currency": "USD",
        "star_rating": 5,
        "review_score": 9.2,
        "photos": [Photo(url=f"https://img.test/{n}.jpg") for n in range(10)],
    }
    return Listing.model_validate({**base, **fields})


def test_a_luxury_villa_with_a_business_address_is_tier_a() -> None:
    score = score_listing(
        villa(), [Contact(email="stay@kayuraja.test", kind="generic")], ScoringConfig()
    )
    assert score.tier == "A" and score.score == 100.0
    assert len(score.reasons) == 4


def test_unreachable_budget_hostel_is_tier_d() -> None:
    listing = villa(
        property_type="hostel", price_per_night=20.0, star_rating=2, review_score=7.0, photos=[]
    )
    assert score_listing(listing, [], ScoringConfig()).tier == "D"


def test_price_in_another_currency_is_not_compared_with_the_usd_threshold() -> None:
    usd = score_listing(villa(price_per_night=30.0), [], ScoringConfig()).score
    idr = score_listing(villa(price_per_night=30.0, currency="IDR"), [], ScoringConfig()).score
    assert idr > usd


def test_a_personal_address_reaches_less_than_a_business_one() -> None:
    named = score_listing(
        villa(), [Contact(email="made.wijaya@gmail.com", kind="named")], ScoringConfig()
    )
    generic = score_listing(
        villa(), [Contact(email="info@kayuraja.test", kind="generic")], ScoringConfig()
    )
    assert named.score < generic.score


def test_set_options_parse_yaml_values_into_nested_overrides() -> None:
    overrides = parse_set_options(
        [
            "outreach.daily_limit=5",
            "outreach.html=false",
            "video.aspects=[16:9]",
            "sender.company_name=#1 Films",
        ]
    )
    cfg = load_config(None, overrides)
    assert cfg.outreach.daily_limit == 5 and cfg.outreach.html is False
    assert cfg.video.aspects == ["16:9"] and cfg.sender.company_name == "#1 Films"


def test_config_file_keeps_aspect_ratios_and_country_codes_as_text(tmp_path: Path) -> None:
    path = tmp_path / "staylens.yaml"
    path.write_text(
        "video:\n  aspects: [16:9, 9:16]\n"
        "outreach:\n  market_overrides: {NO: caution}\n  html: false\n  daily_limit: 7\n",
        encoding="utf-8",
    )
    cfg = load_config(path)
    assert cfg.video.aspects == ["16:9", "9:16"]
    assert cfg.outreach.market_overrides == {"NO": "caution"}
    assert cfg.outreach.html is False and cfg.outreach.daily_limit == 7


def test_env_file_fills_in_only_what_the_shell_does_not_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("STAYLENS_TEST_FROM_SHELL", "shell")
    for name in ("STAYLENS_TEST_QUOTED", "STAYLENS_TEST_PLAIN", "STAYLENS_TEST_EMPTY"):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / ".env"
    path.write_text(
        "# providers\n\n"
        "STAYLENS_TEST_FROM_SHELL=file\n"
        'export STAYLENS_TEST_QUOTED="re_abc=123 "\n'
        "STAYLENS_TEST_PLAIN = value # kept verbatim\n"
        "STAYLENS_TEST_EMPTY=\n",
        encoding="utf-8",
    )
    try:
        assert load_env_file(path) == ["STAYLENS_TEST_QUOTED", "STAYLENS_TEST_PLAIN"]
        assert os.environ["STAYLENS_TEST_FROM_SHELL"] == "shell"
        assert os.environ["STAYLENS_TEST_QUOTED"] == "re_abc=123 "
        assert os.environ["STAYLENS_TEST_PLAIN"] == "value # kept verbatim"
        assert "STAYLENS_TEST_EMPTY" not in os.environ
    finally:
        os.environ.pop("STAYLENS_TEST_QUOTED", None)
        os.environ.pop("STAYLENS_TEST_PLAIN", None)
    assert load_env_file(tmp_path / "missing.env") == []
    path.write_text("not a variable line\n", encoding="utf-8")
    with pytest.raises(ConfigError, match=r"\.env:1"):
        load_env_file(path)


def test_invalid_configuration_names_the_problem() -> None:
    with pytest.raises(ConfigError, match="send_window_end"):
        load_config(None, parse_set_options(["outreach.send_window_end=8"]))
    with pytest.raises(ConfigError, match=r"key\.path=value"):
        parse_set_options(["no-equals-sign"])


def test_sender_identity_reports_exactly_what_is_missing() -> None:
    cfg = load_config(
        None, parse_set_options(["sender.company_name=Studio", "sender.email_from=a@b.co"])
    )
    assert cfg.sender.missing() == ["sender_name", "postal_address"]


def test_region_aliases_resolve_and_unknown_regions_fail() -> None:
    assert region_locations("Arab") == region_locations("saudi")
    assert "Palm Jumeirah, Dubai" in region_locations("UAE")
    with pytest.raises(ConfigError, match="unknown region"):
        region_locations("atlantis")


def test_slugify_folds_accents_and_respects_the_length_limit() -> None:
    assert slugify("Villa Señorita – Côte d'Azur!") == "villa-senorita-cote-d-azur"
    assert len(slugify("a" * 80)) == 40
    assert default_slug(villa(name="V2")) == "v2-7"


def storyboard() -> tuple[list[LocalPhoto], Storyboard]:
    photos = [
        LocalPhoto(
            index=n,
            path=f"photos/{n:02d}.jpg",
            url=f"https://img.test/{n}.jpg",
            width=1600,
            height=1067,
        )
        for n in range(4)
    ]
    shots = [
        Shot(photo=2, room="exterior", label="Arrival"),
        Shot(photo=0, room="living", label="Living room"),
        Shot(photo=3, room="bedroom", label="Living room"),
        Shot(photo=9, room="pool", label="Missing photo"),
    ]
    return photos, Storyboard(title="Villa Kayu Raja", tagline="Seminyak hideaway", shots=shots)


def test_tour_follows_the_storyboard_with_next_and_previous_arrows() -> None:
    photos, board = storyboard()
    config = config_from_lead(
        villa(), photos, board, AppConfig(), slug="villa-kayu-raja", preview=True
    )
    assert [scene.source for scene in config.scenes] == [
        "photos/02.jpg",
        "photos/00.jpg",
        "photos/03.jpg",
    ]
    ids = [scene.id for scene in config.scenes]
    assert len(set(ids)) == 3
    first, middle, last = config.scenes
    assert [link.to for link in first.links] == [ids[1]]
    assert [link.to for link in middle.links] == [ids[2], ids[0]]
    assert [link.to for link in last.links] == [ids[1]]
    assert middle.links[0].yaw > 0 > middle.links[1].yaw
    assert (
        config.preview is True
        and config.lead_id == "agoda:7"
        and config.subtitle == "Seminyak hideaway"
    )


def test_scene_limit_keeps_the_opening_scenes() -> None:
    photos, board = storyboard()
    config = config_from_lead(
        villa(), photos, board, AppConfig(), slug="villa-kayu-raja", preview=True, max_scenes=2
    )
    assert [scene.title for scene in config.scenes] == ["Arrival", "Living room"]
    assert config.scenes[-1].links[0].to == config.scenes[0].id
