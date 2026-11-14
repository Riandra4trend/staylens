"""The prompt that goes with the canvas: indoor and outdoor wording, context, length cap."""

from __future__ import annotations

from staylens.panorama.prompt import (
    INDOOR_INSTRUCTIONS,
    MAX_PROMPT_CHARS,
    OUTDOOR_INSTRUCTIONS,
    SceneContext,
    panorama_prompt,
)


def test_indoor_prompt_continues_the_room() -> None:
    prompt = panorama_prompt(SceneContext(title="Main bedroom", outdoor=False))
    assert "equirectangular 360-degree panorama canvas" in prompt
    assert "bright green area is unknown" in prompt
    assert "Main bedroom" in prompt
    assert "walls, ceiling, floor and furniture" in prompt
    assert prompt.endswith("No green may remain.")


def test_outdoor_prompt_never_speaks_of_a_room() -> None:
    prompt = panorama_prompt(
        SceneContext(
            title="Front lawn of a villa",
            outdoor=True,
            surroundings="pine trees around a lawn, a road beyond the gate",
        )
    )
    lowered = prompt.lower()
    for word in ("ceiling", "wall", "furniture", "room", "interior"):
        assert word not in lowered, word
    for word in ("ground", "garden", "paths", "trees", "sky", "outdoors"):
        assert word in lowered, word
    assert prompt.endswith("No green may remain.")


def test_context_goes_in_as_plain_sentences_before_the_instructions() -> None:
    prompt = panorama_prompt(
        SceneContext(
            title="Living room",
            outdoor=False,
            surroundings="an open kitchen\nbehind the camera",
            property_context="A modern villa in Bali with teak floors.",
        )
    )
    assert "The place: Living room." in prompt
    assert "Around the camera: an open kitchen behind the camera." in prompt
    assert "About the property: A modern villa in Bali with teak floors." in prompt
    assert prompt.index("About the property") < prompt.index(INDOOR_INSTRUCTIONS)


def test_empty_context_leaves_no_empty_sentences() -> None:
    prompt = panorama_prompt(SceneContext(title="Pool", outdoor=True, surroundings="  "))
    assert "Around the camera" not in prompt
    assert "About the property" not in prompt
    assert ". ." not in prompt


def test_long_free_text_is_trimmed_but_instructions_stay() -> None:
    context = SceneContext(
        title="Terrace " * 40,
        outdoor=True,
        surroundings="rice fields and palm trees " * 40,
        property_context="a villa with many rooms and a large garden " * 60,
    )
    prompt = panorama_prompt(context)
    assert len(prompt) <= MAX_PROMPT_CHARS
    assert OUTDOOR_INSTRUCTIONS in prompt
    assert prompt.startswith("Image 0 is an equirectangular")
    assert "The place: Terrace" in prompt
    # the least important text goes first: the property, then the surroundings
    assert "Around the camera: rice fields" in prompt


def test_trimming_cuts_at_word_boundaries() -> None:
    context = SceneContext(title="Kitchen", outdoor=False, property_context="abcdefgh " * 300)
    prompt = panorama_prompt(context)
    assert len(prompt) <= MAX_PROMPT_CHARS
    sentence = prompt.split("About the property: ")[1].split(".")[0]
    assert all(word == "abcdefgh" for word in sentence.split())
