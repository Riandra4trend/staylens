"""The instruction sent to the image model with the green canvas.

The wording that works was found by trial on real listing photos: the model is told what the
canvas is (an equirectangular sphere with a real photo in the middle and green everywhere it
must invent), what to continue, and that the photo stays and no green may remain. Indoor and
outdoor scenes need their own wording: interior words around a garden photo made the model
build a room around the garden.

What the caller knows about the scene (its title, what lies around the camera, the property)
goes in as plain sentences between the description of the canvas and the instructions. Only
those free-text parts are shortened when the prompt grows too long; the instructions are never
cut.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

MAX_PROMPT_CHARS = 1500
TITLE_MAX_CHARS = 120

INDOOR_INTRO = (
    "Image 0 is an equirectangular 360-degree panorama canvas of a room: a real photo sits in "
    "the centre and the bright green area is unknown."
)
INDOOR_INSTRUCTIONS = (
    "Replace all the green with the rest of the same room so the result is one seamless, "
    "photorealistic 360-degree equirectangular panorama: continue the walls, ceiling, floor and "
    "furniture with matching materials and light, level horizon, left and right edges joining "
    "seamlessly. Keep the photo area as it is. No green may remain."
)
OUTDOOR_INTRO = (
    "Image 0 is an equirectangular 360-degree panorama canvas taken outdoors in the open air: "
    "a real photo sits in the centre and the bright green area is unknown."
)
OUTDOOR_INSTRUCTIONS = (
    "Replace all the green with the rest of the same outdoor surroundings so the result is one "
    "seamless, photorealistic 360-degree equirectangular panorama: continue the ground, lawn, "
    "garden, paths, buildings and trees with matching materials and daylight, open sky above "
    "the horizon, level horizon, left and right edges joining seamlessly. Keep the photo area "
    "as it is. No green may remain."
)


@dataclass(frozen=True)
class Directions:
    """What lies in each direction from the camera beyond the photo: to its left and right,
    behind the camera, below (floor or ground) and above (ceiling or sky). A generator that
    paints the sphere one view at a time prompts each view with its own direction."""

    left: str = ""
    right: str = ""
    behind: str = ""
    below: str = ""
    above: str = ""


@dataclass(frozen=True)
class SceneContext:
    """What is known about one scene. ``surroundings`` says what lies left, right and behind
    the camera; ``property_context`` describes the property as a whole; ``directions``, when
    the reasoning model gave them, says the same per direction."""

    title: str
    outdoor: bool
    surroundings: str = ""
    property_context: str = ""
    directions: Directions | None = None


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _sentence(label: str, text: str) -> str:
    text = text.rstrip(" .;,:")
    return f"{label}{text}." if text else ""


def _trim(text: str, limit: int) -> str:
    """``text`` cut to at most ``limit`` characters at a word boundary."""
    if len(text) <= limit:
        return text
    if limit <= 0:
        return ""
    cut = text[:limit]
    space = cut.rfind(" ")
    if space > limit // 2:
        cut = cut[:space]
    return cut.rstrip(" .;,:")


def panorama_prompt(context: SceneContext) -> str:
    """The prompt for one scene, at most ``MAX_PROMPT_CHARS`` characters long."""
    intro, instructions = (
        (OUTDOOR_INTRO, OUTDOOR_INSTRUCTIONS)
        if context.outdoor
        else (INDOOR_INTRO, INDOOR_INSTRUCTIONS)
    )
    title = _trim(_clean(context.title), TITLE_MAX_CHARS)
    surroundings = _clean(context.surroundings)
    property_context = _clean(context.property_context)
    labels = ("The place: ", "Around the camera: ", "About the property: ")

    def build(parts: tuple[str, str, str]) -> str:
        sentences = [_sentence(label, text) for label, text in zip(labels, parts, strict=True)]
        return " ".join([intro, *[s for s in sentences if s], instructions])

    parts = (title, surroundings, property_context)
    prompt = build(parts)
    # Shorten the least important free text first: the property, then the surroundings.
    for index in (2, 1, 0):
        excess = len(prompt) - MAX_PROMPT_CHARS
        if excess <= 0:
            break
        trimmed = list(parts)
        # one character more than the excess: a full stop the text ended with comes back
        trimmed[index] = _trim(parts[index], len(parts[index]) - excess - 1)
        parts = (trimmed[0], trimmed[1], trimmed[2])
        prompt = build(parts)
    return prompt
