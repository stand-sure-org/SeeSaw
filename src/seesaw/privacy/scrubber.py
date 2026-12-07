"""``GitleaksScrubber``: redact secrets with the vendored gitleaks rules plus SeeSaw's own.

Implements the gate's ``Scrubber`` port (``scrub(value) -> (text, {rule_id: count})``) and is
what capture will call (K1). Every failure raises: a lone surrogate (``UnicodeEncodeError``), a
blown time budget (``ScrubBudgetExceeded``); callers drop the frame (DESIGN 5.1, fail closed).

Redaction replaces each finding with ``[REDACTED:<rule_id>]``: the whole match for gitleaks
rules (trimmed of quotes and whitespace), the secret group for SeeSaw's. Overlapping spans
are merged into one region, named after the finding that starts first, then the longest, then
a gitleaks rule over a SeeSaw one, and counted once.
URL userinfo (``scheme://user:pass@host``, up to the last ``@`` before the path) is removed
outright, not replaced by a marker, so a URL stays parseable.

Scrubbing is idempotent: an existing marker (``[REDACTED:<id>]`` with an id this scrubber can
emit) is copied through. A finding whose secret lies wholly inside markers is ignored; one that
only overlaps a marker is clipped to the text around it, so nothing outside the marker leaks.
``scrub(scrub(x)[0])`` returns the same text and no counts (the gate re-scrubs capture's output
and merges both counts).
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

# Greedy and "@" allowed inside, so userinfo runs to the last "@" before "/", "?" or "#"
# (WHATWG): "https://u:p@ss@host" loses "u:p@ss@", not just "u:p@".
USERINFO_RE = re2.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)([^\s/?#\[\]]+@)")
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


AWS_SECRET_LEN = 40
BASE64_MIN_ENTROPY = 4.3
"""Random base64 of 40 chars scores 4.38 and up (2,000 samples); the 40-char paths tried 3.9-4.3."""
PADDED_MIN_ENTROPY = 4.0
MAX_WORDY = 0.45
"""Paths are words: the share of characters in runs of 3+ lowercase letters. 0 of 242 real
40-char path runs (about 700,000 real paths from system and developer directories) were
under it, and 0.4% of random keys over it (DESIGN 5.1)."""
_WORD_RUN = compile_re(r"[a-z]{3,}")
_NUMBER_SEGMENT = compile_re(r"\A[0-9]{2,}\z")
"""A path segment that is a number (``14``, ``2018``, ``000001``): rare inside a random key."""
_WORD_SEGMENT = compile_re(r"\A[A-Z]?[a-z]{4,}\z")
"""A path segment that is a word (``share``, ``Support``); about 1% of random keys have one,
so it is only held against a window glued to more text, where paths are the common case."""


def _wordy(body: str) -> float:
    return sum(len(w) for w in _WORD_RUN.findall(body)) / len(body)


def _base64_shaped(secret: str, *, glued: bool = False) -> bool:
    """A bare standard-base64 secret: exactly 40 chars with a "/" or "+" (the AWS secret access
    key shape), or ``=``-padded and 32+ chars. Either way: upper, lower and a digit or "+"; few
    slashes; high entropy; not made of words (``_wordy``); no segment that is a number. When it
    is only part of a longer run (``glued`` by "/" to more text), no segment may be a word: that is
    what keeps windows of paths such as ``…/include/llvm/Support/UnicodeCharRanges`` and
    ``backup/<ulid>/chunks`` out."""
    body = secret.rstrip("=")
    padded = body != secret
    if not padded and (len(secret) != AWS_SECRET_LEN or not any(c in "/+" for c in secret)):
        return False
    if padded and len(body) < 32:
        return False
    upper = any(c.isupper() for c in body)
    lower = any(c.islower() for c in body)
    other = any(c.isdigit() or c == "+" for c in body)
    if not (upper and lower and other):
        return False
    if body.count("/") > (2 + len(body) // 32 if padded else 4):
        return False
    if _wordy(body) >= MAX_WORDY:
        return False
    segments = body.split("/")
    if any(_NUMBER_SEGMENT.search(g) for g in segments):
        return False
    if glued and any(_WORD_SEGMENT.search(g) for g in segments):
        return False
    return shannon_entropy(body) > (PADDED_MIN_ENTROPY if padded else BASE64_MIN_ENTROPY)


PADDED_TAILS = 6
"""Padded candidates tried in a run, longest first: the whole run, then from after each of its
last slashes (so a path in front of a base64 file name is not taken with it)."""


def _base64_windows(run: str) -> list[tuple[int, int]]:
    """The secret-shaped spans in a base64 run, which can be glued by "/" to a path or another
    token: 40-char windows that start at the run's start or after a "/" and end at its end or
    before a "/", and the longest padded tail that passes. Linear: one 40-char check per slash
    and a bounded number of tail checks."""
    starts = [0] + [i + 1 for i, c in enumerate(run) if c == "/"]
    found: list[tuple[int, int]] = []
    if run.endswith("="):
        for s in dict.fromkeys([0, *starts[-PADDED_TAILS:]]):
            if _base64_shaped(run[s:], glued=s > 0):
                found.append((s, len(run)))
                break
    for s in starts:
        e = s + AWS_SECRET_LEN
        bounded = e <= len(run) and (e == len(run) or run[e] == "/")
        if bounded and _base64_shaped(run[s:e], glued=not (s == 0 and e == len(run))):
            found.append((s, e))
    return found


SEESAW_LOCATORS: Mapping[str, Callable[[str], list[tuple[int, int]]]] = {
    "seesaw-base64-secret": _base64_windows,
}
"""Rules whose match is only a candidate region: the locator returns the spans (relative to the
secret) to redact, each held to the same marker and allowlist checks as a whole secret."""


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


_PRIVATE_KEY_BEGIN = compile_re(r"-----BEGIN[ A-Z0-9]*PRIVATE KEY(?: BLOCK)?-----")

# DESIGN 5.1 "additional deterministic rules". Ids are prefixed so they never collide with
# gitleaks ids. The global gitleaks allowlist applies to them too (true/false/null, $VAR, ...).
SEESAW_RULES: tuple[tuple[Rule, Callable[[str], bool] | None], ...] = (
    _seesaw_rule(
        "seesaw-private-key-block",
        # Whole PEM/OpenSSH block, also when the END line was cut off (a head clip).
        r"-----BEGIN[ A-Z0-9]*PRIVATE KEY(?: BLOCK)?-----(?s:.)*?"
        r"(?:-----END[ A-Z0-9]*PRIVATE KEY(?: BLOCK)?-----|\z)",
        ("-----begin",),
    ),
    _seesaw_rule(
        "seesaw-private-key-tail",
        # The mirror case (PR #22): a terminal tail kept the END line and lost BEGIN, so the
        # body runs from the start of the text. RE2 has no lookahead: the check rejects a
        # match that contains a BEGIN line, which the block rule above already covers.
        r"\A(?s:.)*?-----END[ A-Z0-9]*PRIVATE KEY(?: BLOCK)?-----",
        ("-----end",),
        check=lambda secret: _PRIVATE_KEY_BEGIN.search(secret) is None,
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
        r"(?i)\b[A-Za-z0-9_.-]*(?:secret|token|passwd|password|pass_?phrase|api[-_]?key)"
        r"[A-Za-z0-9_.-]*[\"']?\s*[:=]\s*"
        # A quoted value is taken whole, spaces included, up to its closing quote or the end
        # of the line (a cut-off value); otherwise the bare value up to a delimiter.
        r"(?:\"([^\"\n]{3,})\"?|'([^'\n]{3,})'?|([^\s\"',;]{3,}))",
        (
            "secret",
            "token",
            "passwd",
            "password",
            "passphrase",
            "pass_phrase",
            "apikey",
            "api_key",
            "api-key",
        ),
    ),
    _seesaw_rule(
        "seesaw-cli-secret-flag",
        # A space-separated long flag (``--password VALUE``, ``--db-password``, ``--api-key``,
        # ``--access-token``); the "=" form is the assignment rule's. The value must not start
        # with "-" (``--with-token --hostname`` is two flags). ``-p`` is not covered: it means
        # "port", "parents" or "pattern" far more often than "password" (DESIGN 5.1).
        # A bare value stops at "--", so a flag glued to it (``A=--password B``) is matched
        # on its own instead of swallowed; the start needs no boundary for the same reason.
        r"(?i)--(?:[a-z0-9]+[-_])*"
        # "%20": the same flag in a URL path, as display_url leaves a space.
        r"(?:password|passwd|pass[-_]?phrase|token|secret|api[-_]?key)(?:[ \t]+|%20)"
        r"(?:\"([^\"\n]{3,})\"?|'([^'\n]{3,})'?|([^\s\"'-](?:[^\s\"'-]|-[^\s\"'-]){2,}))",
        ("pass", "token", "secret", "api"),
    ),
    _seesaw_rule(
        "seesaw-cookie-header",
        # The whole value of a Cookie / Set-Cookie header, to the end of the line: names and
        # values alike (RE2 cannot capture each pair, and a name can be a session id too).
        # Needs an "=" in it, so "cookie: none" in prose stays.
        r"(?i)\b(?:set-)?cookie[\"']?[ \t]*:[ \t]*[\"']?([^\r\n]*=[^\r\n]*)",
        ("cookie",),
    ),
    _seesaw_rule(
        "seesaw-session-id",
        # session_id / sessionid / PHPSESSID / JSESSIONID / sid with a 16+ char hex or base64
        # value (hex is below the high-entropy rule's threshold). "sid" only as a whole word.
        r"(?i)\b(?:[a-z0-9_.-]*sess(?:ion)?[_-]?id|sid)[\"']?[ \t]*[:=][ \t]*[\"']?"
        r"([A-Za-z0-9+/_-]{16,}={0,2})",
        ("sess", "sid"),
    ),
    _seesaw_rule(
        "seesaw-pin",
        # Its own narrow rule, not a key in the assignment rule (whose key may sit inside a
        # word: "spinning=", "mapping:"). Whole word ``pin`` / ``pin_code``, digits only.
        r"(?i)\bpin(?:[_-]?code)?[\"']?[ \t]*[:=][ \t]*[\"']?(\d{4,12})\b",
        ("pin",),
    ),
    _seesaw_rule(
        "seesaw-base64-secret",
        # Standard base64 with "/" or "+", which the high-entropy rule splits at "/" and so
        # redacts only in pieces. Narrow on purpose (DESIGN 5.1): the run is only a candidate;
        # _base64_windows picks the secret-shaped parts of it (see _base64_shaped).
        r"[A-Za-z0-9/+]{32,}={0,2}",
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

    def __init__(
        self,
        rules: RuleSet | None = None,
        budget_ms: float = DEFAULT_BUDGET_MS,
        clock: Callable[[], float] = time.monotonic,
    ):
        base = rules or load_rules()
        self._rules: tuple[Rule, ...] = base.rules + tuple(r for r, _ in SEESAW_RULES)
        self._checks: dict[str, Callable[[str], bool]] = {
            r.id: c for r, c in SEESAW_RULES if c is not None
        }
        self._allowlist = base.allowlist
        self._budget_s = budget_ms / 1000.0
        self._clock = clock
        self._version = base.version
        # Only markers this scrubber can emit are protected: "[REDACTED:<token>]" in captured
        # text is not a marker, so the token inside it is still found.
        ids = sorted({r.id for r in self._rules} | {USERINFO_RULE}, key=len, reverse=True)
        self._marker_re = compile_re(
            r"\[REDACTED:(?:" + "|".join(re2.escape(i) for i in ids) + r")\]"
        )

    @property
    def version(self) -> str:
        return self._version

    @property
    def rule_count(self) -> int:
        return len(self._rules)

    @property
    def marker_re(self) -> Any:
        """Matches the markers this scrubber emits (and protects on re-scrub)."""
        return self._marker_re

    def _check_budget(self, deadline: float) -> None:
        if self._clock() > deadline:
            raise ScrubBudgetExceeded(f"over {self._budget_s * 1000:.0f} ms")

    def scrub(self, value: str) -> tuple[str, Mapping[str, int]]:
        text, spans, userinfo = self.redaction_spans(value)
        counts: Counter[str] = Counter()
        if userinfo:
            counts[USERINFO_RULE] += userinfo
        out = []
        cursor = 0
        for start, end, rid in spans:
            out.append(text[cursor:start])
            out.append(f"[REDACTED:{rid}]")
            counts[rid] += 1
            cursor = end
        out.append(text[cursor:])
        return "".join(out), dict(counts)

    def redaction_spans(self, value: str) -> tuple[str, list[tuple[int, int, str]], int]:
        """What ``scrub`` replaces: the text after URL userinfo removal, the merged
        ``(start, end, rule_id)`` spans in it, and how many userinfo parts were removed.
        Raises as ``scrub`` does (the cross-check uses the spans to check every character).
        """
        value.encode("utf-8")  # a lone surrogate raises here: fail closed
        deadline = self._clock() + self._budget_s
        text, userinfo = USERINFO_RE.subn(r"\1", value)

        markers = [m.span() for m in self._marker_re.finditer(text)]
        lowered = text.lower()
        findings: list[tuple[int, int, str]] = []
        for rule in self._rules:
            self._check_budget(deadline)
            if rule.keywords and not any(k in lowered for k in rule.keywords):
                continue
            for m in rule.regex.finditer(text):
                findings += [(s, e, rule.id) for s, e in self._finding(rule, m, text, markers)]
        self._check_budget(deadline)
        if not findings:
            return text, [], userinfo
        merged = _merge(findings)
        self._check_budget(deadline)
        return text, merged, userinfo

    def _finding(
        self, rule: Rule, m: Any, text: str, markers: list[tuple[int, int]]
    ) -> list[tuple[int, int]]:
        """The spans to redact for one regex match: none, one, or several when the redacted
        region overlaps existing markers (the markers themselves are kept)."""
        m_start, m_end = m.span()
        # gitleaks trims newlines around the match
        while m_start < m_end and text[m_start] == "\n":
            m_start += 1
        while m_end > m_start and text[m_end - 1] == "\n":
            m_end -= 1
        if m_start == m_end:
            return []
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
            return []
        secret = text[start:end]
        if rule.entropy and shannon_entropy(secret) <= rule.entropy:
            return []
        check = self._checks.get(rule.id)
        if check is not None and not check(secret):
            return []
        locate = SEESAW_LOCATORS.get(rule.id)
        if locate is not None:
            pieces: list[tuple[int, int]] = []
            for s, e in locate(secret):
                part = text[start + s : start + e]
                if not SEESAW_ALLOWLIST.allows(part, part, part):
                    pieces += _outside(start + s, start + e, markers, text)
            return pieces
        if not _outside(start, end, markers, text):
            return []  # the secret is already redacted (idempotent re-scrub)
        match = text[m_start:m_end]
        line_start = text.rfind("\n", 0, m_start) + 1
        line_end = text.find("\n", m_end)
        line = text[line_start : len(text) if line_end < 0 else line_end]
        if rule.id.startswith("seesaw-"):
            if SEESAW_ALLOWLIST.allows(secret, match, line):
                return []
        elif self._allowlist is not None and self._allowlist.allows(secret, match, line):
            return []
        if any(a.allows(secret, match, line) for a in rule.allowlists):
            return []
        if rule.redact_group:
            return _outside(start, end, markers, text)
        # Whole match, without the delimiters some rules consume around the value.
        return _outside(m_start, m_end, markers, text) or _outside(start, end, markers, text)


def _outside(
    start: int, end: int, markers: list[tuple[int, int]], text: str | None = None
) -> list[tuple[int, int]]:
    """``[start, end)`` minus the marker spans. With ``text``, each piece is trimmed of
    delimiters and empty pieces dropped; without, any non-empty piece counts."""
    pieces: list[tuple[int, int]] = []
    cursor = start
    for s, e in markers:
        if e <= cursor or s >= end:
            continue
        if s > cursor:
            pieces.append((cursor, s))
        cursor = max(cursor, e)
    if cursor < end:
        pieces.append((cursor, end))
    if text is None:
        return pieces
    trimmed = []
    for s, e in pieces:
        while s < e and text[s] in _DELIMITERS:
            s += 1
        while e > s and text[e - 1] in _DELIMITERS:
            e -= 1
        if e > s:
            trimmed.append((s, e))
    return trimmed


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
