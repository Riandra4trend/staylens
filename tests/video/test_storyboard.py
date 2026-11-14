"""Storyboards: the deterministic editor's order and limits, and what the LLM may not say."""

from __future__ import annotations

import itertools
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from staylens.config import AppConfig, load_config
from staylens.errors import MediaError, QuotaExceededError
from staylens.reasoning.base import BackendResponse, ReasoningBackend, ReasoningRequest
from staylens.reasoning.engine import ReasoningEngine
from staylens.schemas.brief import LeadBrief, PhotoNote
from staylens.schemas.leads import Listing, RoomKind
from staylens.schemas.media import LocalPhoto, Storyboard
from staylens.storage.db import Registry
from staylens.video.storyboard import (
    build_storyboard,
    claim_problems,
    heuristic_storyboard,
    names_property,
)

Answer = dict[str, Any] | Exception


class ScriptedBackend(ReasoningBackend):
    """Answers each request with the next scripted item; records what it was asked."""

    name = "scripted"

    def __init__(self, answers: list[Answer], *, images: bool = False) -> None:
        self.answers = list(answers)
        self.supports_images = images
        self.requests: list[ReasoningRequest] = []

    def available(self) -> tuple[bool, str]:
        return True, "scripted"

    def default_model(self) -> str | None:
        return "scripted-1"

    def complete(self, request: ReasoningRequest, workdir: Path) -> BackendResponse:
        self.requests.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return BackendResponse(data=answer, text=json.dumps(answer))


def listing(**overrides: Any) -> Listing:
    fields: dict[str, Any] = {
        "source": "agoda",
        "source_id": "281425",
        "url": "https://www.agoda.com/villa-kayu-raja/hotel/bali-id.html",
        "name": "Villa Kayu Raja",
        "property_type": "villa",
        "city": "Seminyak",
        "region": "Bali",
        "country_code": "ID",
        "amenities": ["Private pool", "Free Wi-Fi", "Kitchen"],
        "description": "Two-bedroom villas with private pools, a short walk from Petitenget.",
    }
    return Listing(**(fields | overrides))


def photo(
    index: int,
    room: RoomKind | None = None,
    caption: str | None = None,
    size: tuple[int, int] = (2048, 1365),
) -> LocalPhoto:
    return LocalPhoto(
        index=index,
        path=f"photos/{index:02d}.jpg",
        url=f"https://img.example/{index}.jpg",
        width=size[0],
        height=size[1],
        caption=caption,
        room=room,
    )


ROOMS: list[RoomKind | None] = [
    "pool", "bedroom", None, "living", "bathroom",
    "exterior", "kitchen", "view", "bedroom", "garden",
]  # fmt: skip
PHOTOS = [photo(index, room) for index, room in enumerate(ROOMS)]


def shot_plan(photo_index: int, room: str, label: str, motion: str, caption: str = "") -> Any:
    return {
        "photo": photo_index,
        "room": room,
        "label": label,
        "caption": caption,
        "motion": motion,
    }


def plan(**overrides: Any) -> dict[str, Any]:
    answer: dict[str, Any] = {
        "title": "Villa Kayu Raja",
        "tagline": "A private-pool villa in Seminyak",
        "closing_line": "Seminyak, Bali",
        "shots": [
            shot_plan(5, "exterior", "Arrival", "push_in"),
            shot_plan(3, "living", "Living room", "pan_right", "Open to the garden"),
            shot_plan(1, "bedroom", "Bedroom", "pan_left"),
            shot_plan(0, "pool", "Private pool", "pull_out"),
        ],
    }
    return answer | overrides


def with_shot(position: int, **changes: Any) -> dict[str, Any]:
    answer = plan()
    answer["shots"][position] = answer["shots"][position] | changes
    return answer


@pytest.fixture
def cfg() -> AppConfig:
    return load_config(None, {})


@pytest.fixture
def make_engine(tmp_path: Path, cfg: AppConfig) -> Callable[[ScriptedBackend], ReasoningEngine]:
    def make(backend: ScriptedBackend) -> ReasoningEngine:
        return ReasoningEngine(
            cfg.reasoning,
            Registry(tmp_path / "t.db"),
            tmp_path / "reasoning",
            backend=backend,
            sleep=lambda _seconds: None,
        )

    return make


