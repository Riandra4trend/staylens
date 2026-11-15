"""Stand-ins for the local model's child process (``staylens.panorama.local._serve``). They
live at the top of tests/ so that a spawned child can import them by name. ``log`` (passed
where the real one gets the model name) is a file each child appends a line to when it starts;
a child that paints fills the view with 7."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import numpy as np


def _started(log: str) -> int:
    """Record one more child; how many started before it."""
    path = Path(log)
    before = len(path.read_text().splitlines()) if path.exists() else 0
    with path.open("a") as file:
        file.write("started\n")
    return before


def _paint_all(connection: Any) -> None:
    while (request := connection.recv()) is not None:
        connection.send(("painted", np.full_like(request[0], 7)))


def out_of_memory_once(connection: Any, log: str, vae: str, steps: int, guidance: float) -> None:
    """The first child runs out of memory on its first view; the ones after it paint."""
    if _started(log) == 0:
        connection.recv()
        connection.send(("out of memory", "AcceleratorError: CUDA error: out of memory"))
        return
    _paint_all(connection)


def always_out_of_memory(connection: Any, log: str, vae: str, steps: int, guidance: float) -> None:
    _started(log)
    connection.recv()
    connection.send(("out of memory", "AcceleratorError: CUDA error: out of memory"))


def dies_once(connection: Any, log: str, vae: str, steps: int, guidance: float) -> None:
    """The first child ends without answering, as a crashed driver would leave it."""
    if _started(log) == 0:
        connection.recv()
        os._exit(3)
    _paint_all(connection)


def fails(connection: Any, log: str, vae: str, steps: int, guidance: float) -> None:
    _started(log)
    connection.recv()
    connection.send(("failed", "ValueError: the model's files are damaged"))
