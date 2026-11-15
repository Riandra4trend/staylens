"""360 spheres completed on this machine's NVIDIA GPU, one view at a time.

A model that fits a laptop GPU (SDXL inpainting) has never seen equirectangular images and
paints them with the wrong geometry. It does paint ordinary perspective views well. So the
sphere is completed the way a photographer covers a room: the camera turns to a series of
overlapping directions (``VIEWS``), and in each the model paints what is still unknown in that
view, with what is already known (the photo, the views before) in the picture as context and
the scene's description of that direction as prompt. Each painted view is projected back onto
the sphere and fills what was unknown; known pixels only fade into it along the border (see
``MASK_GROWTH``), so neither the photo nor an earlier view is painted over.

Geometry: the sphere is equirectangular, ``width`` x ``width / 2``, longitude -180..180 from
left to right with 0 (the photo's centre) in the middle, latitude 90..-90 from top to bottom.
A camera at yaw ``y`` (positive: turned right) and pitch ``p`` (positive: tilted up) looks
along (sin y cos p, sin p, cos y cos p) in a frame with x right, y up and z forward.

numpy, Pillow and the model are imported when a sphere is made, not when this module is: they
come with the optional ``local-gpu`` extra.
"""

from __future__ import annotations

import io
import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from staylens.config import AppConfig
from staylens.errors import MediaError
from staylens.panorama.canvas import photo_vfov
from staylens.panorama.prompt import Directions, SceneContext

if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray

    Image = NDArray[np.float32]

log = logging.getLogger(__name__)

VIEW_SIZE = 1024  # SDXL paints at this size
EDGE_FEATHER = 48  # view pixels over which a painted view fades out towards its edge
# The model may repaint this much of what is known along the unknown (view pixels), so its fill
# continues the known side instead of starting at a hard line.
MASK_GROWTH = 24
# SDXL inpainting tends to draw a hard edge (a beam, a frame) exactly where its mask ends. In
# the front view, which borders the photo, the mask reaches about 8 degrees into the photo, so
# that edge lies where compose_sphere puts the real photo back fully opaque (from about 4.5
# degrees inside its border). Deeper masks in the other views only made them repaint more of
# their neighbours, and they disagreed more.
PHOTO_MASK_GROWTH = 64
BLEND_DEG = 1.5  # known border that fades into a new view; wider fades showed double images
SKIP_UNKNOWN = 0.005  # a view with less unknown than this share is left as it is
KNOWN = 0.98  # a sphere pixel counts as known from this coverage
OOM_ATTEMPTS = 3  # a view is painted again after the GPU ran out of memory, this often in all
NEGATIVE_PROMPT = (
    "people, person, text, watermark, logo, signature, frame, border, blurry, distorted, "
    "warped, fisheye, lowres, cartoon, painting, drawing"
)
PROMPT_WORDS = 50  # CLIP reads 77 tokens: a longer description loses its end, not the style


Facing = Literal["front", "left", "right", "behind", "below", "above"]


@dataclass(frozen=True)
class View:
    yaw: float
    pitch: float
    fov: float
    facing: Facing  # which of the scene's directions the view paints


# Front first (mostly the photo already), then outward on both sides, the back last so it has
# context on both of its sides, then the floor and the ceiling. The ring's 100 degree views
# overlap their neighbours by 25 degrees and reach 50 degrees up and down; the two 120 degree
# polar views reach 60 degrees from the poles, so every direction is painted.
VIEWS: tuple[View, ...] = (
    View(0.0, 0.0, 100.0, "front"),
    View(75.0, 0.0, 100.0, "right"),
    View(-75.0, 0.0, 100.0, "left"),
    View(150.0, 0.0, 100.0, "behind"),
    View(-150.0, 0.0, 100.0, "behind"),
    View(0.0, -90.0, 120.0, "below"),
    View(0.0, 90.0, 120.0, "above"),
)

# Paints the unknown pixels (mask True) of an RGB view; returns the whole view, RGB uint8.
Inpainter = Callable[["NDArray[np.uint8]", "NDArray[np.bool_]", str, str, int], "NDArray[np.uint8]"]


# ---------------------------------------------------------------- geometry


