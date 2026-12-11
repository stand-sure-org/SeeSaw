"""K9a slice C: ``build_live`` wiring, in a fresh interpreter with stand-in PyObjC modules.

- Crops disabled (the default): no crop service, no crop worker, and neither
  ``seesaw.capture.pyobjc_crops`` nor ScreenCaptureKit/Quartz is imported.
- Crops enabled: the crop service and worker are built after ``accessory_app()`` (CGS
  initialisation, DESIGN 6 "Note for K9"), get the same registry and the live denylist, and
  the bridge flushes them to the store.
- The scrubber, registry, denylist and an injected asyncio thread are used as given; a live
  capture never stops a loop thread it did not make.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

PROBE = Path(__file__).with_name("build_live_probe.py")


def probe(*, crops: bool, sck: bool, store: bool = True, own_loop: bool = True) -> Any:
    opts = {"crops": crops, "sck": sck, "store": store, "own_loop": own_loop}
    done = subprocess.run(  # noqa: S603 - our own probe script, fixed arguments
        [sys.executable, str(PROBE), json.dumps(opts)],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_crops_disabled_imports_no_crop_framework_and_builds_no_crop_path() -> None:
    out = probe(crops=False, sck=False)
    assert "error" not in out
    assert out["crops_module_imported"] is False
    assert not [m for m in out["order"] if m.startswith("refused:")]
    assert "ScreenCaptureKit" not in out["order"]
    assert "Quartz" not in out["order"]
    assert out["has_crops"] is False
    assert out["has_crop_worker"] is False
    assert out["has_window_of"] is False  # issue #43: no window lookups with crops off
    assert out["bridge_crops"] is True  # None is None
    assert out["bridge_store"] is True


def test_crops_disabled_needs_no_store() -> None:
    out = probe(crops=False, sck=False, store=False)
    assert "error" not in out


def test_crops_enabled_are_wired_after_the_application_is_initialised() -> None:
    out = probe(crops=True, sck=True)
    assert "error" not in out
    order = out["order"]
    assert "ScreenCaptureKit" in order
    assert order.index("NSApplication.sharedApplication") < order.index("ScreenCaptureKit")
    assert order.index("NSApplication.sharedApplication") < order.index("Quartz")
    assert out["has_crops"] is True
    assert out["crops_enabled"] is True
    assert out["has_crop_worker"] is True
    assert out["crop_worker_notifies_bridge"] is True
    assert out["sink_is_crops"] is True
    assert out["crops_registry"] is True
    assert out["crops_denylist_live"] is True
    assert out["window_of_is_crop_locator"] is True  # issue #43: the same locator
    assert out["bridge_crops"] is True
    assert out["bridge_store"] is True


def test_crops_enabled_without_a_store_is_refused() -> None:
    out = probe(crops=True, sck=True, store=False)
    assert out["error"] == "ValueError"


def test_the_given_scrubber_registry_and_denylist_are_used() -> None:
    out = probe(crops=False, sck=False)
    assert out["scrubber_passed"] is True
    assert out["registry_passed"] is True
    assert out["denylist_passed"] is True


@pytest.mark.parametrize("crops", [False, True])
def test_an_injected_loop_thread_is_used_and_left_running_on_close(crops: bool) -> None:
    out = probe(crops=crops, sck=crops, own_loop=False)
    assert "error" not in out
    assert out["loop_passed"] is True
    assert out["loop_alive_after_close"] is True


def test_notify_submit_and_drain_reach_the_bridge_and_the_worker() -> None:
    """What ``run_capture`` calls on the real live capture: the reconnect and tick retries
    (``notify``), the denylist reload (``submit``) and the final flush (``drain``)."""
    out = probe(crops=False, sck=False, own_loop=False)
    assert out["delegated"] == ["notify", "submit", "drain"]
