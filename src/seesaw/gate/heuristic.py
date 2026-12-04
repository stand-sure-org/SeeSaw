"""``HeuristicAnswerer``: DESIGN 8 Heuristic v1 rules, answering the Julia-shaped questions.

Pure and deterministic: no clock, no state (the model passes duplicate/delta context in
``GateState``). Confidence is the rule's strength (0.5-0.95); the rest of the probability
mass is spread evenly over the other options, so the chosen option is always the argmax.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import urlsplit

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
_CODE_PUNCT = frozenset("{}()[];=<>")
CODE_DENSITY = 0.08
CODE_MIN_CHARS = 40

TERMINAL_BUNDLES = frozenset(
    {"com.mitchellh.ghostty", "com.googlecode.iterm2", "com.apple.Terminal"}
)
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
CHAT_BUNDLES = frozenset(
    {
        "com.tinyspeck.slackmacgap",
        "com.microsoft.teams2",
        "com.hnc.Discord",
        "com.apple.MobileSMS",
        "net.whatsapp.WhatsApp",
        "com.anthropic.claudefordesktop",
    }
)


@dataclass(frozen=True, slots=True)
class HeuristicConfig:
    min_text_chars: int = 12
    terminal_bundles: frozenset[str] = TERMINAL_BUNDLES
    chat_hosts: frozenset[str] = CHAT_HOSTS
    """Matched on the URL host itself or any subdomain of it."""
    chat_bundles: frozenset[str] = CHAT_BUNDLES


@dataclass(frozen=True, slots=True)
class HeuristicAnswerer:
    config: HeuristicConfig = field(default_factory=HeuristicConfig)
    method: str = METHOD

    def answer(self, state: GateState, questions: Mapping[str, Question]) -> Mapping[str, Answer]:
        rules = {
            "disposition": self._disposition,
            "label": self._label,
            "actionable": self._actionable,
        }
        out: dict[str, Answer] = {}
        for key, question in questions.items():
            choice, confidence = rules[key](state)  # unknown question -> KeyError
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
        browser = ev.adapter.id == "browser" or bool(ev.window.url)
        # A browser title is page prose ("Next.js docs"); its URL path names the file.
        named = ev.window.document, _url_path(ev.window.url) if browser else ev.window.title
        if any(CODE_FILE_RE.search(v) for v in named if v):
            return "code", 0.85
        if ev.app.bundle_id in self.config.chat_bundles or self._is_chat_host(ev.window.url):
            return "form_or_chat", 0.8
        if browser:
            return "web_page", 0.75
        if _code_like(text):
            return "code", 0.65
        if len(text.split()) >= 3:
            return "prose", 0.6
        return "other", 0.5

    def _actionable(self, state: GateState) -> tuple[str, float]:
        label, _ = self._label(state)
        yes = {"error_output": 0.85, "form_or_chat": 0.6, "code": 0.35}.get(label, 0.2)
        return ("yes", yes) if yes >= 0.5 else ("no", 1 - yes)

    # --- helpers -----------------------------------------------------------------------

    def _is_terminal(self, ev: RawEvent) -> bool:
        return ev.adapter.id == "terminal" or ev.app.bundle_id in self.config.terminal_bundles

    def _is_chat_host(self, url: str | None) -> bool:
        if not url:
            return False
        host = (urlsplit(url).hostname or "").lower()
        return any(host == h or host.endswith("." + h) for h in self.config.chat_hosts)


def _text(ev: RawEvent) -> str:
    return ev.text.value.strip() if ev.text else ""


def _url_path(url: str | None) -> str | None:
    return urlsplit(url).path if url else None


def _code_like(text: str) -> bool:
    if len(text) < CODE_MIN_CHARS:
        return False
    return sum(c in _CODE_PUNCT for c in text) / len(text) >= CODE_DENSITY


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