def _rotation(yaw: float, pitch: float) -> NDArray[np.float64]:
    """Camera to world: tilt by ``pitch`` around x, then turn by ``yaw`` around y."""
    import numpy as np

    y, p = math.radians(yaw), math.radians(pitch)
    tilt = np.array([[1, 0, 0], [0, math.cos(p), math.sin(p)], [0, -math.sin(p), math.cos(p)]])
    turn = np.array([[math.cos(y), 0, math.sin(y)], [0, 1, 0], [-math.sin(y), 0, math.cos(y)]])
    rotation: NDArray[np.float64] = turn @ tilt
    return rotation


def _sample(image: Image, x: NDArray[np.float64], y: NDArray[np.float64], *, wrap: bool) -> Image:
    """Bilinear samples of ``image`` (H x W x C) at pixel coordinates ``x``, ``y`` (pixel
    centres at integers). ``wrap`` makes x continue around the sphere."""
    import numpy as np

    height, width = image.shape[:2]
    x0 = np.floor(x).astype(np.int64)
    y0 = np.floor(y).astype(np.int64)
    fx = (x - x0)[..., None].astype(np.float32)
    fy = (y - y0)[..., None].astype(np.float32)
    if wrap:
        xa, xb = x0 % width, (x0 + 1) % width
    else:
        xa, xb = np.clip(x0, 0, width - 1), np.clip(x0 + 1, 0, width - 1)
    ya, yb = np.clip(y0, 0, height - 1), np.clip(y0 + 1, 0, height - 1)
    top = image[ya, xa] * (1 - fx) + image[ya, xb] * fx
    bottom = image[yb, xa] * (1 - fx) + image[yb, xb] * fx
    result: Image = top * (1 - fy) + bottom * fy
    return result


def render_view(sphere: Image, view: View, size: int = VIEW_SIZE) -> Image:
    """What a square camera with ``view``'s direction and field of view sees of ``sphere``."""
    import numpy as np

    height, width = sphere.shape[:2]
    half = math.tan(math.radians(view.fov) / 2)
    steps = (np.arange(size) + 0.5) / size * 2 - 1
    xs, ys = np.meshgrid(steps * half, -steps * half)
    rays = np.stack([xs, ys, np.ones_like(xs)], axis=-1)
    world = rays @ _rotation(view.yaw, view.pitch).T
    world /= np.linalg.norm(world, axis=-1, keepdims=True)
    lon = np.arctan2(world[..., 0], world[..., 2])
    lat = np.arcsin(np.clip(world[..., 1], -1, 1))
    px = (lon / (2 * math.pi) + 0.5) * width - 0.5
    py = (0.5 - lat / math.pi) * height - 0.5
    return _sample(sphere, px, py, wrap=True)


def project_view(
    picture: Image,
    width: int,
    *,
    yaw: float,
    pitch: float,
    hfov: float,
    vfov: float,
    feather: float = 0.0,
) -> tuple[Image, NDArray[np.float32]]:
    """``picture`` (a rectilinear view: ``hfov`` x ``vfov`` degrees, centred on ``yaw``,
    ``pitch``) laid onto a sphere ``width`` wide. Returns the sphere-sized layer and its weight:
    1 inside the picture, 0 outside, fading to 0 over ``feather`` picture pixels at its edge."""
    import numpy as np

    height = width // 2
    rows, cols = picture.shape[:2]
    lon = ((np.arange(width) + 0.5) / width - 0.5) * 2 * math.pi
    lat = (0.5 - (np.arange(height) + 0.5) / height) * math.pi
    lon_grid, lat_grid = np.meshgrid(lon, lat)
    world = np.stack(
        [
            np.cos(lat_grid) * np.sin(lon_grid),
            np.sin(lat_grid),
            np.cos(lat_grid) * np.cos(lon_grid),
        ],
        axis=-1,
    )
    camera = world @ _rotation(yaw, pitch)  # world to camera: the transpose of the rotation
    depth = camera[..., 2]
    front = depth > 1e-6
    safe = np.where(front, depth, 1.0)
    u = (camera[..., 0] / safe / math.tan(math.radians(hfov) / 2) + 1) / 2 * cols - 0.5
    v = (1 - camera[..., 1] / safe / math.tan(math.radians(vfov) / 2)) / 2 * rows - 0.5
    inside = front & (u >= -0.5) & (u <= cols - 0.5) & (v >= -0.5) & (v <= rows - 0.5)
    layer = _sample(picture, np.clip(u, 0, cols - 1), np.clip(v, 0, rows - 1), wrap=False)
    weight = inside.astype(np.float32)
    if feather > 0:
        edge = np.minimum.reduce([u + 0.5, cols - 0.5 - u, v + 0.5, rows - 0.5 - v])
        weight *= np.clip(edge / feather, 0, 1).astype(np.float32)
    return layer * weight[..., None], weight


