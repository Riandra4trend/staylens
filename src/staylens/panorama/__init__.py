"""Full 360 x 180 degree spheres made from single listing photos.

Method, and why:

1. Canvas. The photo is projected onto a small 2:1 equirectangular picture where it belongs on
   the sphere (centre at yaw 0, assumed field of view) and everything else is painted pure
   green. The image model then sees the geometry it has to produce instead of guessing it:
   with this canvas FLUX.2 [dev] returns a correct equirectangular sphere whose left and right
   edges meet.
2. Prompt. The model is told to replace all green with the rest of the same place, with
   separate wording for rooms and for outdoor scenes (interior wording around a garden photo
   produced a room around the garden). The original photo is not sent as a second reference:
   the model then copies objects from it, a second bed or a second TV.
3. Real photo back on top. The generated sphere is enlarged and the real photo is projected
   over it at full resolution with a feathered edge, so every pixel the photo covers is real
   and sharp; only the surroundings are generated.
4. Colour match. Before compositing, the generated sphere's colours are matched to the photo
   inside the photo's footprint, so no brightness step shows where the photo ends.

With ``panorama.generator: local`` steps 1 and 2 are replaced by ``staylens.panorama.local``:
a model small enough for a laptop GPU paints ordinary perspective views around the photo one
by one, and each view is projected onto the sphere; steps 3 and 4 stay the same.
"""

from staylens.panorama.compose import compose_sphere
from staylens.panorama.generator import Generator, SphereGenerator, WorkersAiGenerator
from staylens.panorama.local import LocalSphereGenerator
from staylens.panorama.maker import PanoramaMaker
from staylens.panorama.prompt import SceneContext, panorama_prompt

__all__ = [
    "Generator",
    "LocalSphereGenerator",
    "PanoramaMaker",
    "SceneContext",
    "SphereGenerator",
    "WorkersAiGenerator",
    "compose_sphere",
    "panorama_prompt",
]