# ---------------------------------------------------------------- deterministic editor


def test_heuristic_orders_the_shots_as_a_walk(cfg: AppConfig) -> None:
    board = heuristic_storyboard(listing(), PHOTOS, cfg)
    assert board.source == "heuristic"
    assert [shot.room for shot in board.shots] == [
        "exterior", "living", "kitchen", "bedroom", "bedroom", "bathroom", "other", "garden",
        "pool", "view",
    ]  # fmt: skip
    assert [shot.photo for shot in board.shots] == [5, 3, 6, 1, 8, 4, 2, 9, 0, 7]


def test_heuristic_text_comes_from_listing_fields_only(cfg: AppConfig) -> None:
    board = heuristic_storyboard(listing(), PHOTOS, cfg)
    assert board.title == "Villa Kayu Raja"
    assert board.tagline == "Villa in Seminyak"
    assert board.closing_line == "Seminyak, Bali"

    bare = heuristic_storyboard(listing(property_type=None, city=None, region=None), PHOTOS, cfg)
    assert (bare.title, bare.tagline, bare.closing_line) == ("Villa Kayu Raja", "", "")


def test_heuristic_labels_use_the_caption_or_the_room_and_claim_nothing_else(
    cfg: AppConfig,
) -> None:
    long_caption = "Master bedroom with a four-poster bed and doors opening to the pool deck"
    photos = [
        photo(0, "pool", "Private pool"),
        photo(1, "bedroom", long_caption),
        photo(2, None, None),
        photo(3, "living", None),
    ]
    by_photo = {shot.photo: shot for shot in heuristic_storyboard(listing(), photos, cfg).shots}
    assert (by_photo[0].label, by_photo[0].caption) == ("Private pool", "")
    assert by_photo[1].label == "Bedroom"
    assert (
        by_photo[1].caption == "Master bedroom with a four-poster bed and doors opening to the pool"
    )
    assert (by_photo[2].room, by_photo[2].label) == ("other", "The villa")
    assert by_photo[3].label == "Living room"
    unknown_type = heuristic_storyboard(listing(property_type=None), photos, cfg)
    assert {shot.photo: shot.label for shot in unknown_type.shots}[2] == "The property"


def test_heuristic_reads_the_room_from_the_caption_when_the_source_gave_none(
    cfg: AppConfig,
) -> None:
    photos = [photo(0, None, "Infinity pool"), photo(1, None, "Kitchen"), photo(2, None, None)]
    board = heuristic_storyboard(listing(), photos, cfg)
    assert [(shot.photo, shot.room) for shot in board.shots] == [
        (1, "kitchen"), (2, "other"), (0, "pool"),
    ]  # fmt: skip


def test_heuristic_keeps_to_the_shot_limit_and_spreads_over_the_rooms() -> None:
    cfg = load_config(None, {"video": {"full_shots": 4}})
    photos = [photo(i, "bedroom") for i in range(6)] + [
        photo(6, "pool"), photo(7, "living"), photo(8, "exterior"),
    ]  # fmt: skip
    board = heuristic_storyboard(listing(), photos, cfg)
    assert [(shot.photo, shot.room) for shot in board.shots] == [
        (8, "exterior"), (7, "living"), (0, "bedroom"), (6, "pool"),
    ]  # fmt: skip


def test_heuristic_uses_every_photo_when_there_are_fewer_than_the_limit(cfg: AppConfig) -> None:
    photos = [photo(4, "bedroom"), photo(9, "pool"), photo(11, None)]
    board = heuristic_storyboard(listing(), photos, cfg)
    assert sorted(shot.photo for shot in board.shots) == [4, 9, 11]


def test_heuristic_varies_the_motion_and_tilts_upright_photos(cfg: AppConfig) -> None:
    photos = [photo(i, "bedroom") for i in range(6)]
    photos[2] = photo(2, "bedroom", size=(1365, 2048))
    shots = heuristic_storyboard(listing(), photos, cfg).shots
    motions = [shot.motion for shot in shots]
    assert all(a != b for a, b in itertools.pairwise(motions))
    assert len(set(motions)) >= 4
    assert motions[2] in ("tilt_up", "tilt_down")
    assert all(m not in ("tilt_up", "tilt_down") for i, m in enumerate(motions) if i != 2)


