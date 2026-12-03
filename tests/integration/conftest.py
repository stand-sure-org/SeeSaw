"""Fixtures for the ephemeral nats-server (helpers live in harness.py)."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from harness import Server, start_server, stop_server

from seesaw.nats.accounts import USERS, User


@pytest.fixture
def server_factory(tmp_path: Path) -> Iterator[Callable[..., Server]]:
    started: list[Server] = []

    def make(users: tuple[User, ...] = USERS, name: str = "s") -> Server:
        d = tmp_path / f"{name}{len(started)}"
        d.mkdir()
        s = start_server(d, users)
        started.append(s)
        return s

    yield make
    for s in started:
        stop_server(s)


@pytest.fixture
def server(server_factory: Callable[..., Server]) -> Server:
    return server_factory()
