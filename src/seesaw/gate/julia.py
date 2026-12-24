"""``JuliaAnswerer``: the gate's questions answered by Julia 1 over llama-server ``/v1/systemone``.

PLAN J1 (julia-eval DESIGN 2 and 5). Stdlib HTTP only; the server is the sidecar
LaunchAgent (``seesaw.sidecar``: ``llama-server`` with a pinned model file, loopback only).

Probe findings (2026-12-16) that shape this module:
- a ``noul`` question without criteria is meaningless, so ``noul`` questions are asked as a
  described two-option ``choice`` (``action_needed`` / ``no_action``) and mapped back to the
  ``{"yes", "no"}`` shape the heuristic returns;
- option order changes answers, so ``both_orders`` asks each question twice (as given and
  reversed, keys ``<name>~rev``) in one request and averages the probabilities.
"""

from __future__ import annotations

import ipaddress
import json
import math
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from seesaw.gate.questions import Answer, GateState, Question

METHOD = "julia-1"
TEXT_MAX = 4000
"""Characters of event text sent as state (about 1,000 tokens of English; the limit is 8,192)."""
STATE_BYTES_MAX = 7168
"""UTF-8 bytes of the state as sent. Its tokenizer is byte-level BPE, so tokens <= bytes plus a
few (a leading metaspace, digit-run boundaries: 500 digits are 501 tokens). The largest
question with its framing is 116 tokens, so about 900 of the sidecar's 8,192-token batch
stay free. Characters do not bound tokens: 4,000 CJK characters were 8,549 (2026-12-23)."""
WINDOW_BYTES = {"title": 512, "document": 512, "url": 1024}
"""Over budget, the window fields are cut to these shares of JSON bytes first, so the text
keeps the rest even when a window field is mostly escapes."""
REV = "~rev"
NOUL_OPTIONS = ("action_needed", "no_action")

CRITERIA: Mapping[str, Mapping[str, str]] = {
    "disposition": {
        "publish": "new, important context the user's assistant should see right away",
        "aggregate": "new context worth keeping, merged with what follows in the same window",
        "drop": "noise: a repeat, an unchanged window, or too little information to be useful",
    },
    "label": {
        "error_output": "a failure, error message, stack trace, crash or failing test output",
        "code": "source code, a diff, or a config file being read or edited",
        "terminal_output": "shell commands and their ordinary, non-error output",
        "web_page": "an ordinary web page being read: article, docs, search results, dashboard",
        "prose": "a document, note or long text being written or read",
        "form_or_chat": "a message, chat, email or form the user is reading or filling in",
        "visual_only": "a screenshot or image with no meaningful text",
        "other": "none of the above",
    },
    "actionable": {
        "action_needed": "the user must fix, answer, review or do something because of this",
        "no_action": "informational only; nothing here needs the user to act",
    },
}


class JuliaError(Exception):
    """The server could not be reached, timed out, or gave an unusable reply."""


@dataclass(frozen=True, slots=True)
class CallStats:
    elapsed_ms: float
    input_tokens: int
    model: str


def render_state(state: GateState) -> dict[str, Any]:
    """The event as Julia's ``state`` object (DESIGN 5), cut to ``STATE_BYTES_MAX``."""
    ev = state.event
    text = ev.text.value if ev.text else ""
    rendered = {
        "app": ev.app.name,
        "bundle_id": ev.app.bundle_id,
        "adapter": ev.adapter.id,
        "title": ev.window.title,
        "document": ev.window.document,
        "url": ev.window.url,
        "text": text[:TEXT_MAX],
        "text_source": ev.text.source if ev.text else None,
        "text_truncated": len(text) > TEXT_MAX or bool(ev.text and ev.text.truncated),
        "duplicate_of_recent": state.duplicate,
        "window_changed": state.window_changed,
        "text_changed": state.text_changed,
    }
    return _fit(rendered)


def _size(rendered: Mapping[str, Any]) -> int:
    return len(json.dumps(rendered, ensure_ascii=False).encode())


def _fit(rendered: dict[str, Any]) -> dict[str, Any]:
    """Over budget: the window fields to their shares, then the tail of the text, then the
    window fields again. Each cut keeps the share of a value's bytes that its JSON can keep
    (escapes make the two differ), and always drops something, so the loops end."""
    if _size(rendered) <= STATE_BYTES_MAX:
        return rendered
    text = rendered["text"]
    for key, share in WINDOW_BYTES.items():
        while rendered[key] and (over := _sent(rendered[key]) - share) > 0:
            rendered[key] = _shrink(rendered[key], over)
    for key in ("text", *WINDOW_BYTES):
        while (over := _size(rendered) - STATE_BYTES_MAX) > 0 and rendered[key]:
            rendered[key] = _shrink(rendered[key], over)
    if rendered["text"] != text:
        rendered["text_truncated"] = True
    return rendered


def _cut(value: str, nbytes: int) -> str:
    return value.encode()[: max(0, nbytes)].decode(errors="ignore")


def _sent(value: str) -> int:
    """Bytes of ``value`` as a JSON string, without the quotes."""
    return len(json.dumps(value, ensure_ascii=False).encode()) - 2


def _shrink(value: str, over: int) -> str:
    """``value`` less about ``over`` bytes of its JSON."""
    raw = len(value.encode())
    sent = _sent(value)
    keep = raw * max(0, sent - over) // sent
    return _cut(value, min(keep, raw - 1))


