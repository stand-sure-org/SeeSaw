"""Fixtures for the ephemeral nats-server (helpers live in harness.py)."""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

# The gate integration tests reuse the in-memory gate fakes (raw events, JPEGs, the oracle).
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "gate"))

from harness import Server, start_server, stop_server

from seesaw.nats.accounts import USERS, User


@pytest.fixture
def server_factory(tmp_path: Path) -> Iterator[Callable[..., Server]]:
    started: list[Server] = []

    def make(
        users: tuple[User, ...] = USERS,
        name: str = "s",
        edit: Callable[[str], str] | None = None,
    ) -> Server:
        d = tmp_path / f"{name}{len(started)}"
        d.mkdir()
        s = start_server(d, users, edit)
        started.append(s)
        return s

    yield make
    for s in started:
        stop_server(s)


@pytest.fixture
def server(server_factory: Callable[..., Server]) -> Server:
    return server_factory()
