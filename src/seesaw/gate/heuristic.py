"""``HeuristicAnswerer``: DESIGN 8 Heuristic v1 rules, answering the Julia-shaped questions.

Pure and deterministic: no clock, no state (the model passes duplicate/delta context in
``GateState``). Confidence is the rule's strength (0.5-0.95); the rest of the probability
mass is spread evenly over the other options, so the chosen option is always the argmax.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import SplitResult, urlsplit

from seesaw.contracts.models import RawEvent
from seesaw.gate.questions import Answer, GateState, Question

METHOD = "heuristic-v1"

# DESIGN 8: error|Traceback|FAIL|panic|exception|exit code [1-9]. "error"/"exception" end
# a word (so "AssertionError" and "NullReferenceException" match, "errors.log" does not);
# FAIL/FAILED and Traceback are case-sensitive, so "failure-free" does not match.
# No nested quantifiers: linear time on the 16 KiB worst case.
ERROR_RE = re.compile(
    r"(?i:error\b|exception\b|\bpanic(?:ked)?\b|\bexit code [1-9])"
    r"|\bTraceback\b|\bFAIL(?:ED)?\b|\bERR!"
)
CODE_FILE_RE = re.compile(
    r"\.(?:py|pyi|ts|tsx|js|jsx|mjs|go|rs|cs|fs|java|kt|swift|rb|php|c|h|cc|cpp|hpp|"
    r"sh|bash|zsh|sql|json|ya?ml|toml|ini|xml|csproj|sln|gradle|lua|scala|ex|exs|zig|vue|svelte)"
    r"(?:\b|$)",
    re.IGNORECASE,
)
_CODE_PUNCT = "{}()[];=<>"
CODE_DENSITY = 0.08
CODE_MIN_CHARS = 40

TERMINAL_BUNDLES = frozenset(
    {
        "com.mitchellh.ghostty",
        "com.googlecode.iterm2",
        "com.apple.Terminal",
        "dev.zellij.Zellij",
    }
)
"""The same apps as capture's ``TERMINAL_BUNDLE_IDS`` (a test compares them)."""
CHAT_HOSTS = frozenset(
    {
        "claude.ai",
        "chatgpt.com",
        "chat.openai.com",
        "gemini.google.com",
        "app.slack.com",
        "teams.microsoft.com",
        "discord.com",
        "web.whatsapp.com",
        "messages.google.com",
    }
)
CODE_HOSTS = frozenset(
    {
        "github.com",
        "gist.github.com",
        "raw.githubusercontent.com",
        "gitlab.com",
        "bitbucket.org",
        "codeberg.org",
        "sourcegraph.com",
    }
)
CHAT_BUNDLES = frozenset(
    {
        "com.tinyspeck.slackmacgap",
        "com.microsoft.teams2",
        "com.hnc.Discord",
        "com.apple.MobileSMS",
        "net.whatsapp.WhatsApp",
        "com.anthropic.claudefordesktop",
        "com.anthropic.aibo.macOS",  # Claude Duet
    }
)

BROWSER_ADAPTERS = frozenset({"browser", "safari"})
"""Capture adapter ids of browsers (K4: Chromium family, and Safari with no wake)."""


@dataclass(frozen=True, slots=True)
class HeuristicConfig:
    min_text_chars: int = 12
    terminal_bundles: frozenset[str] = TERMINAL_BUNDLES
    chat_hosts: frozenset[str] = CHAT_HOSTS
    """Matched on the URL host itself or any subdomain of it."""
    chat_bundles: frozenset[str] = CHAT_BUNDLES
    code_hosts: frozenset[str] = CODE_HOSTS
    """Browser URLs on these hosts (or subdomains) are ``code`` when the path names a code file."""


