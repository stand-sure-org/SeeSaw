"""The sidecar's LaunchAgent plist template (nothing here loads it)."""

from __future__ import annotations

import plistlib
import re
from pathlib import Path

TEMPLATE = (
    Path(__file__).resolve().parents[2]
    / "packaging"
    / "launchd"
    / "com.standsure.seesaw.sidecar.plist.template"
)


def render() -> dict:
    text = TEMPLATE.read_text()
    for key, value in {
        "@SEESAW@": "/v/bin/seesaw",
        "@LLAMA_SERVER@": "/opt/homebrew/bin/llama-server",
        "@LOG_DIR@": "/logs",
    }.items():
        text = text.replace(key, value)
    assert re.search(r"@[A-Z_]+@", text) is None, "unknown placeholder left in the template"
    return plistlib.loads(text.encode())


def test_runs_the_hash_check_not_llama_server_itself() -> None:
    plist = render()
    assert plist["Label"] == "com.standsure.seesaw.sidecar"
    assert plist["ProgramArguments"] == [
        "/v/bin/seesaw",
        "sidecar",
        "run",
        "--llama-server",
        "/opt/homebrew/bin/llama-server",
    ]


def test_no_fnox_and_no_environment() -> None:
    plist = render()
    assert "EnvironmentVariables" not in plist
    assert b"fnox" not in plistlib.dumps(plist)


def test_a_wrong_hash_never_restarts_in_a_loop() -> None:
    plist = render()
    assert plist["KeepAlive"] == {"Crashed": True}
    assert plist["RunAtLoad"] is True
    assert plist["ThrottleInterval"] >= 10
    assert plist["Umask"] == 0o077
    assert plist["StandardErrorPath"] == "/logs/sidecar.stderr.log"
