"""Gemini Decision 2 as an offline reference on the synthetic labelled set (julia-eval DESIGN 9.8).

Dev tooling only: it lives in tests/gate, is never imported by ``seesaw``, and is reached
only through ``labelled_eval.py --reference gemini``. The gate's own rule (``julia.check_url``,
loopback only) is untouched: captured text never leaves the machine.

What keeps it to the synthetic set: ``GeminiAnswerer.answer`` renders the state it would
send and fingerprints every event-derived field in it (``SENT_FIELDS``: app, bundle id,
adapter, title, document, URL, text, text source). Before building any request it refuses
anything whose fingerprint is not a row of ``labelled/events.jsonl``, so a synthetic title
with captured text, or with a real app, is refused too.

Stdlib HTTP only (no SDK). The key goes in the ``x-goog-api-key`` header, never the URL,
and never into an error message.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import math
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from seesaw.gate.julia import CRITERIA, NOUL_OPTIONS, TEXT_MAX, render_state
from seesaw.gate.questions import Answer, GateState, Question

ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/decisions"
MODEL = "gemini-decision-2"
KEY_ENV = "SEESAW_GOOGLE_AI_STUDIO_API_KEY"
EVENTS = Path(__file__).parent / "labelled" / "events.jsonl"
RETRY_CODES = frozenset({429, 500, 503})
ATTEMPTS = 6
SUM_TOLERANCE = 0.05
"""A choice reply's probabilities over the options asked must sum to 1 within this."""
SENT_FIELDS = ("app", "bundle_id", "adapter", "title", "document", "url", "text", "text_source")
"""The event-derived keys of ``render_state``; the rest (flags) describe the gate's state."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A 3xx is an error: urllib would copy ``x-goog-api-key`` onto the target, on any host."""

    def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:
        return None


class GeminiError(Exception):
    """The request failed or the reply was unusable."""


class NotSynthetic(Exception):
    """The event is not one of the synthetic labelled rows; it is never sent."""


def _fingerprint(fields: Mapping[str, Any]) -> str:
    """Of the fields as sent. Without text, ``render_state`` sends text "" and text source
    null, whatever the row says; the text is cut where ``render_state`` cuts it."""
    values = dict.fromkeys(SENT_FIELDS) | {k: fields.get(k) for k in SENT_FIELDS}
    values["text"] = (values["text"] or "")[:TEXT_MAX]
    if not values["text"]:
        values["text_source"] = None
    return hashlib.sha256(json.dumps([values[k] for k in SENT_FIELDS]).encode()).hexdigest()


def synthetic_fingerprints(path: Path = EVENTS) -> frozenset[str]:
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    return frozenset(_fingerprint(r) for r in rows)


def request_questions(questions: Mapping[str, Question]) -> dict[str, Any]:
    """Our questions in the Decisions API's shape, with Julia's criteria text."""
    out: dict[str, Any] = {}
    for name, q in questions.items():
        described = CRITERIA.get(name, {})
        if q["type"] == "noul":
            yes, no = NOUL_OPTIONS
            out[name] = {
                "type": "noul",
                "instructions": q["instructions"],
                "criteria": {
                    "true_description": described[yes],
                    "false_description": described[no],
                },
            }
        elif q["type"] == "choice":
            out[name] = {
                "type": "choice",
                "instructions": q["instructions"],
                "criteria": {o: described.get(o, "") for o in q["options"]},
            }
        else:
            raise ValueError(f"{name}: score questions are not supported")
    return out


class GeminiAnswerer:
    """The gate's ``Answerer`` port against the Decisions API, for the synthetic set only."""

    def __init__(
        self,
        key: str,
        *,
        opener: Any = None,
        sleep: Callable[[float], None] = time.sleep,
        timeout_s: float = 30.0,
    ) -> None:
        if not key:
            raise ValueError("an API key is required")
        self._key = key
        # No proxy, as in ``JuliaAnswerer``, and no redirects: the key header goes to Google only.
        self._opener = opener or urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect()
        )
        self._sleep = sleep
        self._timeout_s = timeout_s
        self._allowed = synthetic_fingerprints()
        self.latency_ms: list[float] = []

    @property
    def method(self) -> str:
        return MODEL

    def answer(self, state: GateState, questions: Mapping[str, Question]) -> Mapping[str, Answer]:
        rendered = render_state(state)
        # The fingerprint is of exactly what goes in the body.
        if _fingerprint(rendered) not in self._allowed:
            raise NotSynthetic("only rows of the synthetic labelled set may be sent")
        body = {
            "model": MODEL,
            "input": json.dumps(rendered, ensure_ascii=False),
            "questions": request_questions(questions),
        }
        answers = self._post(body).get("answers")
        if not isinstance(answers, dict):
            raise GeminiError("reply has no answers")
        return {name: _answer(name, q, answers.get(name)) for name, q in questions.items()}

    def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        data = json.dumps(body, ensure_ascii=False).encode()
        headers = {"Content-Type": "application/json", "x-goog-api-key": self._key}
        for attempt in range(ATTEMPTS):
            req = urllib.request.Request(ENDPOINT, data, headers, method="POST")
            start = time.perf_counter()
            try:
                with self._opener.open(req, timeout=self._timeout_s) as resp:
                    raw = resp.read()
            except urllib.error.HTTPError as exc:
                exc.close()  # release the error response's connection before retrying
                if exc.code in RETRY_CODES and attempt < ATTEMPTS - 1:
                    self._sleep(5.0 * (attempt + 1))
                    continue
                raise GeminiError(f"HTTP {exc.code}") from None
            except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
                # The exception text could echo request details: report its type only.
                raise GeminiError(f"request failed: {type(exc).__name__}") from None
            self.latency_ms.append((time.perf_counter() - start) * 1000)
            try:
                reply = json.loads(raw)
            except ValueError:
                raise GeminiError("reply is not JSON") from None
            if not isinstance(reply, dict):
                raise GeminiError("reply is not an object")
            return reply
        raise GeminiError("gave up after retries")


def _answer(name: str, q: Question, got: Any) -> Answer:
    if not isinstance(got, dict):
        raise GeminiError(f"{name}: missing answer")
    if q["type"] == "noul":
        yes = _probability(got.get("noul"), name)
        return {
            "choice": None,
            "probabilities": {"yes": yes, "no": 1 - yes},
            "confidence": max(yes, 1 - yes),
        }
    probs = got.get("probabilities")
    if not isinstance(probs, dict):
        raise GeminiError(f"{name}: malformed probabilities")
    missing = [o for o in q["options"] if o not in probs]
    if missing:
        raise GeminiError(f"{name}: reply lacks {len(missing)} of the options asked")
    mapped = {o: _probability(probs[o], name) for o in q["options"]}
    if abs(sum(mapped.values()) - 1.0) > SUM_TOLERANCE:
        raise GeminiError(f"{name}: probabilities do not sum to 1")
    return {
        "choice": max(q["options"], key=lambda o: mapped[o]),
        "probabilities": mapped,
        "confidence": max(mapped.values()),
    }


def _probability(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise GeminiError(f"{name}: expected a probability")
    if not 0.0 <= value <= 1.0:
        raise GeminiError(f"{name}: probability out of range")
    return float(value)
