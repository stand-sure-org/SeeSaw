"""``GitleaksScrubber``: redact secrets with the vendored gitleaks rules plus SeeSaw's own.

Implements the gate's ``Scrubber`` port (``scrub(value) -> (text, {rule_id: count})``) and is
what capture will call (K1). Every failure raises: a lone surrogate (``UnicodeEncodeError``), a
blown time budget (``ScrubBudgetExceeded``); callers drop the frame (DESIGN 5.1, fail closed).

Redaction replaces each finding with ``[REDACTED:<rule_id>]``: the whole match for gitleaks
rules (trimmed of quotes and whitespace), the secret group for SeeSaw's. Overlapping spans
are merged into one region, named after the finding that starts first, then the longest, then
a gitleaks rule over a SeeSaw one, and counted once.
URL userinfo (``scheme://user:pass@host``) is removed outright, not replaced by a marker, so a
URL stays parseable. Scrubbing is idempotent: findings that overlap an existing marker are
ignored, so ``scrub(scrub(x)[0])`` returns the same text and no counts (the gate re-scrubs
capture's output and merges both counts).
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable, Mapping
from typing import Any

import re2

from seesaw.privacy.rules import (
    Allowlist,
    Rule,
    RuleSet,
    compile_re,
    load_rules,
    shannon_entropy,
)

DEFAULT_BUDGET_MS = 200.0
"""Hard ceiling per call (the target is <= 25 ms per 8 KiB); exceeding it drops the frame."""

MARKER_RE = re2.compile(r"\[REDACTED:[A-Za-z0-9_.-]+\]")
USERINFO_RE = re2.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)([^\s/?#@\[\]]+@)")
USERINFO_RULE = "url-userinfo"


_DELIMITERS = frozenset(" \t\r\n'\"`;,")


class ScrubBudgetExceeded(RuntimeError):
    """Scrubbing took longer than the budget; the caller must drop the frame."""


def _key_shaped(secret: str) -> bool:
    """Upper, lower and digit; or upper and digit at 32+ chars (base32 keys, glued keys).

    Leaves ULIDs (26 chars, no lowercase), hex digests and lowercase URL slugs alone.
    """
    upper = any(c.isupper() for c in secret)
    digit = any(c.isdigit() for c in secret)
    lower = any(c.islower() for c in secret)
    return upper and digit and (lower or len(secret) >= 32)


def _seesaw_rule(
    rid: str,
    pattern: str,
    keywords: tuple[str, ...] = (),
    *,
    entropy: float = 0.0,
    check: Callable[[str], bool] | None = None,
) -> tuple[Rule, Callable[[str], bool] | None]:
    rule = Rule(
        id=rid,
        regex=compile_re(pattern),
        keywords=keywords,
        entropy=entropy,
        secret_group=0,
        allowlists=(),
        redact_group=True,
    )
    return rule, check


# DESIGN 5.1 "additional deterministic rules". Ids are prefixed so they never collide with
# gitleaks ids. The global gitleaks allowlist applies to them too (true/false/null, $VAR, ...).
SEESAW_RULES: tuple[tuple[Rule, Callable[[str], bool] | None], ...] = (
    _seesaw_rule(
        "seesaw-private-key-block",
        # Whole PEM/OpenSSH block, also when the END line was cut off (terminal tail).
        r"-----BEGIN[ A-Z0-9]*PRIVATE KEY(?: BLOCK)?-----(?s:.)*?"
        r"(?:-----END[ A-Z0-9]*PRIVATE KEY(?: BLOCK)?-----|\z)",
        ("-----begin",),
    ),
    _seesaw_rule(
        "seesaw-jwt",
        r"\beyJ[A-Za-z0-9_-]{6,}\.eyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}",
        ("eyj",),
    ),
    _seesaw_rule(
        "seesaw-auth-header",
        r"(?i)(?:\bauthorization\b[\"']?\s*[:=]\s*[\"']?(?:bearer|basic|token|digest)?\s*"
        r"|\bbearer\s+)([A-Za-z0-9._~+/=-]{8,})",
        ("authorization", "bearer"),
    ),
    _seesaw_rule(
        "seesaw-secret-assignment",
        r"(?i)\b[A-Za-z0-9_.-]*(?:secret|token|passwd|password|apikey|api_key)"
        r"[A-Za-z0-9_.-]*[\"']?\s*[:=]\s*[\"']?([^\s\"',;]{3,})",
        ("secret", "token", "passwd", "password", "apikey", "api_key"),
    ),
    _seesaw_rule(
        "seesaw-high-entropy",
        # 24+ token chars with entropy > 4.0 and key-shaped (see _key_shaped). Hex digests
        # (max entropy 4.0), UUIDs, ULIDs and lowercase slugs are left alone.
        # "=" only as trailing padding, so "KEY=value" splits at the "=". No leading boundary:
        # scanning left to right, a match always starts where a run of token chars starts.
        r"[A-Za-z0-9_+-]{24,}=*",
        entropy=4.0,
        check=_key_shaped,
    ),
)


# SeeSaw rules get their own, anchored allowlist. gitleaks' global one has unanchored
# alternatives (``(?i)^true|false|null$`` matches "false" anywhere), which is gitleaks'
# behaviour for its rules but would let "password=Kq7falseZr2" through ours.
SEESAW_ALLOWLIST = Allowlist(
    condition="OR",
    target="secret",
    regex=compile_re(
        r"^(?i:true|false|null|none|nil|undefined|changeme|redacted)$"
        r"|^\$\{?[A-Za-z_][A-Za-z0-9_]*\}?$"
        r"|^\$\{\{[^}]*\}\}$|^\{\{[^}]*\}\}$|^%[A-Za-z_]+%$|^<[^<>]*>$|^\*+$|^[xX]+$"
    ),
    stopwords=(),
    has_paths_or_commits=False,
)


class GitleaksScrubber:
    """Thread-safe after construction (compiled patterns are immutable)."""

    def __init__(self, rules: RuleSet | None = None, budget_ms: float = DEFAULT_BUDGET_MS):
        base = rules or load_rules()
        self._rules: tuple[Rule, ...] = base.rules + tuple(r for r, _ in SEESAW_RULES)
        self._checks: dict[str, Callable[[str], bool]] = {
            r.id: c for r, c in SEESAW_RULES if c is not None
        }
        self._allowlist = base.allowlist
        self._budget_s = budget_ms / 1000.0
        self._version = base.version

    @property
    def version(self) -> str:
        return self._version

    @property
    def rule_count(self) -> int:
        return len(self._rules)

    def scrub(self, value: str) -> tuple[str, Mapping[str, int]]:
        value.encode("utf-8")  # a lone surrogate raises here: fail closed
        deadline = time.monotonic() + self._budget_s
        counts: Counter[str] = Counter()

        text, n = USERINFO_RE.subn(r"\1", value)
        if n:
            counts[USERINFO_RULE] += n

        markers = [m.span() for m in MARKER_RE.finditer(text)]
        lowered = text.lower()
        findings: list[tuple[int, int, str]] = []
        for rule in self._rules:
            if time.monotonic() > deadline:
                raise ScrubBudgetExceeded(f"over {self._budget_s * 1000:.0f} ms")
            if rule.keywords and not any(k in lowered for k in rule.keywords):
                continue
            for m in rule.regex.finditer(text):
                span = self._finding(rule, m, text, markers)
                if span is not None:
                    findings.append((*span, rule.id))

        if not findings:
            return text, dict(counts)
        out = []
        cursor = 0
        for start, end, rid in _merge(findings):
            out.append(text[cursor:start])
            out.append(f"[REDACTED:{rid}]")
            counts[rid] += 1
            cursor = end
        out.append(text[cursor:])
        return "".join(out), dict(counts)

    def _finding(
        self, rule: Rule, m: Any, text: str, markers: list[tuple[int, int]]
    ) -> tuple[int, int] | None:
        m_start, m_end = m.span()
        # gitleaks trims newlines around the match
        while m_start < m_end and text[m_start] == "\n":
            m_start += 1
        while m_end > m_start and text[m_end - 1] == "\n":
            m_end -= 1
        if m_start == m_end:
            return None
        start, end = m_start, m_end
        groups = len(m.groups())
        if rule.secret_group and rule.secret_group <= groups:
            start, end = m.span(rule.secret_group)
        else:
            for g in range(1, groups + 1):
                s, e = m.span(g)
                if s >= 0 and e > s:
                    start, end = s, e
                    break
        if start < 0 or end <= start:
            return None
        secret = text[start:end]
        if rule.entropy and shannon_entropy(secret) <= rule.entropy:
            return None
        check = self._checks.get(rule.id)
        if check is not None and not check(secret):
            return None
        if any(s < end and start < e for s, e in markers):
            return None  # already redacted (idempotent re-scrub)
        match = text[m_start:m_end]
        line_start = text.rfind("\n", 0, m_start) + 1
        line_end = text.find("\n", m_end)
        line = text[line_start : len(text) if line_end < 0 else line_end]
        if rule.id.startswith("seesaw-"):
            if SEESAW_ALLOWLIST.allows(secret, match, line):
                return None
        elif self._allowlist is not None and self._allowlist.allows(secret, match, line):
            return None
        if any(a.allows(secret, match, line) for a in rule.allowlists):
            return None
        if rule.redact_group:
            return start, end
        # Whole match, without the delimiters some rules consume around the value.
        while m_start < m_end and text[m_start] in _DELIMITERS:
            m_start += 1
        while m_end > m_start and text[m_end - 1] in _DELIMITERS:
            m_end -= 1
        return (m_start, m_end) if m_end > m_start else (start, end)


def _merge(findings: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    """Union overlapping spans. A region keeps the id of its first finding, then the longest,
    then a gitleaks rule over a SeeSaw one (``github-pat`` says more than ``seesaw-high-entropy``).
    """
    ordered = sorted(findings, key=lambda f: (f[0], -f[1], f[2].startswith("seesaw-"), f[2]))
    merged: list[tuple[int, int, str]] = []
    for start, end, rid in ordered:
        if merged and start < merged[-1][1]:
            s, e, r = merged[-1]
            merged[-1] = (s, max(e, end), r)
        else:
            merged.append((start, end, rid))
    return merged
