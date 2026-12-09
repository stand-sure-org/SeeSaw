"""Live helpers for the ``ax_live`` tests (K5): a private TextEdit instance to read and hang.

The tests launch their own TextEdit with ``open -n`` on a temporary file (LaunchServices
starts it outside this process tree; a TextEdit spawned as a child of a sandboxed shell
never answers AX), read it, ``SIGSTOP`` it to simulate a hung app, and always ``SIGCONT``
and terminate it afterwards. A TextEdit the owner already has open is never touched.
"""

from __future__ import annotations

import os
import signal
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

TEXTEDIT_EXE = "TextEdit.app/Contents/MacOS/TextEdit"


def _textedit_pids() -> set[int]:
    out = subprocess.run(  # noqa: S603 - fixed argv, absolute path
        ["/usr/bin/pgrep", "-f", TEXTEDIT_EXE], capture_output=True, text=True, check=False
    ).stdout
    return {int(p) for p in out.split()}


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@contextmanager
def textedit(path: Path, timeout_s: float = 15.0) -> Iterator[int]:
    """Open ``path`` in a new TextEdit instance; yield its pid once its window answers AX."""
    from seesaw.capture.pyobjc_ax import ax_frames

    before = _textedit_pids()
    subprocess.run(  # noqa: S603 - fixed argv, absolute path
        ["/usr/bin/open", "-n", "-g", "-a", "TextEdit", str(path)], check=True
    )
    end = time.monotonic() + timeout_s
    pid = 0
    while not pid and time.monotonic() < end:
        new = _textedit_pids() - before
        pid = min(new) if new else 0
        if not pid:
            time.sleep(0.1)
    if not pid:
        raise RuntimeError("TextEdit did not start")
    try:
        readers = ax_frames().reader
        while time.monotonic() < end:
            window = readers().focused_window(pid)
            if hasattr(window, "attr") and window.attr("AXTitle") == path.name:  # type: ignore[union-attr]
                break
            time.sleep(0.1)
        else:
            raise RuntimeError("TextEdit's window never answered AX")
        yield pid
    finally:
        if _alive(pid):
            os.kill(pid, signal.SIGCONT)
            os.kill(pid, signal.SIGTERM)
            for _ in range(50):
                if not _alive(pid):
                    break
                time.sleep(0.1)
            else:
                os.kill(pid, signal.SIGKILL)


class RecordingApi:
    """The real ``PyObjCAxApi``, recording the attribute name of every call made to an
    element other than the application (K7: live refs cannot be compared, but the app's
    ref is the one the reader caches)."""

    def __init__(self) -> None:
        from seesaw.capture.pyobjc_ax import PyObjCAxApi

        self._api = PyObjCAxApi()
        self._apps: list[object] = []
        self.names: list[str] = []

    def application(self, pid: int) -> object:
        ref = self._api.application(pid)
        self._apps.append(ref)
        return ref

    def set_timeout(self, ref: object, seconds: float) -> None:
        self._api.set_timeout(ref, seconds)

    def _note(self, ref: object, name: str) -> None:
        if not any(ref is app for app in self._apps):
            self.names.append(name)

    def copy(self, ref: object, name: str) -> tuple[int, object]:
        self._note(ref, name)
        return self._api.copy(ref, name)

    def copy_range(
        self, ref: object, name: str, start: int, count: int
    ) -> tuple[int, list[object]]:
        self._note(ref, name)
        return self._api.copy_range(ref, name, start, count)

    def count(self, ref: object, name: str) -> tuple[int, int]:
        self._note(ref, name)
        return self._api.count(ref, name)

    def write(self, ref: object, name: str, value: object) -> int:
        self._note(ref, name)
        return self._api.write(ref, name, value)


SECURE_FIELD_WINDOW = Path(__file__).resolve().parents[2] / "scripts" / "secure_field_window.py"


@contextmanager
def password_window(timeout_s: float = 15.0) -> Iterator[int]:
    """Run ``scripts/secure_field_window.py`` (K7): a window whose focused element is a
    password field holding a synthetic value. Yields its pid once the real reader sees the
    focus as ``AXSecureTextField``; raises with the steps if it never does (never a vacuous
    pass). The window is always terminated afterwards."""
    import select
    import sys

    from seesaw.capture.pyobjc_ax import ax_frames

    proc = subprocess.Popen(  # noqa: S603 - fixed argv: this interpreter and a repo script
        [sys.executable, str(SECURE_FIELD_WINDOW), "--seconds", "120"],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        ready, _, _ = select.select([proc.stdout], [], [], timeout_s)
        line = proc.stdout.readline() if ready else ""
        if not line.startswith("ready "):
            raise RuntimeError("the password-field window did not start")
        pid = int(line.split()[1])
        end = time.monotonic() + timeout_s
        while time.monotonic() < end:
            el = ax_frames().reader().focused_element(pid)
            if getattr(el, "is_secure", False):
                break
            time.sleep(0.2)
        else:
            raise RuntimeError(
                "the 'SeeSaw K7 probe' window's password field never showed as focused over "
                "AX: click into the field while the test waits, or run it again"
            )
        yield pid
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


@contextmanager
def stopped(pid: int) -> Iterator[None]:
    """``SIGSTOP`` the app for the block: its AX server stops answering, like a hung app."""
    os.kill(pid, signal.SIGSTOP)
    try:
        yield
    finally:
        os.kill(pid, signal.SIGCONT)
