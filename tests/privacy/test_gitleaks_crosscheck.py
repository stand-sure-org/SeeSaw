"""Every finding of the real gitleaks binary is redacted by our scrubber (PLAN G3)."""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

from seesaw.privacy.rules import GITLEAKS_VERSION
from seesaw.privacy.scrubber import GitleaksScrubber

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "gitleaks_crosscheck.py"


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("gitleaks_crosscheck", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


crosscheck = _load_script()
MARKERS = GitleaksScrubber().marker_re


# --- the miss check itself (runs without the binary) -----------------------------------------

TEXT = "value: abcdefghijklmnop\n"
START = TEXT.index("abc")


@pytest.mark.parametrize(
    ("span", "survived"),
    [
        ((START, START + 16), False),
        ((START - 1, START + 17), False),  # redacting delimiters around it is fine
        ((START, START + 8), True),  # half the match left
        ((START + 4, START + 16), True),  # four characters at the front left
        ((START, START + 15), True),  # one character at the end left
    ],
)
def test_every_character_of_the_match_must_be_covered(
    span: tuple[int, int], survived: bool
) -> None:
    assert crosscheck.uncovered(TEXT, [(*span, "r")], "abcdefghijklmnop") is survived


def test_delimiters_at_the_edges_of_a_match_need_no_cover() -> None:
    text = 'k = "abcdefgh";\n'
    s = text.index("a")
    assert not crosscheck.uncovered(text, [(s, s + 8, "r")], ' "abcdefgh";')


def test_every_occurrence_of_a_repeated_match_must_be_covered() -> None:
    text = "a=abcdefgh b=abcdefgh\n"
    assert crosscheck.uncovered(text, [(2, 10, "r")], "abcdefgh")
    assert not crosscheck.uncovered(text, [(2, 10, "r"), (13, 21, "r")], "abcdefgh")


def test_a_needle_that_does_not_occur_gives_none() -> None:
    assert crosscheck.uncovered(TEXT, [], "zzzz") is None


def test_missed_uses_the_real_spans() -> None:
    scrubber = GitleaksScrubber()
    clean = "value: just words here\n"
    assert crosscheck.missed(clean, scrubber, "just words", "words") == (True, False)


@pytest.mark.parametrize(
    ("scrubbed", "survived"),
    [
        ("value: [REDACTED:github-pat]\n", False),
        ("value: [REDACTED:github-pat]klmnop\n", True),
        ("value: abcdefghijklmnop\n", True),
    ],
)
def test_window_fallback(scrubbed: str, survived: bool) -> None:
    assert crosscheck.survivors(TEXT, scrubbed, "abcdefghijklmnop", "efghij", MARKERS) is survived


def test_window_fallback_ignores_context_and_marker_text() -> None:
    text = "value: key=abcdefgh\n"
    scrubbed = "value: [REDACTED:generic-api-key]\n"
    assert not crosscheck.survivors(text, scrubbed, "key=abcdefgh", "abcdefgh", MARKERS)
    assert not crosscheck.survivors(
        "x REDACTED y\n", "x [REDACTED:github-pat] y\n", "REDACTED", "REDACTED", MARKERS
    )


# --- the binary run ------------------------------------------------------------------------------


def _pinned_binary() -> str | None:
    binary = shutil.which("gitleaks")
    if binary is None:
        return None
    return binary if crosscheck.gitleaks_version(binary) == GITLEAKS_VERSION else None


def test_gitleaks_findings_are_all_redacted() -> None:
    if _pinned_binary() is None:
        # CI installs the pinned binary, so a missing one there is a broken workflow, not a skip.
        if os.environ.get("CI"):
            pytest.fail(f"CI must provide gitleaks {GITLEAKS_VERSION} on PATH")
        pytest.skip(f"gitleaks {GITLEAKS_VERSION} not installed (other versions differ)")
    result = subprocess.run(  # noqa: S603 - our own script
        [sys.executable, str(SCRIPT), "--per-rule", "3"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "no misses" in result.stdout
