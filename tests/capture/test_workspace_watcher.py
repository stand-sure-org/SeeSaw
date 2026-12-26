"""``WorkspaceWatcher``'s activation handler without PyObjC: what it hands to the runtime."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from seesaw.capture.ports import AppInfo
from seesaw.capture.pyobjc_runloop import ACCESSORY, REGULAR, WorkspaceWatcher
from seesaw.capture.runtime import CaptureRuntime

KEY = "NSWorkspaceApplicationKey"
APP = AppInfo(pid=4242, bundle_id="com.example.app", name="App")


class _Service:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    def signal(self, pid: int, notification: str) -> None:
        self.calls.append((notification, pid))

    def on_front(self, app: AppInfo) -> None:
        self.calls.append(("front app", app))


class _Worker:
    """Runs a submitted item at once."""

    def submit(self, fn: Any, delay_s: float = 0.0) -> None:
        fn()

    def wake(self) -> None:
        return None


def activate(
    *, policy: int = REGULAR, launched: bool = True, terminated: bool = False
) -> list[tuple[str, Any]]:
    running = SimpleNamespace(
        processIdentifier=lambda: APP.pid,
        activationPolicy=lambda: policy,
        bundleIdentifier=lambda: APP.bundle_id,
        localizedName=lambda: APP.name,
        isFinishedLaunching=lambda: launched,
        isTerminated=lambda: terminated,
    )
    service = _Service()
    watcher = WorkspaceWatcher.__new__(WorkspaceWatcher)  # its __init__ needs AppKit
    watcher._appkit = SimpleNamespace(NSWorkspaceApplicationKey=KEY)
    watcher._runtime = CaptureRuntime(service, _Worker())  # type: ignore[arg-type]
    watcher._activated(SimpleNamespace(userInfo=lambda: {KEY: running}))
    return service.calls


def test_a_switch_hands_over_the_signal_and_the_app() -> None:
    assert activate() == [("activate", APP.pid), ("front app", APP)]


@pytest.mark.parametrize("case", [{"policy": ACCESSORY}, {"launched": False}, {"terminated": True}])
def test_an_accessory_starting_or_ended_app_only_signals(case: dict[str, Any]) -> None:
    assert activate(**case) == [("activate", APP.pid)]
