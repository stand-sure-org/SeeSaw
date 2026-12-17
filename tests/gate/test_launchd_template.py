"""The gate's LaunchAgent plist template (a template only: nothing here loads it)."""

from __future__ import annotations

import plistlib
import re
from pathlib import Path

from seesaw.gate.app import FLUSH_TIMEOUT_S
from seesaw.gate.config import MAX_SHUTDOWN_S, SecondOpinionConfig

TEMPLATE = (
    Path(__file__).resolve().parents[2]
    / "packaging"
    / "launchd"
    / "com.standsure.seesaw.gate.plist.template"
)
VALUES = {
    "@FNOX@": "/opt/homebrew/bin/fnox",
    "@SEESAW@": "/Users/someone/.local/bin/seesaw",
    "@LOG_DIR@": "/Users/someone/Library/Logs/SeeSaw",
}


FRAGMENT = TEMPLATE.parent / "gate-second-opinion.fragment.xml"


def render(*, second_opinion: bool = False) -> dict:
    text = TEMPLATE.read_text()
    assert "\n@SECOND_OPINION@\n" in text
    text = text.replace("@SECOND_OPINION@\n", FRAGMENT.read_text() if second_opinion else "")
    for key, value in VALUES.items():
        text = text.replace(key, value)
    assert re.search(r"@[A-Z_]+@", text) is None, "unknown placeholder left in the template"
    return plistlib.loads(text.encode())


def test_renders_to_a_valid_plist():
    plist = render()
    assert plist["Label"] == "com.standsure.seesaw.gate"
    assert plist["RunAtLoad"] is True
    assert plist["ProcessType"] == "Background"


def test_secrets_come_from_fnox_at_launch_never_from_the_plist():
    plist = render()
    assert plist["ProgramArguments"] == [VALUES["@FNOX@"], "exec", "--", VALUES["@SEESAW@"], "gate"]
    env = plist.get("EnvironmentVariables", {})
    assert not any("PASSWORD" in k or "SECRET" in k or "TOKEN" in k for k in env)
    values = plistlib.dumps(plist).decode().lower()  # keys and values only, not the comment
    assert "password" not in values


def test_loopback_url_by_address():
    assert render()["EnvironmentVariables"]["SEESAW_NATS_URL"] == "nats://127.0.0.1:4222"


def test_launchd_waits_longer_than_the_gate_shutdown():
    """launchd SIGKILLs after ExitTimeOut; the whole stop (loop shutdown, then the flush in
    ``close``) must fit inside it."""
    assert render()["ExitTimeOut"] > MAX_SHUTDOWN_S + FLUSH_TIMEOUT_S


def test_restarts_only_after_a_failure():
    plist = render()
    assert plist["KeepAlive"] == {"SuccessfulExit": False}
    assert plist["ThrottleInterval"] >= 10
    assert plist["StandardErrorPath"].startswith(VALUES["@LOG_DIR@"])


def test_logs_rotate_in_the_process_with_a_private_umask():
    plist = render()
    assert plist["EnvironmentVariables"]["SEESAW_LOG_FILE"] == VALUES["@LOG_DIR@"] + "/gate.log"
    assert plist["StandardErrorPath"] == VALUES["@LOG_DIR@"] + "/gate.stderr.log"
    assert plist["Umask"] == 0o077
    assert plist["WorkingDirectory"] == "/"


def test_the_second_opinion_is_off_unless_its_fragment_is_there():
    assert SecondOpinionConfig.from_env(render()["EnvironmentVariables"]) is None
    config = SecondOpinionConfig.from_env(render(second_opinion=True)["EnvironmentVariables"])
    assert config is not None
    assert config.mode == "shadow"
