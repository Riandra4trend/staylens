"""Configuration: defaults < staylens.yaml < ``--set key.path=value`` overrides.

Secrets never live in the YAML file: the config names the environment variable that holds
each one (``mail.resend_api_key_env`` etc.) and ``secret()`` reads it at use time.
"""

from __future__ import annotations

import copy
import os
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import Field, model_validator

from staylens.errors import ConfigError
from staylens.schemas.common import Model
from staylens.schemas.outreach import ComplianceLevel

DEFAULT_CONFIG_NAME = "staylens.yaml"


class PathsConfig(Model):
    workspace: str = "workspace"


class ToolsConfig(Model):
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"
    git: str = "git"
    gh: str = "gh"
    npm: str = "npm"
    npx: str = "npx"


class BrowserConfig(Model):
    channel: Literal["chrome", "msedge", "chromium"] = Field(
        default="chrome",
        description="Installed browser to drive. chrome/msedge are signed system browsers; "
        "chromium needs `python -m playwright install chromium`",
    )
    headless: bool = Field(
        default=False,
        description="Agoda's result list stays empty in headless Chrome, so a visible window "
        "is the default",
    )
    profile_dir: str | None = Field(
        default=None,
        description="Persistent profile for assisted OTA messaging (you sign in once by hand); "
        "default <workspace>/browser-profile",
    )
    locale: str = "en-US"
    viewport_width: int = 1366
    viewport_height: int = 900
    nav_timeout_s: float = 60.0


class SkyScraperConfig(Model):
    """Optional rendered-page backend: a running SkyScraper API (POST /api/v1/scrape)."""

    enabled: bool = False
    base_url: str = "http://localhost:3002"
    api_key_env: str = "SKYSCRAPER_API_KEY"
    geo: str | None = None
    wait_ms: int = 3000
    timeout_s: float = 90.0


class FetchConfig(Model):
    user_agent: str = Field(
        default="Mozilla/5.0 (compatible; StayLens/0.1; +{website})",
        description="User-Agent for plain HTTP requests; {website} = sender.website",
    )
    timeout_s: float = 25.0
    min_interval_s: float = Field(default=2.0, description="Minimum gap between requests per host")
    jitter_s: float = Field(default=1.5, description="Random extra wait added to the gap")
    max_retries: int = Field(default=2, ge=0, le=5)
    breaker_failures: int = Field(default=4, description="Consecutive failures that pause a host")
    breaker_cooldown_s: float = 300.0
    respect_robots: bool = Field(
        default=True, description="Obey robots.txt when crawling property websites for contacts"
    )
    max_bytes: int = Field(default=4_000_000, description="Largest HTML body kept per page")
    browser: BrowserConfig = Field(default_factory=BrowserConfig)
    skyscraper: SkyScraperConfig = Field(default_factory=SkyScraperConfig)


class EnrichConfig(Model):
    max_pages: int = Field(default=6, ge=1, le=20, description="Pages read per property website")
    verify_mx: bool = Field(default=True, description="Drop addresses whose domain has no MX")
    lookup_website_on_maps: bool = Field(
        default=True,
        description="OTA listings carry no owner contact: look the property up on Google Maps "
        "to find its own website",
    )


class ScoringConfig(Model):
    luxury_price_usd: float = Field(default=250.0, description="Nightly price that scores full")
    min_photos: int = Field(default=8, description="Photos needed for a video and a tour")
    target_types: list[str] = Field(
        default_factory=lambda: ["villa", "apartment", "resort", "house"],
        description="Property types the offer is aimed at",
    )
    tier_a: float = 75.0
    tier_b: float = 60.0
    tier_c: float = 45.0


ReasoningBackendName = Literal["auto", "claude-code", "command", "template"]


class ClaudeCodeConfig(Model):
    executable: str | None = Field(default=None, description="None = auto-discover")
    model: str | None = "sonnet"
    effort: str | None = None
    timeout_s: float = 600.0
    allow_api_key: bool = Field(
        default=False,
        description="Pass ANTHROPIC_API_KEY through (pay-as-you-go). Off = subscription login only",
    )
    extra_args: list[str] = Field(default_factory=list)