class JuliaAnswerer:
    """Implements the gate's ``Answerer`` port against a ``/v1/systemone`` server."""

    def __init__(self, url: str, *, timeout_s: float = 2.0, both_orders: bool = False) -> None:
        check_url(url)
        self._endpoint = url.rstrip("/") + "/v1/systemone"
        self._timeout_s = timeout_s
        self._both_orders = both_orders
        # urllib honours http_proxy and the system proxy even for 127.0.0.1, which would send
        # event text to the proxy: use none.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.last_call: CallStats | None = None
        # Per question, with both orders: did the reversed order pick a different option?
        self.last_flips: dict[str, bool] = {}

    @property
    def method(self) -> str:
        return METHOD

    def answer(self, state: GateState, questions: Mapping[str, Question]) -> Mapping[str, Answer]:
        asked: dict[str, dict[str, Any]] = {}
        for name, q in questions.items():
            options = _options(name, q)
            asked[name] = _question(name, q, options)
            if self._both_orders:
                asked[name + REV] = _question(name, q, tuple(reversed(options)))

        reply = self._post({"state": render_state(state), "questions": asked})
        answers = reply.get("answers")
        if not isinstance(answers, dict):
            raise JuliaError("reply has no answers")

        out: dict[str, Answer] = {}
        flips: dict[str, bool] = {}
        for name, q in questions.items():
            keys = [name, name + REV] if self._both_orders else [name]
            options = _options(name, q)
            probs = [_probabilities(answers.get(k), options, k) for k in keys]
            if self._both_orders:
                fwd, rev = (max(options, key=lambda o, p=p: p[o]) for p in probs)
                flips[name] = fwd != rev
            mean = {o: sum(p[o] for p in probs) / len(probs) for o in options}
            if self._both_orders:
                confidence = max(mean.values())
            else:
                confidence = _number(answers[name].get("confidence"), name)
            if q["type"] == "noul":
                # Normalise over the two options: the server's probabilities need not sum to 1.
                total = mean[NOUL_OPTIONS[0]] + mean[NOUL_OPTIONS[1]]
                if total <= 0:
                    raise JuliaError(f"{name}: both options have zero probability")
                yes = mean[NOUL_OPTIONS[0]] / total
                out[name] = {
                    "choice": None,
                    "probabilities": {"yes": yes, "no": 1 - yes},
                    "confidence": max(yes, 1 - yes),
                }
            else:
                out[name] = {
                    "choice": max(options, key=lambda o: mean[o]),
                    "probabilities": mean,
                    "confidence": confidence,
                }
        self.last_flips = flips
        return out

    def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        data = json.dumps(body, ensure_ascii=False).encode()
        req = urllib.request.Request(  # noqa: S310 (scheme checked by check_url)
            self._endpoint, data, {"Content-Type": "application/json"}, method="POST"
        )
        start = time.perf_counter()
        try:
            with self._opener.open(req, timeout=self._timeout_s) as resp:
                raw = resp.read()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise JuliaError(f"request failed: {exc}") from exc
        elapsed_ms = (time.perf_counter() - start) * 1000
        try:
            reply = json.loads(raw)
        except ValueError as exc:
            raise JuliaError("reply is not JSON") from exc
        if not isinstance(reply, dict):
            raise JuliaError("reply is not an object")
        # Usage is telemetry: a malformed value counts as zero rather than failing the answer.
        usage = reply.get("usage")
        tokens = usage.get("input_tokens") if isinstance(usage, dict) else None
        self.last_call = CallStats(
            elapsed_ms=elapsed_ms,
            input_tokens=tokens if isinstance(tokens, int) and not isinstance(tokens, bool) else 0,
            model=str(reply.get("model") or ""),
        )
        return reply


def check_url(url: str) -> None:
    """Raise ``ValueError`` unless ``url`` is http(s) on a loopback host: event text (titles,
    URLs, captured text) must not leave the machine. The message never repeats the URL, which
    may hold a password."""
    if not url.startswith(("http://", "https://")):
        raise ValueError("must be an http(s) URL")
    try:
        parts = urllib.parse.urlsplit(url)
        host, _ = parts.hostname, parts.port  # a bad port raises here
    except ValueError:
        raise ValueError("is not a valid URL") from None
    if not _is_loopback(host):
        raise ValueError("must name a loopback host")


def _is_loopback(host: str | None) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host or "").is_loopback
    except ValueError:
        return False


def _options(name: str, q: Question) -> tuple[str, ...]:
    return NOUL_OPTIONS if q["type"] == "noul" else q["options"]


def _question(name: str, q: Question, options: tuple[str, ...]) -> dict[str, Any]:
    if q["type"] == "score":
        raise ValueError(f"{name}: score questions are not supported")
    described = CRITERIA.get(name, {})
    return {
        "type": "choice",
        "instructions": q["instructions"],
        "criteria": {o: described.get(o) for o in options},
    }


def _probabilities(answer: Any, options: tuple[str, ...], key: str) -> dict[str, float]:
    if not isinstance(answer, dict) or not isinstance(answer.get("probabilities"), dict):
        raise JuliaError(f"{key}: missing or malformed answer")
    probs = {o: _number(answer["probabilities"].get(o), key) for o in options}
    for o, v in probs.items():
        if not 0.0 <= v <= 1.0:
            raise JuliaError(f"{key}: probability of {o} out of range: {v!r}")
    return probs


def _number(value: Any, key: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise JuliaError(f"{key}: expected a finite number, got {value!r}")
    return float(value)
