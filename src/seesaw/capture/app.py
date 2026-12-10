"""``seesaw capture``: wire the AX runtime, the publisher and heartbeats, then run (K9).

K9a builds only the skeleton: the CLI loads and validates ``capture.toml`` (a ``ConfigError``
exits 2 before anything starts), then calls ``run_capture``. Slice B fills it in: the NATS
connection (``seesaw.nats.client.connect``), a ``RawPublisher`` that raises
``PublishDeferred`` for transient failures, the capture ``HealthSink`` heartbeat, the denylist
hot reload (``config.reload_denylist``) and crops.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from seesaw.capture.config import CaptureSettings


@dataclass(frozen=True, slots=True)
class CaptureDeps:
    """What ``run_capture`` takes from outside besides the settings. Slice B adds the edge
    factories (connection, AX runtime) here, so tests can pass fakes."""

    config_path: Path
    """Re-read by the denylist hot reload."""


class NotBuiltYet(NotImplementedError):
    """The slice A skeleton's own marker: the CLI catches only this (slice B removes it)."""


def run_capture(config: CaptureSettings, deps: CaptureDeps) -> int:
    """Run capture until SIGTERM/SIGINT; the process exit code. Not built yet (slice B)."""
    raise NotBuiltYet("seesaw capture is not built yet (K9 slice B)")