class CommandConfig(Model):
    name: str = "command"
    argv: list[str] = Field(
        default_factory=list,
        description="Command template; placeholders {schema_file} {prompt_file} {model}",
    )
    prompt_via_stdin: bool = True
    timeout_s: float = 900.0
    model: str | None = None


class ReasoningConfig(Model):
    backend: ReasoningBackendName = Field(
        default="auto",
        description="auto = Claude Code when its CLI is found, otherwise the deterministic "
        "templates (no LLM)",
    )
    claude_code: ClaudeCodeConfig = Field(default_factory=ClaudeCodeConfig)
    command: CommandConfig = Field(default_factory=CommandConfig)
    task_models: dict[str, str] = Field(
        default_factory=dict, description="Per-task model override, e.g. {outreach_copy: haiku}"
    )
    vision: bool = Field(
        default=True,
        description="Let the reasoner look at a contact sheet of the photos (Claude Code only)",
    )
    max_calls_per_run: int = Field(
        default=60, description="Non-cached reasoning calls allowed in one command run"
    )
    max_prompt_chars_per_run: int = 600_000
    max_repair_attempts: int = 2
    cache: bool = True


class VideoConfig(Model):
    aspects: list[str] = Field(default_factory=lambda: ["16:9", "9:16"])
    sizes: dict[str, tuple[int, int]] = Field(
        default_factory=lambda: {"16:9": (1920, 1080), "9:16": (1080, 1920), "1:1": (1080, 1080)}
    )
    fps: int = Field(default=30, ge=12, le=60)
    max_photos: int = Field(default=16, ge=4, le=40, description="Photos downloaded per lead")
    min_photo_width: int = Field(default=1000, description="Smaller photos are skipped")
    teaser_shots: int = Field(default=5, ge=2, le=10)
    full_shots: int = Field(default=12, ge=3, le=30)
    assumed_hfov: float = Field(
        default=90.0,
        ge=40,
        le=120,
        description="Horizontal field of view assumed for listing photos (wide-angle interiors)",
    )
    view_hfov: float = Field(
        default=62.0, ge=30, le=100, description="Field of view of the virtual camera (16:9)"
    )
    pano_sweep_deg: float = Field(
        default=100.0,
        ge=20.0,
        le=360.0,
        description="How far the camera turns in a shot made from a 360 sphere",
    )
    transition_s: float = Field(default=0.6, ge=0.0, le=1.5)
    font_file: str | None = Field(default=None, description="TTF/OTF for titles; None = auto")
    watermark_text: str = "PREVIEW"
    music: str | None = Field(default=None, description="Licensed audio file to lay under")
    music_volume: float = Field(default=0.6, ge=0.0, le=1.0)
    crf: int = Field(default=20, ge=14, le=30, description="Quality of the delivered film")
    teaser_crf: int = Field(
        default=24,
        ge=14,
        le=32,
        description="Quality of the teaser on the preview page: about 10 MB instead of 16 MB "
        "for 20 seconds of 1080p, which loads faster and costs the Worker less per request",
    )
    preset: str = "medium"

    @model_validator(mode="after")
    def _check_aspects(self) -> VideoConfig:
        for aspect in self.aspects:
            if aspect not in self.sizes:
                raise ValueError(f"no output size configured for aspect {aspect!r}")
        return self


class TourBuildConfig(Model):
    default_flat_hfov: float = Field(default=90.0, ge=40, le=120)
    flat_long_edge: int = Field(default=2400, description="Photos are downscaled to this edge")
    pano_max_width: int = Field(default=6144, description="Largest full panorama width")
    thumb_width: int = 360
    jpeg_quality: int = Field(default=3, ge=2, le=8, description="ffmpeg -q:v (2 = best)")
    preview_scenes: int = Field(default=6, ge=2, le=20, description="Scenes in a preview tour")


