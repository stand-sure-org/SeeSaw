"""The capture LaunchAgent plist template (K9b; a template only: nothing here loads it).

Owner decisions 2026-12-10 (provisional): the program is the bundle executable (TCC), no
RunAtLoad and no KeepAlive until E1 passes, and with the autostart fragment KeepAlive is
{Crashed: true} only, so a bad config is never restarted.
"""

from __future__ import annotations

import plistlib
import re
from pathlib import Path

from seesaw.capture.app import SHUTDOWN_TIMEOUT_S

LAUNCHD = Path(__file__).resolve().parents[2] / "packaging" / "launchd"
TEMPLATE = LAUNCHD / "com.standsure.seesaw.capture.plist.template"
FRAGMENT = LAUNCHD / "capture-autostart.fragment.xml"
EXE = "/Users/someone/Applications/SeeSaw Capture.app/Contents/MacOS/SeeSaw Capture"
LOG_DIR = "/Users/someone/Library/Logs/SeeSaw"

WORST_STOP_S = 0.25 + 2 + 3 + SHUTDOWN_TIMEOUT_S + 2
"""Run-loop slice + AX worker join + crop worker join + asynchronous stop + loop thread."""


def render(*, autostart: bool = False) -> dict:
    text = TEMPLATE.read_text()
    text = text.replace("@AUTOSTART@\n", FRAGMENT.read_text() if autostart else "")
    text = text.replace("@CAPTURE_EXE@", EXE).replace("@LOG_DIR@", LOG_DIR)
    assert re.search(r"@[A-Z_]+@", text) is None, "unknown placeholder left in the template"
    return plistlib.loads(text.encode())


def test_renders_to_a_valid_plist() -> None:
    plist = render()
    assert plist["Label"] == "com.standsure.seesaw.capture"
    assert plist["ProcessType"] == "Interactive"  # what S1 (d) proved; AX latency matters
    assert plist["LimitLoadToSessionType"] == "Aqua"
    assert plist["WorkingDirectory"] == "/"  # fnox get: no ~/fnox.toml on the way up


def test_the_program_is_the_bundle_executable_never_a_wrapper() -> None:
    plist = render()
    assert plist["ProgramArguments"] == [EXE]
    assert ".app/Contents/MacOS/" in plist["ProgramArguments"][0]
    assert "Program" not in plist
    assert "fnox" not in plistlib.dumps(plist).decode()


def test_no_secret_and_no_url_in_the_environment() -> None:
    env = render()["EnvironmentVariables"]
    assert env == {"SEESAW_LOG_FILE": f"{LOG_DIR}/capture.log"}
    assert "password" not in plistlib.dumps(render()).decode().lower()


def test_by_default_it_neither_starts_at_load_nor_restarts() -> None:
    """E1 pending: bootstrap loads it; only a kickstart starts it."""
    plist = render()
    assert "RunAtLoad" not in plist
    assert "KeepAlive" not in plist


def test_with_autostart_it_starts_at_load_and_restarts_only_after_a_crash() -> None:
    plist = render(autostart=True)
    assert plist["RunAtLoad"] is True
    assert plist["KeepAlive"] == {"Crashed": True}


def test_launchd_waits_longer_than_capture_can_take_to_stop() -> None:
    plist = render()
    assert WORST_STOP_S < 18
    assert plist["ExitTimeOut"] >= 30 > WORST_STOP_S
    assert plist["ThrottleInterval"] >= 10


def test_logs_go_to_the_log_dir_with_a_private_umask() -> None:
    plist = render()
    assert plist["StandardErrorPath"] == f"{LOG_DIR}/capture.stderr.log"
    assert plist["StandardOutPath"] == plist["StandardErrorPath"]
    assert plist["Umask"] == 0o077
