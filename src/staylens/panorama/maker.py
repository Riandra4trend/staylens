"""Make (or reuse) the 360 sphere for one photo.

Files live in ``<root>/panoramas``:

- ``<key>.jpg``, the finished sphere, and ``<key>.json``, its ``LocalPanorama``. The key hashes
  everything that shapes the result: the photo's bytes, its field of view and pitch, the
  prompt, the model and its settings, the output width and ``COMPOSE_VERSION``.
- ``<generation key>.generated.png``: the model's raw answer. Its key leaves out what only the
  compositing uses (output width, ``COMPOSE_VERSION``), so a new output size or a change to
  ``compose_sphere`` recomposes from the stored image instead of paying for a new generation.
"""

from __future__ import annotations

import logging
import time
from dataclasses import asdict
from pathlib import Path

from staylens.config import AppConfig
from staylens.errors import MediaError
from staylens.media.ffmpeg import probe_image, run_ffmpeg
from staylens.panorama.canvas import make_canvas, photo_vfov
from staylens.panorama.compose import compose_sphere
from staylens.panorama.generator import Generator, SphereGenerator
from staylens.panorama.prompt import SceneContext, panorama_prompt
from staylens.schemas.media import LocalPanorama, LocalPhoto
from staylens.storage.io import canonical_json, read_json, sha256_file, sha256_text, write_json

log = logging.getLogger(__name__)

PANORAMA_DIR = "panoramas"
COMPOSE_VERSION = 1  # part of every sphere key: raise it when compose_sphere changes
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
IMAGE_EXTENSIONS = {b"\xff\xd8\xff": ".jpg", b"RIFF": ".webp"}


class PanoramaMaker:
    def __init__(self, cfg: AppConfig, generator: Generator | SphereGenerator) -> None:
        self.cfg = cfg
        self.generator = generator

    def make(
        self,
        photo: LocalPhoto,
        root: Path,
        context: SceneContext,
        *,
        hfov: float | None = None,
        pitch: float = 0.0,
    ) -> LocalPanorama:
        """The sphere for ``photo`` (its path relative to ``root``), generated unless an
        identical one is already in ``root/panoramas``."""
        source = root / photo.path
        if not source.is_file():
            raise MediaError(f"photo {photo.index} is missing on disk: {source}")
        settings = self.cfg.panorama
        hfov = self.cfg.video.assumed_hfov if hfov is None else hfov
        prompt = panorama_prompt(context)
        generation: dict[str, object] = {
            "photo": sha256_file(source),
            "hfov": round(hfov, 4),
            "pitch": round(pitch, 4),
            "prompt": prompt,
            "model": self.generator.model,
            "generate_width": settings.generate_width,
            "steps": settings.steps,
            "seed": settings.seed,
        }
        if isinstance(self.generator, SphereGenerator):
            generation["method"] = self.generator.method
        if context.directions is not None:  # the per-view prompts are made from them
            generation["directions"] = asdict(context.directions)
        generation_key = sha256_text(canonical_json(generation))[:24]
        key = sha256_text(
            canonical_json(
                {
                    **generation,
                    "output_width": settings.output_width,
                    "compose": COMPOSE_VERSION,
                }
            )
        )[:24]
        out_dir = root / PANORAMA_DIR
        sphere = out_dir / f"{key}.jpg"
        record = out_dir / f"{key}.json"
        if sphere.is_file() and record.is_file():
            cached = LocalPanorama.model_validate(read_json(record))
            log.info("sphere for photo %d: cached (%s)", photo.index, key)
            return cached.model_copy(update={"photo": photo.index})

        out_dir.mkdir(parents=True, exist_ok=True)
        generated = out_dir / f"{generation_key}.generated.png"
        started = time.perf_counter()
        fresh = not generated.is_file()
        if fresh:
            self._generate(source, generated, prompt, context, hfov=hfov, pitch=pitch)
        generated_s = time.perf_counter() - started
        partial = out_dir / f"{key}.partial.jpg"
        compose_sphere(
            generated,
            source,
            partial,
            hfov=hfov,
            pitch=pitch,
            output_width=settings.output_width,
            cfg=self.cfg,
        )
        partial.replace(sphere)
        info = probe_image(self.cfg.tools.ffprobe, source)
        panorama = LocalPanorama(
            photo=photo.index,
            path=f"{PANORAMA_DIR}/{sphere.name}",
            width=settings.output_width,
            height=settings.output_width // 2,
            photo_hfov=hfov,
            photo_vfov=photo_vfov(info.width, info.height, hfov),
            photo_yaw=0.0,
            photo_pitch=pitch,
            model=self.generator.model,
            prompt=prompt,
        )
        write_json(record, panorama.model_dump(mode="json"))
        log.info(
            "sphere for photo %d: %s in %.1fs, composed at %dx%d in %.1fs (%s)",
            photo.index,
            f"generated by {self.generator.model}" if fresh else "reused generated image",
            generated_s,
            panorama.width,
            panorama.height,
            time.perf_counter() - started - generated_s,
            key,
        )
        return panorama

    def _generate(
        self,
        source: Path,
        target: Path,
        prompt: str,
        context: SceneContext,
        *,
        hfov: float,
        pitch: float,
    ) -> None:
        """Ask the model for the sphere around ``source`` and store its answer as PNG."""
        settings = self.cfg.panorama
        if isinstance(self.generator, SphereGenerator):
            # It writes its own prompts per view from the context; ``prompt`` (same context)
            # still keys the cache.
            image = self.generator.generate_sphere(
                source,
                context,
                hfov=hfov,
                pitch=pitch,
                width=settings.generate_width,
                seed=settings.seed,
            )
        else:
            canvas = target.with_name(f"{target.name}.canvas.png")
            try:
                make_canvas(source, canvas, hfov=hfov, pitch=pitch, cfg=self.cfg)
                image = self.generator.generate(
                    canvas.read_bytes(),
                    prompt,
                    width=settings.generate_width,
                    height=settings.generate_width // 2,
                    seed=settings.seed,
                    steps=settings.steps,
                )
            finally:
                canvas.unlink(missing_ok=True)
        if image.startswith(PNG_MAGIC):
            partial = target.with_name(f"{target.name}.partial")
            partial.write_bytes(image)
            partial.replace(target)
            return
        extension = next(
            (ext for magic, ext in IMAGE_EXTENSIONS.items() if image.startswith(magic)), None
        )
        if extension is None:
            raise MediaError(f"{self.generator.model} answered with an unknown image format")
        # The model's own encoding (JPEG for FLUX.2) is converted once, losslessly from here on.
        answer = target.with_name(f"{target.name}.answer{extension}")
        partial = target.with_name(f"{target.name}.partial.png")
        try:
            answer.write_bytes(image)
            run_ffmpeg(
                self.cfg.tools.ffmpeg,
                ["-i", answer.name, "-frames:v", "1", "-update", "1", partial.name],
                cwd=target.parent,
            )
            partial.replace(target)
        finally:
            answer.unlink(missing_ok=True)
            partial.unlink(missing_ok=True)