class PanoramaConfig(Model):
    """Full 360 spheres made from single photos: an image model generates everything around
    the photo, and the real photo is put back on top at full resolution, so only the
    surroundings are generated."""

    enabled: bool = Field(
        default=True,
        description="Make the delivered film and the purchased tour from 360 spheres instead of "
        "the photos alone",
    )
    previews: bool = Field(
        default=False,
        description="Make preview pages (teaser and preview tour) from spheres too. With the "
        "default model a sphere costs about USD 0.08 of Workers AI, so about 0.4 per preview",
    )
    generator: Literal["workers_ai", "local"] = Field(
        default="workers_ai",
        description="workers_ai: `model` in the Cloudflare account that owns "
        "hosting.base_domain. local: `local_model` on this machine's NVIDIA GPU, view by view "
        "(needs `uv sync --extra local-gpu`, about 6 GB of video memory)",
    )
    model: str = Field(
        default="@cf/black-forest-labs/flux-2-dev",
        description="Workers AI model, run in the Cloudflare account that owns hosting.base_domain",
    )
    local_model: str = Field(
        default="diffusers/stable-diffusion-xl-1.0-inpainting-0.1",
        description="Hugging Face inpainting model for generator: local",
    )
    local_vae: str = Field(
        default="madebyollin/sdxl-vae-fp16-fix",
        description="Its VAE: the stock SDXL VAE overflows in half precision",
    )
    generate_width: int = Field(
        default=1920, ge=512, le=1920, description="Width of the generated sphere (2:1)"
    )
    steps: int = Field(default=25, ge=4, le=50)
    seed: int = 7
    output_width: int = Field(
        default=4096, ge=1024, le=8192, description="Width of the finished sphere (2:1)"
    )
    timeout_s: float = Field(default=300.0, ge=30.0)
    disclose: bool = Field(
        default=True,
        description="The tour says on every generated scene that only the photo area is real",
    )


class SenderConfig(Model):
    """Who the outreach comes from. Every email names these, so they must be real."""

    company_name: str = ""
    sender_name: str = ""
    email_from: str = Field(default="", description="From address on a domain with SPF and DKIM")
    reply_to: str = ""
    postal_address: str = Field(default="", description="Physical mailing address (CAN-SPAM)")
    website: str = ""
    phone: str = ""

    def missing(self) -> list[str]:
        required = ("company_name", "sender_name", "email_from", "postal_address")
        return [name for name in required if not getattr(self, name).strip()]


class OfferConfig(Model):
    name: str
    price: float = Field(ge=0)
    currency: str = "USD"
    blurb: str = ""


class OffersConfig(Model):
    video: OfferConfig = Field(
        default_factory=lambda: OfferConfig(
            name="Overview video",
            price=200,
            blurb="A 30-45 second look-around film of the property in landscape and portrait, "
            "ready for listings, Reels and ads.",
        )
    )
    tour: OfferConfig = Field(
        default_factory=lambda: OfferConfig(
            name="Virtual tour",
            price=300,
            blurb="A walk-through tour on its own web address: guests move from room to room, "
            "look around and book from inside the tour.",
        )
    )


class OutreachConfig(Model):
    require_approval: bool = Field(
        default=True, description="Only messages a person approved are ever sent"
    )
    daily_limit: int = Field(default=20, ge=0, description="Emails per rolling 24 hours; 0 stops")
    per_domain_daily_limit: int = Field(default=1, ge=1)
    min_delay_s: float = 45.0
    max_delay_s: float = 120.0
    send_window_start: int = Field(default=9, ge=0, le=23, description="Recipient local hour")
    send_window_end: int = Field(default=17, ge=1, le=24)
    send_weekdays: list[int] = Field(
        default_factory=lambda: [0, 1, 2, 3, 4], description="0 = Monday"
    )
    market_overrides: dict[str, ComplianceLevel] = Field(
        default_factory=dict,
        description="Your own legal assessment per country code, e.g. {SA: caution}",
    )
    preview_ttl_days: int = Field(default=21, ge=1, description="Preview pages expire after this")
    html: bool = Field(default=True, description="Send an HTML part with the preview poster")
    min_tier: Literal["A", "B", "C", "D"] = Field(
        default="B", description="Lowest lead tier that gets media and a draft"
    )

    @model_validator(mode="after")
    def _check_window(self) -> OutreachConfig:
        if self.send_window_end <= self.send_window_start:
            raise ValueError("send_window_end must be after send_window_start")
        if self.max_delay_s < self.min_delay_s:
            raise ValueError("max_delay_s must not be below min_delay_s")
        return self


