"""Cross-check GitleaksScrubber against the gitleaks binary (the reference implementation).

    uv run python scripts/gitleaks_crosscheck.py [--per-rule N] [--seed S]

Builds a corpus in a temporary directory: the planted secrets from ``tests/privacy/planted.py``
plus N samples generated from each vendored rule's own regex (rules Python's ``re`` can parse;
RE2-only syntax is skipped). Runs ``gitleaks dir`` on it, then asserts that no character of
any finding gitleaks reports survives our scrubber: every character of every occurrence of its
match (delimiters aside) must lie inside one of our redaction spans. If URL userinfo removal
changed the sample so the match no longer occurs, the check falls back to the scrubbed text:
no 6-character window of the match or secret may remain outside our markers. Exit 1 on any miss.

Needs the gitleaks binary at the vendored version (``GITLEAKS_VERSION``): other versions report
rules we do not vendor. Exit 2, without checking anything, if it is missing or another version.

Output names rule ids and counts only, never a secret. The corpus lives only in the temp dir:
generated values can look like real tokens, so nothing is written to the repo.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests" / "privacy"))

from hypothesis import HealthCheck, given, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402
from planted import PLANTERS, seeded  # noqa: E402

from seesaw.privacy.rules import GITLEAKS_VERSION, vendored_toml  # noqa: E402
from seesaw.privacy.scrubber import _DELIMITERS, GitleaksScrubber  # noqa: E402

WINDOW = 6


def gitleaks_version(binary: str) -> str:
    """``gitleaks version`` without a leading ``v``; empty if the binary fails."""
    result = subprocess.run(  # noqa: S603 - fixed argv, local binary
        [binary, "version"], capture_output=True, text=True, check=False
    )
    return result.stdout.strip().removeprefix("v") if result.returncode == 0 else ""


def uncovered(text: str, spans: list[tuple[int, int, str]], needle: str) -> bool | None:
    """True if any non-delimiter character of any occurrence of ``needle`` in ``text`` lies
    outside every span; None if ``needle`` does not occur in ``text``."""
    covered = bytearray(len(text))
    for start, end, _ in spans:
        covered[start:end] = b"\x01" * (end - start)
    starts = [i for i in range(len(text)) if text.startswith(needle, i)] if needle else []
    if not starts:
        return None
    return any(
        not covered[i] and text[i] not in _DELIMITERS
        for start in starts
        for i in range(start, start + len(needle))
    )


def missed(text: str, scrubber: GitleaksScrubber, match: str, secret: str) -> tuple[bool, bool]:
    """(any secret character survived, the window fallback was used)."""
    base, spans, _ = scrubber.redaction_spans(text)
    for needle in (match.strip(), secret):
        result = uncovered(base, spans, needle)
        if result is not None:
            return result, False
    scrubbed, _ = scrubber.scrub(text)
    return survivors(text, scrubbed, match, secret, scrubber.marker_re), True


def survivors(text: str, scrubbed: str, match: str, secret: str, markers: Any) -> bool:
    """Fallback check: True if any part of ``match`` or ``secret`` is still in ``scrubbed``.

    A part is a window of ``WINDOW`` characters (the whole string if shorter) found outside our
    markers, and not also in ``text`` outside every occurrence of the match.
    """
    residue = markers.sub("\x00", scrubbed)
    context = text.replace(match, "\x00") if match else text
    for needle in (match.strip(), secret):
        width = min(WINDOW, len(needle))
        for i in range(len(needle) - width + 1 if needle else 0):
            window = needle[i : i + width]
            if window in residue and window not in context:
                return True
    return False


def _sample(pattern: re.Pattern[str], n: int) -> list[str]:
    found: list[str] = []

    @settings(
        max_examples=n,
        derandomize=True,
        database=None,
        deadline=None,
        suppress_health_check=list(HealthCheck),
    )
    @given(st.from_regex(pattern, fullmatch=True))
    def collect(value: str) -> None:
        if "\x00" not in value and len(value) < 4000:
            found.append(value)

    collect()
    return found


def regex_samples(per_rule: int) -> tuple[dict[str, list[str]], list[str]]:
    """Samples per rule id, and the ids that could not be sampled (with Python ``re``)."""
    import tomllib
    import warnings

    out: dict[str, list[str]] = {}
    skipped: list[str] = []
    for raw in tomllib.loads(vendored_toml())["rules"]:
        if "regex" not in raw:
            continue
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", FutureWarning)
                out[raw["id"]] = _sample(re.compile(raw["regex"]), per_rule)
        except Exception:  # RE2-only syntax, or a pattern hypothesis cannot draw
            skipped.append(raw["id"])
    return out, skipped


def run(per_rule: int, seed: int) -> int:
    binary = shutil.which("gitleaks")
    if binary is None:
        print("skipped: gitleaks binary not found", file=sys.stderr)
        return 2
    version = gitleaks_version(binary)
    if version != GITLEAKS_VERSION:
        print(f"skipped: gitleaks {version or '?'} found, need {GITLEAKS_VERSION}", file=sys.stderr)
        return 2
    scrubber = GitleaksScrubber()
    samples: list[tuple[str, str]] = []
    for i in range(20):
        for name, plant in PLANTERS.items():
            samples.append((f"planted-{name}", f"value: {plant(seeded(seed + i))}\n"))
    by_rule, skipped = regex_samples(per_rule)
    for rid, values in by_rule.items():
        samples += [(f"regex-{rid}", v + "\n") for v in values]

    misses: Counter[str] = Counter()
    fallbacks = 0
    found_by_rule: Counter[str] = Counter()
    with tempfile.TemporaryDirectory() as tmp:
        corpus = Path(tmp) / "corpus"
        corpus.mkdir()
        for i, (_, text) in enumerate(samples):
            (corpus / f"s{i:05d}.txt").write_text(text, encoding="utf-8")
        report = Path(tmp) / "report.json"
        subprocess.run(  # noqa: S603 - fixed argv, local binary
            [
                binary,
                "dir",
                str(corpus),
                "--no-banner",
                "--log-level",
                "error",
                "--exit-code",
                "0",
                "--report-format",
                "json",
                "--report-path",
                str(report),
            ],
            check=True,
        )
        findings = json.loads(report.read_text() or "[]")
        for f in findings:
            idx = int(Path(f["File"]).stem[1:])
            source, text = samples[idx]
            found_by_rule[f["RuleID"]] += 1
            survived, fell_back = missed(text, scrubber, f["Match"], f["Secret"])
            fallbacks += fell_back
            if survived:
                misses[f"{f['RuleID']} ({source})"] += 1

    print(f"samples: {len(samples)}, gitleaks findings: {sum(found_by_rule.values())}")
    print(f"rules sampled: {len(by_rule)}, not sampleable with Python re: {len(skipped)}")
    print(f"rules with gitleaks findings: {len(found_by_rule)}")
    by_span = sum(found_by_rule.values()) - fallbacks
    print(f"findings checked by span: {by_span}, by window: {fallbacks}")
    if misses:
        print("MISSES (secret survived our scrubber):")
        for key, n in sorted(misses.items()):
            print(f"  {key}: {n}")
        return 1
    print("no misses: every gitleaks finding is redacted")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--per-rule", type=int, default=5)
    parser.add_argument("--seed", type=int, default=1)
    args = parser.parse_args()
    sys.exit(run(args.per_rule, args.seed))