def test_the_opening_shot_is_longer_than_the_rest(cfg: AppConfig) -> None:
    shots = heuristic_storyboard(listing(), PHOTOS, cfg).shots
    assert shots[0].duration_s > shots[1].duration_s
    assert len({shot.duration_s for shot in shots[1:]}) == 1


def test_a_long_name_is_cut_at_a_word_to_fit_the_title(cfg: AppConfig) -> None:
    name = "SONO Belle Bali Legian - Formerly Away Bali Legian Camakila Resort and Spa"
    board = heuristic_storyboard(listing(name=name), PHOTOS, cfg)
    assert board.title == "SONO Belle Bali Legian - Formerly Away Bali Legian Camakila"
    assert len(board.title) <= 60


def test_without_an_engine_the_storyboard_is_deterministic_and_saved(
    cfg: AppConfig, tmp_path: Path
) -> None:
    board = build_storyboard(listing(), PHOTOS, None, cfg, tmp_path)
    assert board == heuristic_storyboard(listing(), PHOTOS, cfg)
    saved = Storyboard.model_validate_json(
        (tmp_path / "video" / "storyboard.json").read_text(encoding="utf-8")
    )
    assert saved == board


def test_a_template_engine_makes_no_call(cfg: AppConfig, tmp_path: Path) -> None:
    engine = ReasoningEngine(
        cfg.reasoning, Registry(tmp_path / "t.db"), tmp_path / "reasoning", backend=None
    )
    board = build_storyboard(listing(), PHOTOS, engine, cfg, tmp_path)
    assert board.source == "heuristic"
    assert engine.calls_made == 0


def test_no_photos_is_an_error(cfg: AppConfig, tmp_path: Path) -> None:
    with pytest.raises(MediaError, match="needs photos"):
        build_storyboard(listing(), [], None, cfg, tmp_path)


# ---------------------------------------------------------------- LLM editor


def test_a_valid_llm_answer_becomes_the_storyboard(
    cfg: AppConfig, tmp_path: Path, make_engine: Callable[[ScriptedBackend], ReasoningEngine]
) -> None:
    backend = ScriptedBackend([plan()])
    board = build_storyboard(listing(), PHOTOS, make_engine(backend), cfg, tmp_path)
    assert board.source == "llm"
    assert [shot.photo for shot in board.shots] == [5, 3, 1, 0]
    assert [shot.label for shot in board.shots] == [
        "Arrival", "Living room", "Bedroom", "Private pool",
    ]  # fmt: skip
    assert board.shots[1].caption == "Open to the garden"
    assert board.shots[1].motion == "pan_right"
    assert board.tagline == "A private-pool villa in Seminyak"
    assert [shot.duration_s for shot in board.shots] == [4.0, 3.5, 3.5, 3.5]
    saved = json.loads((tmp_path / "video" / "storyboard.json").read_text(encoding="utf-8"))
    assert saved["source"] == "llm"
    assert len(backend.requests) == 1


def test_a_caption_that_repeats_its_label_is_dropped_and_text_is_tidied(
    cfg: AppConfig, tmp_path: Path, make_engine: Callable[[ScriptedBackend], ReasoningEngine]
) -> None:
    answer = with_shot(3, label="Private  pool ", caption="private pool")
    answer["tagline"] = "  A private-pool villa\nin Seminyak "
    board = build_storyboard(
        listing(), PHOTOS, make_engine(ScriptedBackend([answer])), cfg, tmp_path
    )
    assert (board.shots[3].label, board.shots[3].caption) == ("Private pool", "")
    assert board.shots[1].caption == "Open to the garden"
    assert board.tagline == "A private-pool villa in Seminyak"


