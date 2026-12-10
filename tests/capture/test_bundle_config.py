"""The capture app bundle's Briefcase config (``packaging/capture/pyproject.toml``; K9b).

S1 findings it must keep (DESIGN 10.1): bundle id ``com.standsure.seesaw.capture``, an
``LSUIElement`` accessory app, both relaxing entitlements explicitly false (Briefcase turns
them on by default), and the seesaw package from this checkout.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONFIG = tomllib.loads((ROOT / "packaging" / "capture" / "pyproject.toml").read_text())
BRIEFCASE = CONFIG["tool"]["briefcase"]
APP = BRIEFCASE["app"]["capture"]


def test_bundle_id_is_the_decided_one() -> None:
    assert f"{BRIEFCASE['bundle']}.capture" == "com.standsure.seesaw.capture"
    assert APP["formal_name"] == "SeeSaw Capture"


def test_bundle_version_follows_the_seesaw_package() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert BRIEFCASE["version"] == project["version"]


def test_accessory_app_with_usage_strings() -> None:
    info = APP["macOS"]["info"]
    assert info["LSUIElement"] is True
    assert info["NSAccessibilityUsageDescription"]
    assert info["NSScreenCaptureUsageDescription"]


def test_relaxing_entitlements_are_off() -> None:
    ent = APP["macOS"]["entitlement"]
    assert ent["com.apple.security.cs.allow-unsigned-executable-memory"] is False
    assert ent["com.apple.security.cs.disable-library-validation"] is False


def test_the_app_runs_this_checkouts_seesaw() -> None:
    assert APP["requires"] == ["../.."]
    assert APP["sources"] == ["src/capture"]
    assert "std-nslog" not in str(APP["macOS"].get("requires", []))  # logs go to the file
