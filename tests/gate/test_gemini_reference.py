"""The Gemini Decision 2 reference: synthetic set only, the request it sends, the answers it maps.

No network: every test injects a fake opener. The reference is dev tooling (tests/gate, not
shipped) and never part of the gate (julia-eval DESIGN 9.8).
"""

from __future__ import annotations

import http.client
import io
import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import labelled_eval as le
import pytest
from gate_fakes import event
from gemini_reference import (
    ENDPOINT,
    MODEL,
    GeminiAnswerer,
    GeminiError,
    NotSynthetic,
)

from seesaw.gate.julia import CRITERIA
from seesaw.gate.questions import LABELS, QUESTIONS, GateState

KEY = "test-key-not-real"


def reply(label: str = "code", disposition: str = "aggregate", noul: float = 0.8) -> dict[str, Any]:
    return {
        "answers": {
            "label": {
                "type": "choice",
                "choice": label,
                "probabilities": {o: (0.93 if o == label else 0.01) for o in LABELS},
                "confidence": 0.93,
            },
            "disposition": {
                "type": "choice",
                "choice": disposition,
                "probabilities": {"publish": 0.1, "aggregate": 0.8, "drop": 0.1},
                "confidence": 0.8,
            },
            "actionable": {"type": "noul", "noul": noul, "confidence": max(noul, 1 - noul)},
        },
        "usage": {"total_input_tokens": 500, "total_output_tokens": 0},
    }


class FakeOpener:
    def __init__(self, *responses: Any) -> None:
        self.responses = list(responses)
        self.requests: list[urllib.request.Request] = []

    def open(self, req: urllib.request.Request, timeout: float) -> Any:
        self.requests.append(req)
        nxt = self.responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return io.BytesIO(json.dumps(nxt).encode() if not isinstance(nxt, bytes) else nxt)


def http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(ENDPOINT, code, "err", {}, io.BytesIO(b'{"error":{}}'))  # type: ignore[arg-type]


def synthetic_state(n: int = 0) -> GateState:
    row = le.rows()[n]
    ev = event(
        n + 1,
        bundle_id=row["bundle_id"],
        app=row["app"],
        adapter=row["adapter"],
        title=row["title"],
        document=row["document"],
        url=row["url"],
        text=row["text"],
        text_source=row["text_source"],
    )
    return GateState(ev, False, True, True)


def answerer(opener: FakeOpener) -> GeminiAnswerer:
    return GeminiAnswerer(KEY, opener=opener, sleep=lambda _s: None)


def test_refuses_an_event_outside_the_synthetic_set_before_any_request() -> None:
    fake = FakeOpener(reply())
    real = GateState(event(1, title="Inbox - a real person", text="hello"), False, True, True)
    with pytest.raises(NotSynthetic):
        answerer(fake).answer(real, QUESTIONS)
    assert fake.requests == []


def test_refuses_a_synthetic_title_with_other_text() -> None:
    row = le.rows()[0]
    ev = event(1, bundle_id=row["bundle_id"], title=row["title"], text="something captured")
    fake = FakeOpener(reply())
    with pytest.raises(NotSynthetic):
        answerer(fake).answer(GateState(ev, False, True, True), QUESTIONS)
    assert fake.requests == []


def test_accepts_every_synthetic_event() -> None:
    """Also the guard that every row fits ``STATE_BYTES_MAX``: the fingerprint cuts text only at
    ``TEXT_MAX``, so a row ``render_state`` must cut further is refused here. Keep rows small."""
    rows = le.rows()
    fake = FakeOpener(*[reply() for _ in rows])
    a = answerer(fake)
    for n in range(len(rows)):
        a.answer(synthetic_state(n), QUESTIONS)
    assert len(fake.requests) == len(rows)


def test_request_goes_to_the_decisions_endpoint_with_the_key_in_a_header() -> None:
    fake = FakeOpener(reply())
    answerer(fake).answer(synthetic_state(), QUESTIONS)
    req = fake.requests[0]
    assert req.full_url == ENDPOINT
    assert KEY not in req.full_url
    assert req.get_header("X-goog-api-key") == KEY
    body = json.loads(req.data)  # type: ignore[arg-type]
    assert body["model"] == MODEL
    state = json.loads(body["input"])
    assert state["text"] == le.rows()[0]["text"]


