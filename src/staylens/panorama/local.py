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

import contextlib
import io
import logging
import math
import multiprocessing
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
    # Pipe() gives a Connection, or on Windows a PipeConnection: both are this
    from multiprocessing.connection import _ConnectionBase as Connection
    from multiprocessing.process import BaseProcess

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
GPU_SHARE = 0.8  # of the card's memory PyTorch may take; the rest stays with the driver
NEGATIVE_PROMPT = (
    "people, person, text, watermark, logo, signature, frame, border, blurry, distorted, "
    "warped, fisheye, lowres, cartoon, painting, drawing"
)
# Around an outdoor photo the model still liked to build a room, the photo as its window.
OUTDOOR_NEGATIVE_PROMPT = (
    f"{NEGATIVE_PROMPT}, indoors, interior, room, ceiling, window frame, doorway"
)
# How far the model may move away from the pre-filled colours (1: ignores them entirely). At
# 0.9 it kept their blur and painted soft, detail-less lawns; at 0.97 they only steer the
# layout (sky above, ground below) and the detail is the model's own.
STRENGTH = 0.97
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


def _nearest_known(known: NDArray[np.bool_]) -> tuple[NDArray[np.int32], NDArray[np.int32]]:
    """Row and column of the known pixel nearest to each pixel (jump flooding: every pass
    looks ``step`` pixels away in eight directions, the step halving down to one)."""
    import numpy as np

    rows, cols = known.shape
    ys, xs = np.indices((rows, cols), dtype=np.int32)
    seed_y = np.where(known, ys, -1).astype(np.int32)
    seed_x = np.where(known, xs, -1).astype(np.int32)
    best = np.where(known, 0, np.iinfo(np.int64).max).astype(np.int64)
    step = 1 << (max(rows, cols) - 1).bit_length()
    while step >= 1:
        for dy in (-step, 0, step):
            for dx in (-step, 0, step):
                if (dy == 0 and dx == 0) or abs(dy) >= rows or abs(dx) >= cols:
                    continue
                # each pixel looks at the seed of the pixel (dy, dx) away from it
                near_y = np.full((rows, cols), -1, dtype=np.int32)
                near_x = np.full((rows, cols), -1, dtype=np.int32)
                to_rows = slice(max(-dy, 0), rows - max(dy, 0))
                to_cols = slice(max(-dx, 0), cols - max(dx, 0))
                from_rows = slice(max(dy, 0), rows - max(-dy, 0))
                from_cols = slice(max(dx, 0), cols - max(-dx, 0))
                near_y[to_rows, to_cols] = seed_y[from_rows, from_cols]
                near_x[to_rows, to_cols] = seed_x[from_rows, from_cols]
                distance = (ys - near_y).astype(np.int64) ** 2 + (xs - near_x).astype(np.int64) ** 2
                better = (near_y >= 0) & (distance < best)
                seed_y = np.where(better, near_y, seed_y)
                seed_x = np.where(better, near_x, seed_x)
                best = np.where(better, distance, best)
        step //= 2
    return seed_y, seed_x