def test_the_model_is_given_the_listing_facts_and_the_numbered_photos(
    cfg: AppConfig, tmp_path: Path, make_engine: Callable[[ScriptedBackend], ReasoningEngine]
) -> None:
    backend = ScriptedBackend([plan()])
    photos = [*PHOTOS[:9], photo(14, "garden", "Frangipani garden")]
    build_storyboard(listing(), photos, make_engine(backend), cfg, tmp_path)
    request = backend.requests[0]
    assert request.task == "storyboard"
    assert request.images == ()
    for fact in ("Villa Kayu Raja", "villa", "Seminyak", "Private pool; Free Wi-Fi; Kitchen",
                 "a short walk from Petitenget"):  # fmt: skip
        assert fact in request.prompt
    assert "14 | 2048x1365 wide | garden | Frangipani garden" in request.prompt
    assert "between 3 and 10 shots" in request.prompt


def test_a_brief_that_fixes_the_order_is_followed_with_its_names_and_no_model_call(
    cfg: AppConfig, tmp_path: Path, make_engine: Callable[[ScriptedBackend], ReasoningEngine]
) -> None:
    backend = ScriptedBackend([])  # any call would fail: nothing is scripted
    brief = LeadBrief(
        follow_order=True,
        notes=[
            PhotoNote(photo=9, room="Front garden", caption="Pine trees all round"),
            PhotoNote(source="https://img.example/1.jpg", room="Main bedroom"),
            PhotoNote(photo=0),
            PhotoNote(photo=99, room="Not a photo of this lead"),
        ],
    )

    board = build_storyboard(listing(), PHOTOS, make_engine(backend), cfg, tmp_path, brief)

    assert board.source == "brief" and backend.requests == []
    assert [(shot.photo, shot.room, shot.label, shot.caption) for shot in board.shots] == [
        (9, "garden", "Front garden", "Pine trees all round"),
        (1, "bedroom", "Main bedroom", ""),
        (0, "pool", "Pool", ""),
    ]
    assert board.title == "Villa Kayu Raja"


def test_a_brief_with_too_few_usable_notes_leaves_the_planning_to_the_editor(
    cfg: AppConfig, tmp_path: Path
) -> None:
    brief = LeadBrief(follow_order=True, notes=[PhotoNote(photo=9), PhotoNote(photo=1)])

    board = build_storyboard(listing(), PHOTOS, None, cfg, tmp_path, brief)

    assert board.source == "heuristic" and len(board.shots) == len(PHOTOS)


def test_the_owners_words_reach_the_model(
    cfg: AppConfig, tmp_path: Path, make_engine: Callable[[ScriptedBackend], ReasoningEngine]
) -> None:
    backend = ScriptedBackend([plan()])
    brief = LeadBrief(
        prompt="A family villa run by the owners",
        layout_note="Bedrooms upstairs",
        notes=[PhotoNote(photo=3, room="Joglo lounge", note="Teak doors behind the camera")],
    )

    build_storyboard(listing(), PHOTOS, make_engine(backend), cfg, tmp_path, brief)

    prompt = backend.requests[0].prompt
    assert "## From the owner" in prompt
    for words in (
        "About the property: A family villa run by the owners",
        "Layout: Bedrooms upstairs",
        "Photo 3: Joglo lounge | Teak doors behind the camera",
    ):
        assert words in prompt


@pytest.mark.media
def test_a_backend_that_sees_images_gets_the_contact_sheet(
    cfg: AppConfig, tmp_path: Path, make_engine: Callable[[ScriptedBackend], ReasoningEngine]
) -> None:
    from staylens.media.ffmpeg import probe_image, run_ffmpeg

    (tmp_path / "photos").mkdir()
    photos = [photo(index, room, size=(320, 240)) for index, room in enumerate(ROOMS[:6])]
    for item in photos:
        run_ffmpeg(
            cfg.tools.ffmpeg,
            ["-f", "lavfi", "-i", "testsrc2=s=320x240", "-frames:v", "1", Path(item.path).name],
            cwd=tmp_path / "photos",
        )
    backend = ScriptedBackend([plan()], images=True)
    board = build_storyboard(listing(), photos, make_engine(backend), cfg, tmp_path)
    assert board.source == "llm"
    (sheet,) = backend.requests[0].images
    assert sheet == tmp_path / "photos" / "contact_sheet.jpg"
    info = probe_image(cfg.tools.ffprobe, sheet)
    assert (info.width, info.height) == (1600, 600)  # 6 tiles of 400x300 in rows of 4
    assert "contact sheet" in backend.requests[0].prompt


