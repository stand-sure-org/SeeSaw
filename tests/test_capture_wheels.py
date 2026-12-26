"""Every locked runtime dependency must install in the capture bundle: a wheel for its
Python, for arm64, and for the bundle's minimum macOS.

2026-12-26: ``uv lock --upgrade`` had moved google-re2 to a release with no macOS 14 wheel
while the bundle's minimum was 14.0. Nothing failed until the next build of the app."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

import pytest
from packaging.markers import Marker, default_environment
from packaging.tags import Tag, compatible_tags, cpython_tags, mac_platforms
from packaging.utils import parse_wheel_filename

ROOT = Path(__file__).resolve().parents[1]
PYTHON = (3, 13)
MAC: dict[str, str] = {
    "sys_platform": "darwin",
    "platform_system": "Darwin",
    "platform_machine": "arm64",
    "os_name": "posix",
    "python_version": "3.13",
    "implementation_name": "cpython",
    "platform_python_implementation": "CPython",
}


def bundle_minimum() -> tuple[int, int]:
    doc = tomllib.loads((ROOT / "packaging/capture/pyproject.toml").read_text())
    major, minor = doc["tool"]["briefcase"]["app"]["capture"]["macOS"]["min_os_version"].split(".")
    return int(major), int(minor)


def runtime_packages() -> dict[str, dict[str, Any]]:
    """What ``uv export --no-dev`` would install on this kind of Mac."""
    locked = {p["name"]: p for p in tomllib.loads((ROOT / "uv.lock").read_text())["package"]}
    env = {**default_environment(), **MAC}
    found: dict[str, dict[str, Any]] = {}
    todo = ["seesaw"]
    while todo:
        name = todo.pop()
        if name in found:
            continue
        found[name] = locked[name]
        for dep in locked[name].get("dependencies", []):
            if "marker" not in dep or Marker(dep["marker"]).evaluate(env):
                todo.append(dep["name"])
    del found["seesaw"]
    return found


def supported(minimum: tuple[int, int]) -> set[Tag]:
    platforms = list(mac_platforms(minimum, "arm64"))
    return {
        *cpython_tags(PYTHON, platforms=platforms),
        *compatible_tags(PYTHON, "cp313", platforms),
    }


def without_a_wheel(minimum: tuple[int, int]) -> list[str]:
    tags = supported(minimum)
    return [
        f"{name} {package['version']}"
        for name, package in sorted(runtime_packages().items())
        if not any(
            parse_wheel_filename(w["url"].rsplit("/", 1)[-1])[3] & tags
            for w in package.get("wheels", [])
        )
    ]


def test_every_locked_dependency_has_a_wheel_for_the_bundles_minimum_macos() -> None:
    assert "google-re2" in runtime_packages()
    assert without_a_wheel(bundle_minimum()) == []


def test_the_check_sees_a_minimum_that_is_too_low() -> None:
    assert without_a_wheel((10, 9)) != []


@pytest.mark.parametrize("dev_only", ["pytest", "ruff"])
def test_dev_tools_are_not_counted(dev_only: str) -> None:
    assert dev_only not in runtime_packages()