def _fill(picture: Image, known: NDArray[np.bool_]) -> Image:
    """``picture`` with each unknown pixel given the colour of the nearest known one, blurred:
    the sky reaches up and the grass down. The model starts from these colours; from flat grey
    it framed the photo like a window in a room. Only the layout matters, so the nearest pixel
    is found on every fourth row and column (sixteen times less work) and the blur hides it."""
    import numpy as np

    if not known.any():
        return np.full_like(picture, 127.0)
    rows, cols = known.shape
    step = 4 if known[::4, ::4].any() else 1
    seed_y, seed_x = _nearest_known(known[::step, ::step])
    nearest = picture[::step, ::step][seed_y, seed_x]
    nearest = np.repeat(np.repeat(nearest, step, axis=0), step, axis=1)[:rows, :cols]
    radius = max(step, rows // 64)
    smooth = np.stack(
        [_box_blur(_box_blur(nearest[..., c], radius), radius) for c in range(3)], axis=-1
    )
    result: Image = np.where(known[..., None], picture, smooth).astype(np.float32)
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
        seen = (render_view(sphere, view) / np.maximum(coverage, 1e-6)[..., None]).astype(
            np.float32
        )
        shown = _fill(seen, coverage > 0.05)
        painted = inpaint(
            shown.clip(0, 255).astype(np.uint8),
            _grow(unknown, PHOTO_MASK_GROWTH if view.facing == "front" else MASK_GROWTH),
            view_prompt(context, view),
            OUTDOOR_NEGATIVE_PROMPT if context.outdoor else NEGATIVE_PROMPT,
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


class _Painter:
    """SDXL inpainting on the local CUDA GPU, loaded on first use. Within 6 GB of video
    memory: the UNet's weights are stored in 8-bit floats and widened layer by layer as it
    runs (in half precision its 4.9 GB plus the working memory overflow 6 GB, and the driver
    then spills into system memory, several times slower), the other parts wait in system
    memory until they are needed and the VAE works in tiles. PyTorch may take at most
    ``GPU_SHARE`` of the card, so the driver and other programs keep some."""

    def __init__(self, model: str, vae: str, *, steps: int, guidance: float) -> None:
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
        torch.cuda.set_per_process_memory_fraction(GPU_SHARE)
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

    def paint(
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
            strength=STRENGTH,
            generator=torch.Generator(device="cpu").manual_seed(seed),
        ).images[0]
        painted: NDArray[np.uint8] = np.asarray(result.convert("RGB"), dtype=np.uint8)
        # Blocks the last part of the model left cached: freed, the next part finds room in
        # one piece.
        torch.cuda.empty_cache()
        return painted


def _serve(
    connection: Connection[Any, Any], model: str, vae: str, steps: int, guidance: float
) -> None:
    """The child process that holds the model: paints the views it is sent until it gets
    None. After a CUDA error the GPU is unusable for the whole process (even freeing memory
    fails), so on any error it reports and ends; the parent starts a fresh one."""
    painter = _Painter(model, vae, steps=steps, guidance=guidance)
    while (request := connection.recv()) is not None:
        try:
            connection.send(("painted", painter.paint(*request)))
        except Exception as exc:
            status = "out of memory" if "out of memory" in str(exc) else "failed"
            connection.send((status, f"{type(exc).__name__}: {exc}"))
            return


# The child process's entry point: (connection, model, vae, steps, guidance).
Serve = Callable[["Connection[Any, Any]", str, str, int, float], None]


class DiffusersInpainter:
    """Paints views with ``_Painter`` in a child process (``serve``). The GPU runs out of
    memory now and then (other programs use the card too), and a process whose CUDA failed
    cannot use the GPU again: the child is then replaced by a fresh one and the view painted
    again, up to ``OOM_ATTEMPTS`` times. ``close`` ends the child and frees its memory."""

    def __init__(
        self,
        model: str,
        vae: str,
        *,
        steps: int,
        guidance: float = 7.0,
        serve: Serve = _serve,
    ) -> None:
        self.model = model
        self.vae = vae
        self.steps = steps
        self.guidance = guidance
        self._serve = serve
        self._process: BaseProcess | None = None
        self._connection: Connection[Any, Any] | None = None

    def __call__(
        self,
        picture: NDArray[np.uint8],
        unknown: NDArray[np.bool_],
        prompt: str,
        negative: str,
        seed: int,
    ) -> NDArray[np.uint8]:
        for attempt in range(1, OOM_ATTEMPTS + 1):
            connection = self._start()
            try:
                connection.send((picture, unknown, prompt, negative, seed))
                status, value = connection.recv()
            except (EOFError, OSError):
                status, value = "out of memory", "the model's process ended without an answer"
            if status == "painted":
                painted: NDArray[np.uint8] = value
                return painted
            self.close()
            if status != "out of memory":
                raise MediaError(f"painting a view failed: {value}")
            if attempt < OOM_ATTEMPTS:
                log.warning(
                    "the GPU ran out of memory (attempt %d of %d, %s); starting the model again",
                    attempt,
                    OOM_ATTEMPTS,
                    value,
                )
        raise MediaError(
            f"the GPU ran out of memory {OOM_ATTEMPTS} times painting one view; close other "
            "programs that use it and run again (finished spheres are kept)"
        )

    def _start(self) -> Connection[Any, Any]:
        if self._connection is None:
            context = multiprocessing.get_context("spawn")
            parent, child = context.Pipe()
            process = context.Process(
                target=self._serve,
                args=(child, self.model, self.vae, self.steps, self.guidance),
                name="staylens-local-model",
                daemon=True,
            )
            process.start()
            child.close()
            self._process, self._connection = process, parent
        return self._connection

    def close(self) -> None:
        """End the child process, if one runs."""
        if self._connection is not None:
            with contextlib.suppress(OSError):
                self._connection.send(None)
            self._connection.close()
        if self._process is not None:
            self._process.join(timeout=60)
            if self._process.is_alive():
                self._process.terminate()  # this process's own child, by its handle
                self._process.join(timeout=10)
        self._process = self._connection = None


class LocalSphereGenerator:
    """Completes spheres around photos with a model on this machine's GPU (``VIEWS``)."""

    # Raise it when the views, the masks or the blending change: spheres made the old way are
    # then made again instead of being found in the cache.
    method = "views-7"

    def __init__(self, cfg: AppConfig, inpaint: Inpainter | None = None) -> None:
        settings = cfg.panorama
        self.cfg = cfg
        self.model = f"local:{settings.local_model}"
        self._diffusers: DiffusersInpainter | None = None
        if inpaint is None:
            self._diffusers = DiffusersInpainter(
                settings.local_model, settings.local_vae, steps=settings.steps
            )
            inpaint = self._diffusers
        self._inpaint = inpaint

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
        try:
            sphere = complete_sphere(
                np.asarray(picture, dtype=np.float32),
                hfov=hfov,
                pitch=pitch,
                width=width,
                context=context,
                inpaint=self._inpaint,
                seed=seed,
            )
        finally:
            # The model process holds about 8 GB of memory and 3 GB of the GPU: freed between
            # spheres and while the films render; the next sphere starts it again (half a
            # minute).
            if self._diffusers is not None:
                self._diffusers.close()
        log.info("local sphere for %s painted in %.1fs", photo.name, time.perf_counter() - started)
        buffer = io.BytesIO()
        PilImage.fromarray(sphere).save(buffer, format="PNG")
        return buffer.getvalue()