REJECTED: dict[str, tuple[dict[str, Any], str]] = {
    "price in a caption": (with_shot(1, caption="From $250 per night"), "price"),
    "price in the tagline": (plan(tagline="Villas from IDR 3,500,000"), "price"),
    "nightly rate without a currency": (plan(tagline="Only 250/night this season"), "price"),
    "reused photo": (with_shot(2, photo=5), "reuses photo 5"),
    "unknown photo": (with_shot(2, photo=42), "photo 42"),
    "superlative": (plan(tagline="The best villa in Seminyak"), "'best'"),
    "award": (with_shot(0, caption="Award-winning architecture"), "unverifiable claim"),
    "rating": (plan(closing_line="Rated 9.2/10 by guests"), "rating"),
    "star rating": (plan(tagline="A 5-star stay in Seminyak"), "rating"),
    "title without the name": (plan(title="A hidden gem in Seminyak"), "property name"),
    "label too long": (with_shot(0, label="The arrival courtyard with its carved gate and pond"),
                       "label must have 1 to 40"),
    "empty label": (with_shot(0, label="  "), "label must have 1 to 40"),
    "caption too long": (with_shot(0, caption="word " * 15), "caption must have at most 70"),
    "tagline too long": (plan(tagline="very " * 19), "tagline must have at most 90"),
    "too few shots": (plan(shots=plan()["shots"][:2]), "between 3 and 10 shots"),
}  # fmt: skip


@pytest.mark.parametrize("case", REJECTED.values(), ids=REJECTED.keys())
def test_a_bad_answer_is_sent_back_with_the_reason_and_the_repair_is_used(
    case: tuple[dict[str, Any], str],
    cfg: AppConfig,
    tmp_path: Path,
    make_engine: Callable[[ScriptedBackend], ReasoningEngine],
) -> None:
    bad, reason = case
    backend = ScriptedBackend([bad, plan(tagline="Repaired")])
    board = build_storyboard(listing(), PHOTOS, make_engine(backend), cfg, tmp_path)
    assert (board.source, board.tagline) == ("llm", "Repaired")
    assert len(backend.requests) == 2
    assert reason in backend.requests[1].prompt


def test_too_many_shots_are_rejected(
    tmp_path: Path, make_engine: Callable[[ScriptedBackend], ReasoningEngine]
) -> None:
    cfg = load_config(None, {"video": {"full_shots": 3}})
    backend = ScriptedBackend([plan(), plan(shots=plan()["shots"][:3])])
    board = build_storyboard(listing(), PHOTOS, make_engine(backend), cfg, tmp_path)
    assert len(board.shots) == 3
    assert "between 3 and 3 shots, you gave 4" in backend.requests[1].prompt


def test_answers_that_stay_invalid_fall_back_to_the_deterministic_storyboard(
    cfg: AppConfig, tmp_path: Path, make_engine: Callable[[ScriptedBackend], ReasoningEngine]
) -> None:
    invented = plan(tagline="Villas from $250 per night")
    backend = ScriptedBackend([invented, invented, invented])
    board = build_storyboard(listing(), PHOTOS, make_engine(backend), cfg, tmp_path)
    assert board == heuristic_storyboard(listing(), PHOTOS, cfg)
    assert len(backend.requests) == 1 + cfg.reasoning.max_repair_attempts
    saved = json.loads((tmp_path / "video" / "storyboard.json").read_text(encoding="utf-8"))
    assert saved["source"] == "heuristic"
    assert "$250" not in json.dumps(saved)


def test_a_usage_limit_falls_back_to_the_deterministic_storyboard(
    cfg: AppConfig, tmp_path: Path, make_engine: Callable[[ScriptedBackend], ReasoningEngine]
) -> None:
    backend = ScriptedBackend([QuotaExceededError("usage limit reached", "resets 3pm")])
    board = build_storyboard(listing(), PHOTOS, make_engine(backend), cfg, tmp_path)
    assert board.source == "heuristic"
    assert len(board.shots) == len(PHOTOS)


