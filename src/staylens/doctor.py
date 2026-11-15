"""``python -m staylens doctor``: is everything the pipeline needs present and signed in?

Each check answers one question and never changes anything. ``--probe`` additionally makes one
tiny real reasoning call, the only check that spends model usage.
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from staylens.app import App
from staylens.errors import StayLensError
from staylens.smart_app_control import explain, find_refusal

Status = Literal["ok", "warn", "fail"]
REPO_ROOT = Path(__file__).resolve().parents[2]
NEEDED_FILTERS = ("v360", "sendcmd", "drawtext", "xfade")
NATIVE_MODULES = ("pydantic_core", "greenlet", "yaml")
LOCAL_GPU_MIB = 6000  # SDXL inpainting in half precision, moved to the GPU part by part


@dataclass(frozen=True)
class Check:
    name: str
    status: Status
    detail: str


def _run(argv: list[str], *, cwd: Path | None = None, timeout: float = 60.0) -> tuple[int, str]:
    """(exit code, combined output); 127 when the program cannot be started."""
    executable = shutil.which(argv[0])
    if executable is None:
        return 127, f"{argv[0]} not found on PATH"
    try:
        proc = subprocess.run(
            [executable, *argv[1:]],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, str(exc)
    return proc.returncode, (proc.stdout + proc.stderr).strip()


def check_python() -> Check:
    version = platform.python_version()
    ok = (3, 12) <= sys.version_info[:2] < (3, 15)
    return Check("python", "ok" if ok else "fail", f"{version} on {platform.platform()}")


def check_native_modules() -> Check:
    import importlib

    for module in NATIVE_MODULES:
        try:
            importlib.import_module(module)
        except (ImportError, OSError) as exc:
            refusal = find_refusal(exc, module)
            detail = explain([refusal]) if refusal else f"{module}: {exc}"
            return Check("native modules", "fail", detail)
    return Check("native modules", "ok", ", ".join(NATIVE_MODULES) + " load")


def check_ffmpeg(app: App) -> Check:
    code, out = _run([app.cfg.tools.ffmpeg, "-hide_banner", "-filters"])
    if code != 0:
        return Check("ffmpeg", "fail", out.splitlines()[-1] if out else "cannot run ffmpeg")
    listed = {line.split()[1] for line in out.splitlines() if len(line.split()) > 2}
    missing = [name for name in NEEDED_FILTERS if name not in listed]
    if missing:
        return Check("ffmpeg", "fail", f"filters missing from this build: {', '.join(missing)}")
    if shutil.which(app.cfg.tools.ffprobe) is None:
        return Check("ffmpeg", "fail", "ffprobe not found on PATH")
    return Check("ffmpeg", "ok", f"filters {', '.join(NEEDED_FILTERS)} present; ffprobe found")


def check_browser(app: App) -> Check:
    from staylens.fetch.browser import BrowserSession

    try:
        with BrowserSession(app.cfg, headless=True) as session:
            version = session.context.browser.version if session.context.browser else "?"
    except StayLensError as exc:
        return Check("browser", "fail", str(exc))
    mode = "headless" if app.cfg.fetch.browser.headless else "visible window"
    return Check(
        "browser", "ok", f"{app.cfg.fetch.browser.channel} {version} ({mode} for scraping)"
    )


def check_github(app: App) -> Check:
    if shutil.which(app.cfg.tools.git) is None:
        return Check("github", "fail", "git not found on PATH")
    code, out = _run([app.cfg.tools.gh, "api", "user", "--jq", '.login + " " + .type'])
    if code != 0:
        return Check("github", "fail", f"gh is not signed in ({out.splitlines()[-1][:120]})")
    login, _, kind = out.partition(" ")
    owner = app.cfg.github.owner or login
    if owner.lower() != login.lower():
        return Check("github", "warn", f"signed in as {login}, but github.owner is {owner}")
    if kind != "User" and not app.cfg.github.allow_organization:
        return Check(
            "github", "fail", f"{login} is an {kind}; tour repositories need a personal account"
        )
    return Check(
        "github",
        "ok",
        f"{login} ({kind}); tour repositories: {owner}/{app.cfg.github.repo_prefix}<slug>",
    )


def check_node() -> Check:
    code, out = _run(["node", "--version"])
    if code != 0:
        return Check("node", "fail", "node not found (needed to build the tour viewer and deploy)")
    notes = [f"node {out}"]
    status: Status = "ok"
    for part in ("viewer", "edge"):
        if not (REPO_ROOT / part / "node_modules").is_dir():
            notes.append(f"{part}/node_modules missing (installed on first use)")
            status = "warn"
    return Check("node", status, "; ".join(notes))


def check_cloudflare(app: App) -> Check:
    from staylens.provision.edge import EdgeHost

    hosting = app.cfg.hosting
    if not hosting.base_domain:
        return Check("cloudflare", "warn", "hosting.base_domain is not set")
    edge = EdgeHost(app.cfg, app.workspace)
    installed = next(
        (d for d in (edge.deploy_dir, REPO_ROOT / "edge") if (d / "node_modules").is_dir()), None
    )
    if installed is None:
        return Check("cloudflare", "warn", "wrangler is not installed yet: run `edge login`")
    mode = edge.auth_mode()
    how = {
        "token": f"API token from {hosting.api_token_env}",
        "project": "this project's own sign-in",
        "global": "the machine-wide wrangler login",
    }[mode]
    try:
        edge.require_login()
        zone = edge.resolve_zone(installed)
    except StayLensError as exc:
        return Check("cloudflare", "fail", str(exc).removeprefix("[deploy] "))
    return Check(
        "cloudflare",
        "ok",
        f"{how}: zone {zone.name} in account {zone.account_name or zone.account_id}; "
        f"mode {hosting.mode}",
    )


def _in_hf_cache(repo: str) -> bool:
    """Whether the Hugging Face cache holds a download of ``repo``."""
    hub = os.environ.get("HF_HUB_CACHE")
    if hub is None:
        home = os.environ.get("HF_HOME")
        hub = str(Path(home) / "hub") if home else str(Path.home() / ".cache/huggingface/hub")
    snapshots = Path(hub) / f"models--{repo.replace('/', '--')}" / "snapshots"
    return snapshots.is_dir() and any(snapshots.iterdir())


def check_panorama(app: App) -> Check:
    """Can 360 spheres be generated? For the local generator: the extra's packages, an NVIDIA
    GPU with enough memory and the model weights (torch itself is not imported: slow)."""
    import importlib.util

    settings = app.cfg.panorama
    if not settings.enabled:
        return Check("panorama", "ok", "off: films and tours show the photos alone")
    if settings.generator == "workers_ai":
        if not app.cfg.hosting.base_domain:
            return Check("panorama", "warn", f"Workers AI {settings.model} needs base_domain")
        return Check(
            "panorama",
            "ok",
            f"Workers AI {settings.model} in the account of {app.cfg.hosting.base_domain}",
        )
    missing = [name for name in ("torch", "diffusers") if importlib.util.find_spec(name) is None]
    if missing:
        return Check(
            "panorama",
            "fail",
            f"generator local needs {' and '.join(missing)}: run `uv sync --extra local-gpu`",
        )
    code, out = _run(
        ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"]
    )
    name, _, memory = out.splitlines()[0].rpartition(",") if code == 0 and out else ("", "", "")
    if not memory.strip().isdigit():
        return Check("panorama", "fail", "generator local: no NVIDIA GPU answers nvidia-smi")
    status: Status = "ok"
    notes = [f"local {settings.local_model} on {name.strip()} ({memory.strip()} MiB)"]
    if int(memory) < LOCAL_GPU_MIB:
        status = "warn"
        notes.append("it needs about 6 GB of video memory")
    absent = [repo for repo in (settings.local_model, settings.local_vae) if not _in_hf_cache(repo)]
    if absent:
        notes.append(f"{', '.join(absent)} downloads on first use (about 7 GB)")
    return Check("panorama", status, "; ".join(notes))


class _Probe(BaseModel):
    ok: bool


def check_reasoning(app: App, *, probe: bool) -> Check:
    try:
        engine = app.engine
    except StayLensError as exc:
        return Check("reasoning", "fail", str(exc))
    if not engine.is_llm:
        return Check("reasoning", "warn", "no agent CLI found: deterministic templates are used")
    detail = f"{engine.backend_name}, model {engine.model_for('storyboard')}"
    if not probe:
        return Check("reasoning", "ok", f"{detail} (run with --probe for a real call)")
    try:
        result = engine.call("probe", "Answer with a JSON object only.", "Set ok to true.", _Probe)
    except StayLensError as exc:
        return Check("reasoning", "fail", f"{detail}: {exc}")
    return Check("reasoning", "ok", f"{detail}: answered ({result.model}, signed-in account)")


def check_sender(app: App) -> Check:
    missing = app.cfg.sender.missing()
    if missing:
        return Check(
            "sender", "fail", "set sender." + ", sender.".join(missing) + " in staylens.yaml"
        )
    return Check("sender", "ok", f"{app.cfg.sender.sender_name}, {app.cfg.sender.company_name}")


def check_mail(app: App) -> Check:
    mail = app.cfg.mail
    if mail.provider == "log":
        return Check("mail", "warn", "provider log: messages are written to the outbox, not sent")
    needed = {
        "resend": [mail.resend_api_key_env],
        "cloudflare": [mail.cloudflare_api_token_env],
        "smtp": [mail.smtp.password_env],
    }[mail.provider]
    unset = [name for name in needed if not os.environ.get(name)]
    if unset:
        return Check("mail", "fail", f"{mail.provider}: environment variable {unset[0]} is not set")
    if mail.provider == "cloudflare" and not mail.cloudflare_account_id:
        return Check("mail", "fail", "cloudflare: mail.cloudflare_account_id is not set")
    return Check(
        "mail", "ok", f"provider {mail.provider}, daily limit {app.cfg.outreach.daily_limit}"
    )


def run_checks(app: App, *, probe: bool = False) -> list[Check]:
    checks: list[Callable[[], Check]] = [
        check_python,
        check_native_modules,
        lambda: check_ffmpeg(app),
        lambda: check_browser(app),
        lambda: check_github(app),
        check_node,
        lambda: check_cloudflare(app),
        lambda: check_panorama(app),
        lambda: check_reasoning(app, probe=probe),
        lambda: check_sender(app),
        lambda: check_mail(app),
    ]
    return [check() for check in checks]