def test_questions_carry_the_same_criteria_as_julia() -> None:
    fake = FakeOpener(reply())
    answerer(fake).answer(synthetic_state(), QUESTIONS)
    qs = json.loads(fake.requests[0].data)["questions"]  # type: ignore[arg-type]
    assert qs["label"]["type"] == "choice"
    assert qs["label"]["criteria"] == {k: CRITERIA["label"][k] for k in LABELS}
    assert qs["disposition"]["instructions"] == QUESTIONS["disposition"]["instructions"]
    # actionable is the API's native yes/no, with Julia's two descriptions as true and false.
    assert qs["actionable"] == {
        "type": "noul",
        "instructions": QUESTIONS["actionable"]["instructions"],
        "criteria": {
            "true_description": CRITERIA["actionable"]["action_needed"],
            "false_description": CRITERIA["actionable"]["no_action"],
        },
    }


def test_maps_answers_to_the_gate_shape() -> None:
    a = answerer(FakeOpener(reply(label="error_output", noul=0.9))).answer(
        synthetic_state(), QUESTIONS
    )
    assert a["label"]["choice"] == "error_output"
    assert a["label"]["confidence"] == pytest.approx(0.93)
    assert set(a["label"]["probabilities"]) == set(LABELS)
    assert a["actionable"]["choice"] is None
    assert a["actionable"]["probabilities"] == {"yes": pytest.approx(0.9), "no": pytest.approx(0.1)}
    assert a["actionable"]["confidence"] == pytest.approx(0.9)


def test_retries_rate_limits_then_answers() -> None:
    fake = FakeOpener(http_error(429), http_error(503), reply())
    a = answerer(fake)
    assert a.answer(synthetic_state(), QUESTIONS)["label"]["choice"] == "code"
    assert len(fake.requests) == 3


def test_other_http_errors_fail_without_retrying() -> None:
    fake = FakeOpener(http_error(400))
    with pytest.raises(GeminiError, match="400"):
        answerer(fake).answer(synthetic_state(), QUESTIONS)
    assert len(fake.requests) == 1


@pytest.mark.parametrize(
    "failure",
    [
        urllib.error.URLError(f"boom {KEY}"),
        TimeoutError(f"timed out {KEY}"),
        urllib.error.HTTPError(f"{ENDPOINT}?key={KEY}", 403, f"denied {KEY}", {}, None),  # type: ignore[arg-type]
        http.client.IncompleteRead(KEY.encode()),
        http.client.BadStatusLine(KEY),
    ],
    ids=["url-error", "timeout", "http-error", "incomplete-read", "bad-status"],
)
def test_error_message_never_contains_the_key(failure: Exception) -> None:
    fake = FakeOpener(failure)
    with pytest.raises(GeminiError) as info:
        answerer(fake).answer(synthetic_state(), QUESTIONS)
    assert KEY not in str(info.value)
    assert info.value.__cause__ is None


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("app", "Mail"),
        ("bundle_id", "com.apple.mail"),
        ("adapter", "generic"),
        ("text_source", "selected_text"),
    ],
)
def test_refuses_a_synthetic_row_with_any_sent_field_changed(field: str, value: str) -> None:
    """Every event-derived field ``render_state`` sends is part of the fingerprint."""
    row = {**le.rows()[0], field: value}
    assert row != le.rows()[0]
    ev = event(
        1,
        bundle_id=row["bundle_id"],
        app=row["app"],
        adapter=row["adapter"],
        title=row["title"],
        document=row["document"],
        url=row["url"],
        text=row["text"],
        text_source=row["text_source"],
    )
    fake = FakeOpener(reply())
    with pytest.raises(NotSynthetic):
        answerer(fake).answer(GateState(ev, False, True, True), QUESTIONS)
    assert fake.requests == []


def test_retries_a_server_error() -> None:
    fake = FakeOpener(http_error(500), reply())
    assert answerer(fake).answer(synthetic_state(), QUESTIONS)["label"]["choice"] == "code"
    assert len(fake.requests) == 2