class SmtpConfig(Model):
    host: str = ""
    port: int = 587
    username: str = ""
    password_env: str = "SMTP_PASSWORD"
    starttls: bool = True


class MailConfig(Model):
    provider: Literal["log", "resend", "cloudflare", "smtp"] = Field(
        default="log", description="log writes .eml files to <workspace>/outbox and sends nothing"
    )
    resend_api_key_env: str = "RESEND_API_KEY"
    cloudflare_account_id: str = ""
    cloudflare_api_token_env: str = "CLOUDFLARE_API_TOKEN"
    smtp: SmtpConfig = Field(default_factory=SmtpConfig)


class HostingConfig(Model):
    """Cloudflare Worker that serves previews and purchased tours from static assets."""

    base_domain: str = Field(default="", description="Tours live at <slug>.<base_domain>")
    previews_label: str = Field(
        default="view", description="Previews live at <previews_label>.<base_domain>/<token>/"
    )
    mode: Literal["custom_domain", "wildcard"] = Field(
        default="custom_domain",
        description="custom_domain attaches each tour host to the Worker (works with a wrangler "
        "login alone). wildcard relies on one proxied *.<base_domain> DNS record and a "
        "wildcard route, so going live needs no per-tour change at Cloudflare",
    )
    worker_name: str = "staylens-edge"
    account_id: str = Field(
        default="",
        description="Optional pin. Deploys always go to the account that owns the zone; with "
        "this set they are refused unless that account is this one",
    )
    login: Literal["project", "global"] = Field(
        default="project",
        description="project keeps a Cloudflare sign-in of its own for this base domain "
        "(`python -m staylens edge login`), so deploys never go to whichever account the "
        "machine-wide `wrangler login` points at. global uses that machine-wide login",
    )
    api_token_env: str = Field(
        default="STAYLENS_CLOUDFLARE_API_TOKEN",
        description="When this environment variable holds a Cloudflare API token, deploys use "
        "it instead of any login (set account_id as well)",
    )
    passthrough_unknown_hosts: bool = Field(
        default=True,
        description="wildcard mode on a shared domain: hosts that are not tours go on to "
        "whatever served them before, instead of a 404",
    )
    max_files: int = Field(default=18_000, description="Static asset files per Worker version")
    verify_timeout_s: float = 600.0

    @property
    def previews_host(self) -> str:
        return f"{self.previews_label}.{self.base_domain}" if self.base_domain else ""


class GithubConfig(Model):
    owner: str = Field(default="", description="Empty = the account `gh` is signed in to")
    allow_organization: bool = Field(
        default=False, description="Tour repositories belong in a personal account by default"
    )
    repo_prefix: str = "staylens-tour-"
    private: bool = True
    author_name: str = ""
    author_email: str = ""


class AppConfig(Model):
    paths: PathsConfig = Field(default_factory=PathsConfig)
    tools: ToolsConfig = Field(default_factory=ToolsConfig)
    fetch: FetchConfig = Field(default_factory=FetchConfig)
    enrich: EnrichConfig = Field(default_factory=EnrichConfig)
    scoring: ScoringConfig = Field(default_factory=ScoringConfig)
    reasoning: ReasoningConfig = Field(default_factory=ReasoningConfig)
    video: VideoConfig = Field(default_factory=VideoConfig)
    tour: TourBuildConfig = Field(default_factory=TourBuildConfig)
    sender: SenderConfig = Field(default_factory=SenderConfig)
    offers: OffersConfig = Field(default_factory=OffersConfig)
    outreach: OutreachConfig = Field(default_factory=OutreachConfig)
    mail: MailConfig = Field(default_factory=MailConfig)
    hosting: HostingConfig = Field(default_factory=HostingConfig)
    github: GithubConfig = Field(default_factory=GithubConfig)
    panorama: PanoramaConfig = Field(default_factory=PanoramaConfig)

    @property
    def workspace_dir(self) -> Path:
        return Path(self.paths.workspace).expanduser().resolve()

    @property
    def http_user_agent(self) -> str:
        website = self.sender.website.strip() or "https://github.com/"
        return self.fetch.user_agent.replace("{website}", website)