def _grow(mask: NDArray[np.bool_], pixels: int) -> NDArray[np.bool_]:
    """``mask`` widened by ``pixels`` in every direction (a square dilation)."""
    grown = mask.copy()
    for _ in range(pixels):
        step = grown.copy()
        step[1:] |= grown[:-1]
        step[:-1] |= grown[1:]
        step[:, 1:] |= grown[:, :-1]
        step[:, :-1] |= grown[:, 1:]
        grown = step
    result: NDArray[np.bool_] = grown
    return result


def _box_blur(values: NDArray[np.float32], radius: int) -> NDArray[np.float32]:
    """Mean of the ``2 radius + 1`` square around each pixel, the edges repeated outward."""
    import numpy as np

    size = 2 * radius + 1
    padded = np.pad(values.astype(np.float64), radius, mode="edge")
    down = np.concatenate([np.zeros((1, padded.shape[1])), np.cumsum(padded, axis=0)])
    rows = down[size:] - down[:-size]
    across = np.concatenate([np.zeros((rows.shape[0], 1)), np.cumsum(rows, axis=1)], axis=1)
    result: NDArray[np.float32] = ((across[:, size:] - across[:, :-size]) / size**2).astype(
        np.float32
    )
    return result


# ---------------------------------------------------------------- prompts


def _trim_words(text: str, words: int) -> str:
    parts = text.split()
    return " ".join(parts[:words])


def _sentence(text: str) -> str:
    text = text.strip().rstrip(".")
    return f"{text}." if text else ""


def view_prompt(context: SceneContext, view: View) -> str:
    """The prompt for one view: what it looks at and the style first (CLIP reads 77 tokens),
    then what lies in its direction. With the reasoning model's ``Directions`` every view gets
    its own; the room's name goes only with the front view, where the photo shows that room:
    on the other views it made the model paint the bed or the sofa a second time."""
    outdoor = context.outdoor
    kind = "Outdoor photo" if outdoor else "Interior photo"
    style = (
        "photorealistic landscape photography, daylight, sharp"
        if outdoor
        else "photorealistic architectural photography, natural light, sharp"
    )
    directions: Directions | None = context.directions
    if view.facing == "below":
        lead = (
            "Looking straight down at the ground"
            if outdoor
            else "Looking straight down at the floor"
        )
    elif view.facing == "above":
        lead = (
            "Looking straight up at the open sky"
            if outdoor
            else "Looking straight up at the ceiling"
        )
    elif view.facing == "front" or directions is None:
        lead = f"{kind} of the {context.title}"
    else:
        lead = kind
    if directions is None:
        described = [context.surroundings, context.property_context]
    elif view.facing == "below":
        described = [directions.below]
    elif view.facing == "above":
        described = [directions.above]
    elif view.facing == "front":
        described = [directions.below, directions.above]
    else:
        aside = {"left": directions.left, "right": directions.right}.get(view.facing)
        described = [
            directions.behind if aside is None else aside,
            directions.below,
            directions.above,
        ]
    text = " ".join(_sentence(part) for part in described if part.strip())
    return _trim_words(f"{lead}, {style}. {text}", PROMPT_WORDS)


# ---------------------------------------------------------------- completing a sphere