def test_gives_up_after_six_attempts() -> None:
    fake = FakeOpener(*[http_error(503) for _ in range(6)], reply())
    with pytest.raises(GeminiError, match="503"):
        answerer(fake).answer(synthetic_state(), QUESTIONS)
    assert len(fake.requests) == 6


def test_error_responses_are_closed() -> None:
    errors = [http_error(429), http_error(400)]
    fake = FakeOpener(*errors)
    with pytest.raises(GeminiError):
        answerer(fake).answer(synthetic_state(), QUESTIONS)
    assert all(e.fp is None or e.fp.closed for e in errors)


@pytest.mark.parametrize(
    "broken",
    [
        b"not json",
        {"answers": {}},
        {"answers": {**reply()["answers"], "label": {"type": "choice", "probabilities": "x"}}},
        {"answers": {**reply()["answers"], "actionable": {"type": "noul", "noul": 1.5}}},
        {"answers": {**reply()["answers"], "label": {"type": "choice", "probabilities": {}}}},
        {
            "answers": {
                **reply()["answers"],
                "label": {"type": "choice", "probabilities": {"other": 1.0}},
            }
        },
        {
            "answers": {
                **reply()["answers"],
                "disposition": {
                    "type": "choice",
                    "probabilities": {"publish": 0.9, "aggregate": 0.9, "drop": 0.9},
                },
            }
        },
    ],
)
def test_unusable_replies_raise(broken: Any) -> None:
    with pytest.raises(GeminiError):
        answerer(FakeOpener(broken)).answer(synthetic_state(), QUESTIONS)


def test_an_empty_key_is_refused() -> None:
    with pytest.raises(ValueError, match="key"):
        GeminiAnswerer("")


def test_reference_table_has_the_rules_and_gemini_rows() -> None:
    rows = le.rows()
    fake = FakeOpener(*[reply() for _ in rows])
    table = le.reference(answerer(fake))
    lines = table.splitlines()
    assert lines[2].startswith("| heuristic-v1 |")
    assert lines[3].startswith(f"| {MODEL} |")
    assert len(fake.requests) == len(rows)


def test_reference_without_a_key_exits_3(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SEESAW_GOOGLE_AI_STUDIO_API_KEY", raising=False)
    with pytest.raises(SystemExit) as info:
        le.reference()
    assert info.value.code == 3


def test_nothing_shipped_names_the_google_endpoint() -> None:
    """The reference is dev tooling: no module of ``seesaw`` may reach Google."""
    src = Path(__file__).resolve().parents[2] / "src" / "seesaw"
    hits = [p for p in src.rglob("*.py") if "generativelanguage" in p.read_text()]
    assert hits == []


def test_the_default_opener_ignores_an_environment_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Like ``JuliaAnswerer``: the key header must not go through an environment proxy."""
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    handlers = GeminiAnswerer(KEY)._opener.handlers
    assert not [h for h in handlers if isinstance(h, urllib.request.ProxyHandler) and h.proxies]


def test_a_redirect_is_not_followed_so_the_key_stays_on_host() -> None:
    """A 3xx from the endpoint must not carry ``x-goog-api-key`` to the target (urllib copies
    request headers onto a redirect to any host). Real opener, two loopback servers."""
    import http.server
    import threading

    seen: list[str | None] = []

    class Target(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append(self.headers.get("x-goog-api-key"))
            self.send_response(200)
            self.end_headers()

        do_POST = do_GET

        def log_message(self, *_a: object) -> None:
            pass

    target = http.server.HTTPServer(("127.0.0.1", 0), Target)

    class Redirect(Target):
        def do_POST(self) -> None:
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{target.server_port}/stolen")
            self.end_headers()

    origin = http.server.HTTPServer(("127.0.0.1", 0), Redirect)
    for srv in (target, origin):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        opener = GeminiAnswerer(KEY)._opener
        req = urllib.request.Request(
            f"http://127.0.0.1:{origin.server_port}/v1beta/decisions",
            b"{}",
            {"x-goog-api-key": KEY},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as info:
            opener.open(req, timeout=5)
        assert info.value.code == 302
        info.value.close()
        assert seen == []
    finally:
        for srv in (target, origin):
            srv.shutdown()
            srv.server_close()
