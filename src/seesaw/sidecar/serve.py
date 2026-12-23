"""``seesaw sidecar run``: the LaunchAgent's program. Checks the model file against its lock,
then becomes ``llama-server``. It reads the lock file only, never ``SEESAW_SIDECAR_HF_*``."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from pathlib import Path
from urllib.parse import urlsplit

from seesaw.gate.config import DEFAULT_SECOND_OPINION_URL
from seesaw.sidecar.model import Lock, SidecarError, verify

DEFAULT_LLAMA_SERVER = "/opt/homebrew/bin/llama-server"
"""Absolute: launchd's PATH has no Homebrew."""


def command(llama_server: str, models: Path, lock: Lock) -> list[str]:
    at = urlsplit(DEFAULT_SECOND_OPINION_URL)
    return [
        llama_server,
        *("-m", str(models / lock.local_name)),
        *("--alias", lock.alias),
        # An encoder reads each sequence in one micro-batch, so it must hold the whole context
        # (8,192): at 2,048 dense text failed "too large to process". The gate keeps the state
        # under STATE_BYTES_MAX. About 900 MB resident at this size, against 180 MB.
        *("-b", "8192"),
        *("-ub", "8192"),
        *("--host", str(at.hostname)),
        *("--port", str(at.port)),
        # Requests hold captured text. By default any web page may call the server and /slots
        # shows what it is working on. Level 1 (errors): the warning for a malformed request
        # quotes a piece of it.
        *("--cors-origins", "localhost"),
        *("-lv", "1"),
        "--no-slots",
        "--no-ui",
        "--offline",
    ]


def child_env(env: Mapping[str, str]) -> dict[str, str]:
    """llama-server also takes every option from ``LLAMA_ARG_*`` (a tunnel, for one)."""
    return {k: v for k, v in env.items() if not k.startswith(("LLAMA_", "HF_"))}


def check_llama_server(path: str) -> None:
    if not os.path.isabs(path) or not os.path.isfile(path) or not os.access(path, os.X_OK):
        raise SidecarError(f"no llama-server at {path} (brew install llama.cpp)")


def run(
    models: Path,
    llama_server: str,
    env: Mapping[str, str],
    execve: Callable[[str, list[str], dict[str, str]], object] = os.execve,
) -> None:
    """Does not return, except under test."""
    check_llama_server(llama_server)
    lock = verify(models)
    execve(llama_server, command(llama_server, models, lock), child_env(env))
