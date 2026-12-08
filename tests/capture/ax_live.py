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
    from seesaw.capture.pyobjc_ax import frame_readers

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
        readers = frame_readers()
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


@contextmanager
def stopped(pid: int) -> Iterator[None]:
    """``SIGSTOP`` the app for the block: its AX server stops answering, like a hung app."""
    os.kill(pid, signal.SIGSTOP)
    try:
        yield
    finally:
        os.kill(pid, signal.SIGCONT)
