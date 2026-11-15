"""PanoramaMaker: files, cache and reuse of the generated image, with a fake model."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from staylens.config import AppConfig, load_config
from staylens.errors import MediaError
from staylens.media.ffmpeg import probe_image
from staylens.panorama.maker import PanoramaMaker
from staylens.panorama.prompt import SceneContext, panorama_prompt
from staylens.schemas.media import LocalPanorama, LocalPhoto

pytestmark = pytest.mark.media

CONTEXT = SceneContext(title="Main bedroom", outdoor=False, surroundings="a wardrobe")


class FakeGenerator:
    model = "@cf/test/fake"

    def __init__(self, image: bytes) -> None:
        self.image = image
        self.calls: list[dict[str, object]] = []

    def generate(
        self, canvas_png: bytes, prompt: str, *, width: int, height: int, seed: int, steps: int
    ) -> bytes:
        assert canvas_png.startswith(b"\x89PNG")
        self.calls.append(
            {"prompt": prompt, "width": width, "height": height, "seed": seed, "steps": steps}
        )
        return self.image


class FakeSphereGenerator:
    """Paints the sphere from the photo file itself, as the local generator does."""

    model = "local:test/fake"
    method = "views-1"

    def __init__(self, image: bytes) -> None:
        self.image = image
        self.calls: list[tuple[Path, SceneContext, dict[str, float]]] = []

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
        self.calls.append(
            (photo, context, {"hfov": hfov, "pitch": pitch, "width": width, "seed": seed})
        )
        return self.image


def config(output_width: int = 1024) -> AppConfig:
    return load_config(
        None,
        {"panorama": {"generate_width": 512, "output_width": output_width, "steps": 8}},
    )


@pytest.fixture
def root(tmp_path: Path, make_image: Callable[..., Path]) -> Path:
    make_image(tmp_path / "photos" / "00.jpg", 400, 300)
    return tmp_path


@pytest.fixture
def answer(tmp_path: Path, make_image: Callable[..., Path]) -> Callable[[str], bytes]:
    """``answer(ext)``: a 2:1 picture in the given format, as the model would send it."""

    def make(ext: str) -> bytes:
        return make_image(tmp_path / "answers" / f"sphere{ext}", 512, 256).read_bytes()

    return make


PHOTO = LocalPhoto(index=3, path="photos/00.jpg", url="https://x.test/0.jpg", width=400, height=300)


def test_makes_the_sphere_and_reuses_it(root: Path, answer: Callable[[str], bytes]) -> None:
    fake = FakeGenerator(answer(".png"))
    maker = PanoramaMaker(config(), fake)
    pano = maker.make(PHOTO, root, CONTEXT)

    assert len(fake.calls) == 1
    assert fake.calls[0] == {
        "prompt": panorama_prompt(CONTEXT),
        "width": 512,
        "height": 256,
        "seed": 7,
        "steps": 8,
    }
    key = Path(pano.path).stem
    assert pano.path == f"panoramas/{key}.jpg"
    assert len(key) == 24
    assert (pano.photo, pano.width, pano.height) == (3, 1024, 512)
    assert pano.photo_hfov == 90.0
    assert pano.photo_vfov == pytest.approx(73.74, abs=0.01)
    assert (pano.photo_yaw, pano.photo_pitch) == (0.0, 0.0)
    assert pano.model == "@cf/test/fake"
    assert pano.prompt == panorama_prompt(CONTEXT)
    info = probe_image("ffprobe", root / pano.path)
    assert (info.width, info.height) == (1024, 512)
    stored = LocalPanorama.model_validate_json((root / "panoramas" / f"{key}.json").read_text())
    assert stored == pano
    assert len(list((root / "panoramas").glob("*.generated.png"))) == 1
    leftovers = [p.name for p in (root / "panoramas").iterdir()]
    assert sorted(leftovers) == sorted(
        [f"{key}.jpg", f"{key}.json", next(iter((root / "panoramas").glob("*.generated.png"))).name]
    )

    again = PanoramaMaker(config(), fake).make(PHOTO, root, CONTEXT)
    assert again == pano
    assert len(fake.calls) == 1


def test_a_sphere_generator_paints_from_the_photo_itself(
    root: Path, answer: Callable[[str], bytes]
) -> None:
    fake = FakeSphereGenerator(answer(".png"))
    pano = PanoramaMaker(config(), fake).make(PHOTO, root, CONTEXT, hfov=80.0, pitch=-5.0)

    settings = {"hfov": 80.0, "pitch": -5.0, "width": 512, "seed": 7}
    assert fake.calls == [(root / "photos" / "00.jpg", CONTEXT, settings)]
    assert pano.model == "local:test/fake"
    assert (pano.width, pano.height) == (1024, 512)
    assert sorted(p.suffix for p in (root / "panoramas").iterdir()) == [".jpg", ".json", ".png"]

    # The same photo painted another way is another sphere, not the cached one.
    fake.method = "views-2"
    repainted = PanoramaMaker(config(), fake).make(PHOTO, root, CONTEXT, hfov=80.0, pitch=-5.0)
    assert len(fake.calls) == 2 and repainted.path != pano.path

    # So is a sphere of the Workers AI model for the same photo.
    other = PanoramaMaker(config(), FakeGenerator(answer(".png")))
    assert other.make(PHOTO, root, CONTEXT, hfov=80.0, pitch=-5.0).path != pano.path


def test_other_surroundings_make_a_new_sphere(root: Path, answer: Callable[[str], bytes]) -> None:
    fake = FakeGenerator(answer(".png"))
    maker = PanoramaMaker(config(), fake)
    first = maker.make(PHOTO, root, CONTEXT)
    other = SceneContext(title="Main bedroom", outdoor=False, surroundings="a balcony door")
    second = maker.make(PHOTO, root, other)
    assert len(fake.calls) == 2
    assert first.path != second.path


def test_other_hfov_or_pitch_make_a_new_sphere(root: Path, answer: Callable[[str], bytes]) -> None:
    fake = FakeGenerator(answer(".png"))
    maker = PanoramaMaker(config(), fake)
    maker.make(PHOTO, root, CONTEXT)
    wide = maker.make(PHOTO, root, CONTEXT, hfov=100.0)
    tilted = maker.make(PHOTO, root, CONTEXT, pitch=-10.0)
    assert len(fake.calls) == 3
    assert wide.photo_hfov == 100.0
    assert tilted.photo_pitch == -10.0


def test_new_output_size_recomposes_without_generating(
    root: Path, answer: Callable[[str], bytes]
) -> None:
    fake = FakeGenerator(answer(".png"))
    small = PanoramaMaker(config(1024), fake).make(PHOTO, root, CONTEXT)
    large = PanoramaMaker(config(2048), fake).make(PHOTO, root, CONTEXT)
    assert len(fake.calls) == 1
    assert small.path != large.path
    assert (large.width, large.height) == (2048, 1024)


def test_jpeg_answer_is_stored_as_png(root: Path, answer: Callable[[str], bytes]) -> None:
    fake = FakeGenerator(answer(".jpg"))
    PanoramaMaker(config(), fake).make(PHOTO, root, CONTEXT)
    (generated,) = (root / "panoramas").glob("*.generated.png")
    assert generated.read_bytes().startswith(b"\x89PNG")
    assert probe_image("ffprobe", generated).codec == "png"


def test_unknown_answer_format_is_an_error(root: Path) -> None:
    fake = FakeGenerator(b"GIF89a not supported")
    with pytest.raises(MediaError, match="unknown image format"):
        PanoramaMaker(config(), fake).make(PHOTO, root, CONTEXT)
    assert not list((root / "panoramas").glob("*.generated.png"))


def test_missing_photo_is_an_error(tmp_path: Path) -> None:
    fake = FakeGenerator(b"")
    with pytest.raises(MediaError, match="missing on disk"):
        PanoramaMaker(config(), fake).make(PHOTO, tmp_path, CONTEXT)
    assert fake.calls == []
