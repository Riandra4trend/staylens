"""Briefs: photos from disk or a listing address, with the owner's context."""

from __future__ import annotations

from pathlib import Path

import pytest

from staylens.brief import (
    load_brief,
    manual_listing,
    merge_brief,
    note_from_option,
    photo_files,
    read_brief_file,
    save_brief,
    store_layout,
)
from staylens.errors import ConfigError
from staylens.schemas.brief import LeadBrief, PhotoNote


def images(folder: Path, *names: str) -> list[Path]:
    folder.mkdir(parents=True, exist_ok=True)
    paths = []
    for name in names:
        path = folder / name
        path.write_bytes(b"\xff\xd8\xff")
        paths.append(path)
    return paths


def test_folders_expand_to_their_images_in_name_order(tmp_path: Path) -> None:
    images(tmp_path / "foto", "b-kamar.JPG", "a-depan.jpg", "c-kolam.webp")
    (tmp_path / "foto" / "notes.txt").write_text("x", encoding="utf-8")
    loose = images(tmp_path, "denah.png")[0]

    files = photo_files([tmp_path / "foto", loose, tmp_path / "foto" / "a-depan.jpg"])

    assert [path.name for path in files] == [
        "a-depan.jpg",
        "b-kamar.JPG",
        "c-kolam.webp",
        "denah.png",
    ]


@pytest.mark.parametrize("name", ["missing", "empty", "notes.txt"])
def test_a_path_without_images_is_refused(tmp_path: Path, name: str) -> None:
    (tmp_path / "empty").mkdir()
    (tmp_path / "notes.txt").write_text("x", encoding="utf-8")

    with pytest.raises(ConfigError):
        photo_files([tmp_path / name])


def test_a_brief_with_listed_photos_keeps_their_order_and_notes(tmp_path: Path) -> None:
    front, bedroom = images(tmp_path / "foto", "depan.jpg", "kamar.jpg")
    (tmp_path / "brief.yaml").write_text(
        "name: Serenity Villa\n"
        "location: Dago, Bandung\n"
        "type: villa\n"
        "prompt: Modern villa among pine trees\n"
        "layout: denah.png\n"
        "photos:\n"
        "  - file: foto/kamar.jpg\n"
        "    room: Main bedroom\n"
        "    note: Bathroom door behind the camera\n"
        "    plan: [0.2, 0.3]\n"
        "  - file: foto/depan.jpg\n"
        "    room: Front lawn\n"
        "    outdoor: true\n",
        encoding="utf-8",
    )

    given = read_brief_file(tmp_path / "brief.yaml")

    assert given.files == [bedroom.resolve(), front.resolve()]
    assert (given.name, given.location, given.property_type) == (
        "Serenity Villa",
        "Dago, Bandung",
        "villa",
    )
    assert given.layout == tmp_path / "denah.png"
    assert given.brief.follow_order is True
    assert given.brief.prompt == "Modern villa among pine trees"
    first, second = given.brief.notes
    assert first.source == bedroom.resolve().as_uri() and first.plan == (0.2, 0.3)
    assert (second.room, second.outdoor, second.note) == ("Front lawn", True, None)


def test_a_brief_for_a_listing_notes_photos_by_number(tmp_path: Path) -> None:
    (tmp_path / "brief.yaml").write_text(
        "url: https://www.airbnb.co.id/rooms/48024346\n"
        "notes:\n"
        "  11: {room: Main bedroom, note: Ensuite door behind the camera}\n",
        encoding="utf-8",
    )

    given = read_brief_file(tmp_path / "brief.yaml")

    assert given.url == "https://www.airbnb.co.id/rooms/48024346" and given.files == []
    assert given.brief.follow_order is False
    assert given.brief.notes == [
        PhotoNote(photo=11, room="Main bedroom", note="Ensuite door behind the camera")
    ]


@pytest.mark.parametrize(
    "text",
    [
        "name: X\n",  # neither url nor photos
        "url: https://www.airbnb.com/rooms/1\nphotos: foto\nname: X\n",  # both
        "photos: foto\n",  # photos without a name
        "url: https://www.airbnb.com/rooms/1\nnotes:\n  3: {plan: [1.5, 0.2]}\n",
    ],
)
def test_an_unusable_brief_file_is_refused(tmp_path: Path, text: str) -> None:
    (tmp_path / "brief.yaml").write_text(text, encoding="utf-8")

    with pytest.raises(ConfigError, match="not a valid brief"):
        read_brief_file(tmp_path / "brief.yaml")


def test_note_options_name_a_photo_by_number_or_by_file(tmp_path: Path) -> None:
    files = images(tmp_path, "depan.jpg", "kamar.jpg")

    assert note_from_option("11=Kitchen behind the camera", files) == PhotoNote(
        photo=11, note="Kitchen behind the camera"
    )
    by_file = note_from_option("KAMAR.jpg = Wardrobe on the left", files)
    assert by_file.source == files[1].resolve().as_uri() and by_file.note == "Wardrobe on the left"
    for bad in ("no separator", "dapur.jpg=text", "11="):
        with pytest.raises(ConfigError):
            note_from_option(bad, files)


def test_a_manual_listing_lists_the_files_and_has_no_web_address(tmp_path: Path) -> None:
    files = images(tmp_path / "foto", "depan.jpg", "kamar.jpg")

    listing = manual_listing("Serenity Villa", files, "Dago, Bandung", "villa")

    assert listing.lead_id == "manual:serenity-villa"
    assert [photo.url for photo in listing.photos] == [path.resolve().as_uri() for path in files]
    assert listing.url.startswith("file:") and listing.detail_fetched


def test_merging_keeps_old_notes_and_lets_new_values_win() -> None:
    old = LeadBrief(
        prompt="Old words",
        notes=[
            PhotoNote(photo=1, room="Bedroom", note="Door behind"),
            PhotoNote(photo=2, room="Pool"),
        ],
    )
    new = LeadBrief(layout_note="Two floors", notes=[PhotoNote(photo=1, note="Wardrobe left")])

    merged = merge_brief(old, new)

    assert merged.prompt == "Old words" and merged.layout_note == "Two floors"
    assert merged.notes == [
        PhotoNote(photo=1, room="Bedroom", note="Wardrobe left"),
        PhotoNote(photo=2, room="Pool"),
    ]


def test_a_floor_plan_is_copied_in_and_replaces_the_previous_one(tmp_path: Path) -> None:
    lead_dir = tmp_path / "lead"
    first = images(tmp_path, "denah.jpg")[0]
    second = tmp_path / "plan-v2.png"
    second.write_bytes(b"\x89PNG")

    assert store_layout(lead_dir, first) == "brief/layout.jpg"
    assert store_layout(lead_dir, second) == "brief/layout.png"
    assert sorted(path.name for path in (lead_dir / "brief").iterdir()) == ["layout.png"]
    with pytest.raises(ConfigError, match="floor plan"):
        store_layout(lead_dir, tmp_path / "missing.png")


def test_a_saved_brief_reads_back(tmp_path: Path) -> None:
    brief = LeadBrief(prompt="Words", follow_order=True, notes=[PhotoNote(photo=3, room="Pool")])

    save_brief(tmp_path, brief)

    assert load_brief(tmp_path) == brief
    assert load_brief(tmp_path / "other") is None
