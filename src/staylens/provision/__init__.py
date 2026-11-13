"""Tour provisioning: an order becomes a private repository and a live site on the edge Worker.

This package module holds the one thing its submodules share: the command-runner port. Every
external program (`gh`, `git`, `npm`, `npx wrangler`) is started through a ``CommandRunner``
callable, so tests substitute a fake and nothing in the package calls ``subprocess`` directly.
The submodules are imported by name (``staylens.provision.runner`` etc.); nothing is re-exported
here, which keeps the import graph free of cycles.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from staylens.errors import ProvisionError, ToolNotFoundError

COMMAND_TIMEOUT_S = 1800.0


@dataclass(frozen=True)
class CommandResult:
    code: int
    stdout: str
    stderr: str

    @property
    def output(self) -> str:
        """stdout and stderr joined, for error messages and logs."""
        return "\n".join(part.strip() for part in (self.stdout, self.stderr) if part.strip())


# (argv, working directory, environment changes) -> result. A value of None removes the
# variable from the child's environment. Must not raise for a non-zero exit: callers decide
# what a failure means.
EnvChanges = Mapping[str, str | None]
CommandRunner = Callable[[Sequence[str], Path | None, EnvChanges | None], CommandResult]
# The same for programs the operator talks to (a sign-in): they keep the terminal, and only
# the exit code comes back.
InteractiveRunner = Callable[[Sequence[str], Path | None, EnvChanges | None], int]


def child_environment(changes: EnvChanges | None) -> dict[str, str] | None:
    """This process's environment with ``changes`` applied; None when there are none."""
    if not changes:
        return None
    env = dict(os.environ)
    for name, value in changes.items():
        if value is None:
            env.pop(name, None)
        else:
            env[name] = value
    return env


def _resolve(program: str) -> str:
    """On Windows `npm`, `npx` and often `gh` are .cmd shims that only start when named by
    their full path."""
    found = shutil.which(program)
    if found is not None:
        return found
    if not Path(program).is_file():
        raise ToolNotFoundError(f"{program!r} was not found on PATH")
    return program


def run_command(
    argv: Sequence[str], cwd: Path | None = None, env: EnvChanges | None = None
) -> CommandResult:
    """The real runner: output is captured and the program gets no terminal."""
    try:
        proc = subprocess.run(
            [_resolve(argv[0]), *argv[1:]],
            cwd=cwd,
            env=child_environment(env),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=COMMAND_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ProvisionError(
            Path(argv[0]).stem, f"{argv[0]} did not finish within {COMMAND_TIMEOUT_S:.0f} s"
        ) from exc
    return CommandResult(proc.returncode, proc.stdout or "", proc.stderr or "")


def run_interactive(
    argv: Sequence[str], cwd: Path | None = None, env: EnvChanges | None = None
) -> int:
    """The real interactive runner: the program shares this process's terminal."""
    proc = subprocess.run(
        [_resolve(argv[0]), *argv[1:]], cwd=cwd, env=child_environment(env), check=False
    )
    return proc.returncode


def tail(text: str, lines: int = 25) -> str:
    """The last ``lines`` non-empty lines of a program's output."""
    kept = [line.rstrip() for line in text.splitlines() if line.strip()]
    return "\n".join(kept[-lines:])