def complete_sphere(
    photo: Image,
    *,
    hfov: float,
    pitch: float,
    width: int,
    context: SceneContext,
    inpaint: Inpainter,
    seed: int,
    views: tuple[View, ...] = VIEWS,
) -> NDArray[np.uint8]:
    """The equirectangular sphere (``width`` x ``width / 2``, RGB uint8) around ``photo``
    (RGB float 0..255, a rectilinear photo with horizontal field of view ``hfov``)."""
    import numpy as np

    blend = max(1, round(width / 360 * BLEND_DEG))

    # sphere holds colour times coverage (premultiplied); known holds the coverage, 0..1.
    rows, cols = photo.shape[:2]
    sphere, known = project_view(
        photo,
        width,
        yaw=0.0,
        pitch=pitch,
        hfov=hfov,
        vfov=photo_vfov(cols, rows, hfov),
        feather=4.0,
    )
    for number, view in enumerate(views):
        coverage = render_view(known[..., None], view)[..., 0]
        unknown = coverage < KNOWN
        if unknown.mean() < SKIP_UNKNOWN:
            continue
        seen = render_view(sphere, view) / np.maximum(coverage, 1e-6)[..., None]
        # Nothing known shows as mid grey: black would read as shadow to the model.
        shown = np.where((coverage > 0.05)[..., None], seen, 127.0)
        painted = inpaint(
            shown.clip(0, 255).astype(np.uint8),
            _grow(unknown, PHOTO_MASK_GROWTH if view.facing == "front" else MASK_GROWTH),
            view_prompt(context, view),
            NEGATIVE_PROMPT,
            seed + number,
        )
        layer, weight = project_view(
            painted.astype(np.float32),
            width,
            yaw=view.yaw,
            pitch=view.pitch,
            hfov=view.fov,
            vfov=view.fov,
            feather=EDGE_FEATHER,
        )
        colour = layer / np.maximum(weight, 1e-6)[..., None]
        # Known pixels along what was unknown fade into the view over ``blend`` pixels: the
        # model continued them in its own tones, and a hard edge there would show as a seam.
        solid = (known >= KNOWN).astype(np.float32)
        fade = (np.clip(2 * (1 - _box_blur(solid, blend)), 0, 1) * solid * weight).astype(
            np.float32
        )
        sphere = sphere * (1 - fade)[..., None] + colour * (known * fade)[..., None]
        # The view goes under what is known: it only fills the coverage still missing.
        sphere = sphere + layer * (1 - known)[..., None]
        known = known + weight * (1 - known)
    missing = float((known < 0.5).mean())
    if missing > 0.001:
        raise MediaError(f"{missing:.1%} of the sphere stayed unpainted; the view plan has a gap")
    straight = sphere / np.maximum(known, 1e-6)[..., None]
    result: NDArray[np.uint8] = np.rint(straight).clip(0, 255).astype(np.uint8)
    return result


# ---------------------------------------------------------------- the model


