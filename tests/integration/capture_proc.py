"""``run_capture`` as its own process, for the SIGTERM test (K9a slice C).

Everything is real except the AX layer: the CLI's config loading (password from the
environment), the NATS connection, the JetStream publisher, the heartbeat and the real
SIGTERM/SIGINT handlers on this process's first thread. The live capture is
``live_fakes.FakeLive``, so no Accessibility grant is needed. One raw event is emitted once
the capture runs. Prints ``ready`` on stdout when the run loop is waiting.

usage: python capture_proc.py <nats url> <config path> [wait]

``wait`` turns on ``wait_for_nats`` (K9b) with a short backoff (0.05 s doubling to 0.2 s).
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "capture"))

from live_fakes import FakeLive, fake_live_builder

from seesaw.capture.app import CaptureDeps, run_capture
from seesaw.capture.config import load
from seesaw.log import JsonFormatter


def main() -> int:
    url, config_path = sys.argv[1], Path(sys.argv[2])
    settings = load(config_path, os.environ, url=url)
    made: list[FakeLive] = []

    def ready(live: FakeLive) -> None:
        live.emit()
        print("ready", flush=True)

    handler = logging.StreamHandler(sys.stderr)  # as the CLI does: one JSON object per line
    handler.setFormatter(JsonFormatter())
    logging.getLogger("seesaw").addHandler(handler)
    logging.getLogger("seesaw").setLevel(logging.INFO)
    wait = sys.argv[3:] == ["wait"]
    deps = CaptureDeps(
        config_path=config_path,
        build_live=fake_live_builder(made, on_run=ready),
        wait_for_nats=wait,
        wait_first_s=0.05,
        wait_max_s=0.2,
    )
    return run_capture(settings, deps)


if __name__ == "__main__":
    sys.exit(main())