ENV_FILE_NAME = ".env"
_ENV_LINE = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")


def load_env_file(path: Path) -> list[str]:
    """Read ``KEY=value`` lines into the environment and return the names that were set. A
    variable that already exists in the environment wins, so a shell can always override the
    file. Quotes around a value are removed; blank lines, ``#`` comments and names without a
    value are skipped."""
    if not path.is_file():
        return []
    loaded: list[str] = []
    for number, raw in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = _ENV_LINE.match(line)
        if match is None:
            raise ConfigError(f"{path}:{number}: expected NAME=value")
        name, value = match.group(1), match.group(2).strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if value and name not in os.environ:
            os.environ[name] = value
            loaded.append(name)
    return loaded


def secret(env_name: str, purpose: str) -> str:
    """Value of the environment variable ``env_name``; ConfigError naming it when unset."""
    value = os.environ.get(env_name, "").strip()
    if not value:
        raise ConfigError(f"{purpose} needs the environment variable {env_name}")
    return value


class _PlainLoader(yaml.SafeLoader):
    """YAML without two YAML 1.1 surprises that bite this config: base-60 numbers (an aspect
    ratio ``16:9`` would load as the integer 969) and yes/no/on/off booleans (the country code
    ``NO`` would load as False)."""


_PlainLoader.yaml_implicit_resolvers = {
    first: [
        (tag, pattern)
        for tag, pattern in resolvers
        if tag not in ("tag:yaml.org,2002:int", "tag:yaml.org,2002:float", "tag:yaml.org,2002:bool")
    ]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_PlainLoader.add_implicit_resolver(
    "tag:yaml.org,2002:bool", re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"), list("tTfF")
)
_PlainLoader.add_implicit_resolver(
    "tag:yaml.org,2002:int", re.compile(r"^[-+]?(?:0|[1-9][0-9_]*)$"), list("-+0123456789")
)
_PlainLoader.add_implicit_resolver(
    "tag:yaml.org,2002:float",
    re.compile(r"^[-+]?(?:[0-9][0-9_]*\.[0-9_]*|\.[0-9_]+)(?:[eE][-+]?[0-9]+)?$"),
    list("-+0123456789."),
)


def load_yaml(text: str) -> Any:
    return yaml.load(text, Loader=_PlainLoader)


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge ``override`` into a copy of ``base`` (lists are replaced)."""
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def parse_set_options(items: list[str]) -> dict[str, Any]:
    """``["outreach.daily_limit=5", "mail.provider=resend"]`` -> nested override dict.
    Values are parsed as YAML (numbers, booleans, lists); ``#...`` stays text."""
    out: dict[str, Any] = {}
    for item in items:
        key, sep, raw = item.partition("=")
        if not sep or not key.strip():
            raise ConfigError(f"--set expects key.path=value, got {item!r}")
        value: Any
        if raw.startswith("#"):
            value = raw
        else:
            try:
                value = load_yaml(raw) if raw else ""
            except yaml.YAMLError:
                value = raw
        node = out
        parts = [p for p in key.strip().split(".") if p]
        for part in parts[:-1]:
            node = node.setdefault(part, {})
            if not isinstance(node, dict):
                raise ConfigError(f"--set {item!r} conflicts with another --set value")
        node[parts[-1]] = value
    return out


def read_yaml(path: Path) -> dict[str, Any]:
    try:
        data = load_yaml(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must contain a mapping at the top level")
    return data


def load_config(
    config_path: Path | None = None, overrides: dict[str, Any] | None = None
) -> AppConfig:
    data: dict[str, Any] = {}
    if config_path is None and Path(DEFAULT_CONFIG_NAME).is_file():
        config_path = Path(DEFAULT_CONFIG_NAME)
    if config_path is not None:
        data = deep_merge(data, read_yaml(config_path))
    if overrides:
        data = deep_merge(data, overrides)
    try:
        return AppConfig.model_validate(data)
    except ValueError as exc:
        raise ConfigError(f"invalid configuration: {exc}") from exc