class DiffusersInpainter:
    """SDXL inpainting on the local CUDA GPU, loaded on first use. Within 6 GB of video
    memory: the UNet's weights are stored in 8-bit floats and widened layer by layer as it
    runs (in half precision its 4.9 GB plus the working memory overflow 6 GB, and the driver
    then spills into system memory, several times slower), the other parts wait in system
    memory until they are needed and the VAE works in tiles."""

    def __init__(self, model: str, vae: str, *, steps: int, guidance: float = 7.0) -> None:
        self.model = model
        self.vae = vae
        self.steps = steps
        self.guidance = guidance
        self._pipe: Any = None

    def _pipeline(self) -> Any:
        if self._pipe is not None:
            return self._pipe
        try:
            import torch
            from diffusers import AutoencoderKL, AutoPipelineForInpainting
        except ImportError as exc:
            raise MediaError(
                "panorama.generator is local but its packages are missing: run "
                "`uv sync --extra local-gpu`"
            ) from exc
        if not torch.cuda.is_available():
            raise MediaError("panorama.generator is local but PyTorch sees no CUDA GPU")
        started = time.perf_counter()
        vae = AutoencoderKL.from_pretrained(self.vae, torch_dtype=torch.float16)
        pipe = AutoPipelineForInpainting.from_pretrained(
            self.model, vae=vae, torch_dtype=torch.float16, variant="fp16"
        )
        pipe.unet.enable_layerwise_casting(
            storage_dtype=torch.float8_e4m3fn, compute_dtype=torch.float16
        )
        pipe.vae.enable_tiling()
        pipe.enable_model_cpu_offload()
        pipe.set_progress_bar_config(disable=True)
        log.info("local model %s loaded in %.1fs", self.model, time.perf_counter() - started)
        self._pipe = pipe
        return pipe

    def __call__(
        self,
        picture: NDArray[np.uint8],
        unknown: NDArray[np.bool_],
        prompt: str,
        negative: str,
        seed: int,
    ) -> NDArray[np.uint8]:
        """Paint one view. The GPU can run out of memory at any step, most often when the
        offload moves the next part of the model onto it (other programs use the card too):
        the view is then tried again after its memory was freed, up to ``OOM_ATTEMPTS``."""
        import gc

        import torch

        attempt = 1
        while True:
            try:
                return self._paint(picture, unknown, prompt, negative, seed)
            except (torch.OutOfMemoryError, torch.AcceleratorError) as exc:
                if "out of memory" not in str(exc):
                    raise
                if attempt == OOM_ATTEMPTS:
                    raise MediaError(
                        f"the GPU ran out of memory {OOM_ATTEMPTS} times painting one view; close "
                        "other programs that use it and run again (finished spheres are kept)"
                    ) from exc
                log.warning(
                    "the GPU ran out of memory (attempt %d of %d); freeing it and trying again",
                    attempt,
                    OOM_ATTEMPTS,
                )
                attempt += 1
                gc.collect()
            finally:
                # Blocks the last part of the model left cached: freed, the next part finds room
                # in one piece.
                torch.cuda.empty_cache()

    def _paint(
        self,
        picture: NDArray[np.uint8],
        unknown: NDArray[np.bool_],
        prompt: str,
        negative: str,
        seed: int,
    ) -> NDArray[np.uint8]:
        import numpy as np
        import torch
        from PIL import Image as PilImage

        pipe = self._pipeline()
        size = picture.shape[0]
        result = pipe(
            prompt=prompt,
            negative_prompt=negative,
            image=PilImage.fromarray(picture),
            mask_image=PilImage.fromarray((unknown * 255).astype(np.uint8)),
            height=size,
            width=size,
            num_inference_steps=self.steps,
            guidance_scale=self.guidance,
            strength=0.99,
            generator=torch.Generator(device="cpu").manual_seed(seed),
        ).images[0]
        painted: NDArray[np.uint8] = np.asarray(result.convert("RGB"), dtype=np.uint8)
        return painted


class LocalSphereGenerator:
    """Completes spheres around photos with a model on this machine's GPU (``VIEWS``)."""

    # Raise it when the views, the masks or the blending change: spheres made the old way are
    # then made again instead of being found in the cache.
    method = "views-4"

    def __init__(self, cfg: AppConfig, inpaint: Inpainter | None = None) -> None:
        settings = cfg.panorama
        self.cfg = cfg
        self.model = f"local:{settings.local_model}"
        self._inpaint = inpaint or DiffusersInpainter(
            settings.local_model, settings.local_vae, steps=settings.steps
        )

    def generate_sphere(
        self,
        photo: Path,
        context: SceneContext,
        *,
        hfov: float,
        pitch: float,
        width: int,
        seed: int,
    ) -> bytes:
        """The completed sphere around ``photo`` as PNG bytes, ``width`` x ``width / 2``."""
        import numpy as np
        from PIL import Image as PilImage

        with PilImage.open(photo) as opened:
            picture = opened.convert("RGB")
        # The sphere holds width / 360 pixels per degree; a sharper photo is reduced first so
        # bilinear sampling does not alias it (the real photo goes back on top at full size).
        target = max(64, round(hfov * width / 360 * 1.5))
        if picture.width > target:
            picture = picture.resize(
                (target, round(picture.height * target / picture.width)), PilImage.LANCZOS
            )
        started = time.perf_counter()
        sphere = complete_sphere(
            np.asarray(picture, dtype=np.float32),
            hfov=hfov,
            pitch=pitch,
            width=width,
            context=context,
            inpaint=self._inpaint,
            seed=seed,
        )
        log.info("local sphere for %s painted in %.1fs", photo.name, time.perf_counter() - started)
        buffer = io.BytesIO()
        PilImage.fromarray(sphere).save(buffer, format="PNG")
        return buffer.getvalue()