def test_an_exhausted_budget_falls_back_without_calling_the_backend(tmp_path: Path) -> None:
    cfg = load_config(None, {"reasoning": {"max_calls_per_run": 0}})
    backend = ScriptedBackend([plan()])
    engine = ReasoningEngine(
        cfg.reasoning, Registry(tmp_path / "t.db"), tmp_path / "reasoning", backend=backend
    )
    board = build_storyboard(listing(), PHOTOS, engine, cfg, tmp_path)
    assert board.source == "heuristic"
    assert backend.requests == []


def test_a_validated_answer_is_reused_on_a_second_run(
    cfg: AppConfig, tmp_path: Path, make_engine: Callable[[ScriptedBackend], ReasoningEngine]
) -> None:
    backend = ScriptedBackend([plan()])
    engine = make_engine(backend)
    first = build_storyboard(listing(), PHOTOS, engine, cfg, tmp_path)
    second = build_storyboard(listing(), PHOTOS, engine, cfg, tmp_path)
    assert first == second
    assert len(backend.requests) == 1


# ---------------------------------------------------------------- text rules


@pytest.mark.parametrize(
    ("title", "name", "expected"),
    [
        ("Villa Kayu Raja", "Villa Kayu Raja", True),
        ("Welcome to villa kayu raja, Seminyak", "Villa Kayu Raja", True),
        ("Kayu Raja", "Villa Kayu Raja", True),
        ("Kayu Raja Villas", "Villa Kayu Raja", True),
        ("A villa in Seminyak", "Villa Kayu Raja", False),
        ("Villa Raja", "Villa Kayu Raja", False),
        ("The Beverly Hills Bali", "The Beverly Hills Bali a Luxury Villas & Spa", True),
        ("SONO Belle Bali Legian", "SONO Belle Bali Legian - Formerly Away Bali Legian", True),
        ("Bali Legian Resort", "SONO Belle Bali Legian - Formerly Away Bali Legian", False),
        ("Hôtel Côté Mer", "Hotel Cote Mer", True),
        ("Cote Mer", "Hôtel Côté Mer", True),
        ("The Villa", "The Villa", True),
        ("Seaside stay", "The Villa", False),
        ("Tonys Villas", "Tony's Villas & Resort", True),
    ],
)
def test_a_title_must_name_the_property(title: str, name: str, expected: bool) -> None:
    assert names_property(title, name) is expected


@pytest.mark.parametrize(
    "text",
    [
        "From $250",
        "250 USD a night",
        "Rp 3.500.000",
        "IDR 3,500,000 per night",
        "€180",
        "99 euros",
        "3 juta rupiah",
        "1,200/night",
        "Rated 4.8/5",
        "9.2 / 10 from guests",
        "A 5-star villa",
        "five-star service",
        "The best pool in Bali",
        "World-class spa",
        "Award-winning design",
        "Bali's finest",
        "#1 in Seminyak",
        "Top rated by guests",
        "The most private villa",
        "Voted favourite",
        "world's longest pool",
    ],
)
def test_unverifiable_claims_are_flagged(text: str) -> None:
    assert claim_problems("tagline", text, "Villa Kayu Raja")


@pytest.mark.parametrize(
    "text",
    [
        "Private pool with sun deck",
        "Two bedrooms, each with a bathroom",
        "5 minutes to the beach",
        "Seats 8 at the dining table",
        "Open-air living room",
        "12 m pool",
        "Bestari suite",
        "Almost at the beach",
        "Sunrise over the rice terraces",
        "Bedroom 2",
        "A 24-hour front desk",
        "Kitchen with a 4-burner stove",
        "Floor 3 terrace",
        "Pool deck & garden",
    ],
)
def test_plain_descriptions_are_not_flagged(text: str) -> None:
    assert claim_problems("caption", text, "Villa Kayu Raja") == []


def test_claim_words_inside_the_property_name_are_allowed(
    cfg: AppConfig, tmp_path: Path, make_engine: Callable[[ScriptedBackend], ReasoningEngine]
) -> None:
    name = "Best Western Premier Seminyak"
    assert claim_problems("title", f"{name}: a walk through", name) == []
    assert claim_problems("tagline", "The best of Best Western Premier Seminyak", name)
    backend = ScriptedBackend([plan(title=name, closing_line=f"{name}, Bali")])
    board = build_storyboard(listing(name=name), PHOTOS, make_engine(backend), cfg, tmp_path)
    assert (board.source, board.title) == ("llm", name)