@dataclass(frozen=True, slots=True)
class HeuristicAnswerer:
    config: HeuristicConfig = field(default_factory=HeuristicConfig)
    method: str = METHOD

    def answer(self, state: GateState, questions: Mapping[str, Question]) -> Mapping[str, Answer]:
        label = self._label(state)  # computed once; actionable derives from it
        verdicts = {
            "disposition": self._disposition(state),
            "label": label,
            "actionable": _actionable(label[0]),
        }
        out: dict[str, Answer] = {}
        for key, question in questions.items():
            choice, confidence = verdicts[key]  # unknown question -> KeyError
            if question["type"] == "noul":
                out[key] = _noul(confidence if choice == "yes" else 1 - confidence)
            else:
                out[key] = _choice(question["options"], choice, confidence)
        return out

    # --- rules -------------------------------------------------------------------------

    def _disposition(self, state: GateState) -> tuple[str, float]:
        ev = state.event
        if ev.event_type == "visual":
            return "publish", 0.95  # never dropped, deduped or aggregated (DESIGN 8)
        if state.duplicate:
            return "drop", 0.95
        text = _text(ev)
        if not text and not state.window_changed:
            return "drop", 0.9
        if text and len(text) < self.config.min_text_chars:
            return "drop", 0.8
        if not ev.window.title and not state.text_changed:
            return "drop", 0.7
        return "aggregate", 0.8

    def _label(self, state: GateState) -> tuple[str, float]:
        ev = state.event
        if ev.event_type == "visual":
            return "visual_only", 0.95
        text = _text(ev)
        if self._is_terminal(ev):
            if text and ERROR_RE.search(text):
                return "error_output", 0.9
            return "terminal_output", 0.8
        browser = ev.adapter.id in BROWSER_ADAPTERS or bool(ev.window.url)
        # A browser title is page prose ("Next.js docs"), and on most sites a URL path ending
        # in .php or .json is a page or an API, so only code hosts' paths name a code file.
        if browser:
            on_code_host = _host_in(ev.window.url, self.config.code_hosts)
            named = ev.window.document, _url_path(ev.window.url) if on_code_host else None
        else:
            named = ev.window.document, ev.window.title
        if any(CODE_FILE_RE.search(v) for v in named if v):
            return "code", 0.85
        if ev.app.bundle_id in self.config.chat_bundles or _host_in(
            ev.window.url, self.config.chat_hosts
        ):
            return "form_or_chat", 0.8
        if browser:
            return "web_page", 0.75
        if _code_like(text):
            return "code", 0.65
        if len(text.split()) >= 3:
            return "prose", 0.6
        return "other", 0.5

    # --- helpers -----------------------------------------------------------------------

    def _is_terminal(self, ev: RawEvent) -> bool:
        return ev.adapter.id == "terminal" or ev.app.bundle_id in self.config.terminal_bundles


def _text(ev: RawEvent) -> str:
    return ev.text.value.strip() if ev.text else ""


def _actionable(label: str) -> tuple[str, float]:
    yes = {"error_output": 0.85, "form_or_chat": 0.6, "code": 0.35}.get(label, 0.2)
    return ("yes", yes) if yes >= 0.5 else ("no", 1 - yes)


def _host_in(url: str | None, hosts: frozenset[str]) -> bool:
    """The URL's host is one of ``hosts`` or a subdomain of one (never a substring match)."""
    parts = _split(url)
    if parts is None:
        return False
    host = (parts.hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in hosts)


def _url_path(url: str | None) -> str | None:
    parts = _split(url)
    return parts.path if parts else None


def _split(url: str | None) -> SplitResult | None:
    """``urlsplit``, or None: a scrubbed URL (``https://[REDACTED:rule]@host/``) or a lone
    ``[`` makes it raise ValueError, which must not fail the event."""
    if not url:
        return None
    try:
        parts = urlsplit(url)
        parts.hostname  # noqa: B018 - validates a bracketed netloc
    except ValueError:
        return None
    return parts


def _code_like(text: str) -> bool:
    if len(text) < CODE_MIN_CHARS:
        return False
    return sum(text.count(c) for c in _CODE_PUNCT) / len(text) >= CODE_DENSITY


def _choice(options: tuple[str, ...], choice: str, confidence: float) -> Answer:
    rest = (1.0 - confidence) / (len(options) - 1)
    probs = {o: (confidence if o == choice else rest) for o in options}
    return {"choice": choice, "probabilities": probs, "confidence": confidence}


def _noul(yes: float) -> Answer:
    return {
        "choice": None,
        "probabilities": {"yes": yes, "no": 1.0 - yes},
        "confidence": max(yes, 1.0 - yes),
    }
