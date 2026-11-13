"""Locate the officially distributed Claude Code CLI (never modified, never re-implemented).

Search order: explicit config path -> PATH -> standard per-user install locations (native
installer, IDE-extension bundled binaries).
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path


def _home() -> Path:
    return Path(os.environ.get("USERPROFILE") or Path.home())


def _newest(paths: list[Path]) -> Path | None:
    existing = [p for p in paths if p.is_file()]
    if not existing:
        return None
    return max(existing, key=lambda p: p.stat().st_mtime)


def find_claude(configured: str | None) -> Path | None:
    if configured:
        path = Path(configured).expanduser()
        if path.is_file():
            return path
        which = shutil.which(configured)
        return Path(which) if which else None
    which = shutil.which("claude")
    if which and not which.lower().endswith((".cmd", ".bat", ".ps1")):
        return Path(which)
    home = _home()
    candidates = [home / ".local" / "bin" / "claude.exe", home / ".local" / "bin" / "claude"]
    for ide in (".vscode", ".vscode-insiders", ".cursor", ".windsurf"):
        candidates += list(
            (home / ide / "extensions").glob(
                "anthropic.claude-code-*/resources/native-binary/claude*"
            )
        )
    return _newest([c for c in candidates if c.suffix.lower() in {".exe", ""}])
