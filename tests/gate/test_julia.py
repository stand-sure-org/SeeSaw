"""JuliaAnswerer: gate questions over llama-server ``/v1/systemone`` (julia-eval DESIGN 2)."""

from __future__ import annotations

import json
import os
import socket
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from gate_fakes import event

from seesaw.gate.julia import (
    CRITERIA,
    STATE_BYTES_MAX,
    TEXT_MAX,
    JuliaAnswerer,
    JuliaError,
    _options,
    _question,
    render_state,
)
from seesaw.gate.questions import LABELS, QUESTIONS, GateState

Reply = Callable[[dict[str, Any]], tuple[int, bytes]]


class FakeJulia:
    """A stdlib HTTP server on port 0 that records requests and answers with ``reply``."""

    def __init__(self, reply: Reply) -> None:
        self.requests: list[tuple[str, dict[str, Any]]] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.requests.append((self.path, body))
                status, data = reply(body)
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def choice_answer(options: list[str], top: str, p: float = 0.8) -> dict[str, Any]:
    rest = (1 - p) / (len(options) - 1)
    probs = {o: (p if o == top else rest) for o in options}
    return {"type": "choice", "choice": top, "probabilities": probs, "confidence": p - 0.03}


def answering(tops: dict[str, str], p: float = 0.8) -> Reply:
    """Answer every asked question; ``tops`` maps a question key prefix to its top option."""

    def reply(body: dict[str, Any]) -> tuple[int, bytes]:
        answers = {}
        for key, q in body["questions"].items():
            options = list(q["criteria"])
            answers[key] = choice_answer(options, tops[key.split("~")[0]], p)
        out = {"model": "ggml-org/Julia-1-GGUF", "answers": answers, "usage": {"input_tokens": 150}}
        return 200, json.dumps(out).encode()

    return reply


TOPS = {"disposition": "aggregate", "label": "error_output", "actionable": "action_needed"}


@pytest.fixture
def server() -> Iterator[Callable[[Reply], FakeJulia]]:
    started: list[FakeJulia] = []

    def start(reply: Reply) -> FakeJulia:
        started.append(FakeJulia(reply))
        return started[-1]

    yield start
    for s in started:
        s.close()


def state(**kw: Any) -> GateState:
    return GateState(event(1, **kw), duplicate=False, window_changed=True, text_changed=False)


# --- request ---------------------------------------------------------------------------


def test_posts_state_and_questions_to_systemone(server: Callable[[Reply], FakeJulia]) -> None:
    fake = server(answering(TOPS))
    JuliaAnswerer(fake.url).answer(state(title="uv run pytest", text="FAILED x"), QUESTIONS)

    ((path, body),) = fake.requests
    assert path == "/v1/systemone"
    assert body["state"]["title"] == "uv run pytest"
    assert body["state"]["text"] == "FAILED x"
    assert set(body["questions"]) == {"disposition", "label", "actionable"}


def test_choice_criteria_keep_option_order_with_descriptions(
    server: Callable[[Reply], FakeJulia],
) -> None:
    fake = server(answering(TOPS))
    JuliaAnswerer(fake.url).answer(state(), QUESTIONS)

    q = fake.requests[0][1]["questions"]["label"]
    assert q["type"] == "choice"
    assert q["instructions"] == QUESTIONS["label"]["instructions"]
    assert list(q["criteria"]) == list(LABELS)
    assert q["criteria"] == {k: CRITERIA["label"][k] for k in LABELS}
    assert all(q["criteria"].values())


def test_noul_is_asked_as_a_two_option_choice(server: Callable[[Reply], FakeJulia]) -> None:
    # Probe 2026-12-16: a bare noul is meaningless, so actionable is a described choice.
    fake = server(answering(TOPS))
    JuliaAnswerer(fake.url).answer(state(), QUESTIONS)

    q = fake.requests[0][1]["questions"]["actionable"]
    assert q["type"] == "choice"
    assert list(q["criteria"]) == ["action_needed", "no_action"]
    assert all(q["criteria"].values())


def test_state_renders_event_and_flags() -> None:
    s = GateState(
        event(1, title="t", url="https://example.com/a", text="hello"),
        duplicate=True,
        window_changed=False,
        text_changed=True,
    )
    r = render_state(s)
    assert r["app"] == s.event.app.name
    assert r["bundle_id"] == s.event.app.bundle_id
    assert r["adapter"] == s.event.adapter.id
    assert (r["title"], r["url"], r["text"]) == ("t", "https://example.com/a", "hello")
    assert r["text_truncated"] is False
    assert (r["duplicate_of_recent"], r["window_changed"], r["text_changed"]) == (
        True,
        False,
        True,
    )


def test_state_text_is_capped() -> None:
    r = render_state(state(text="x" * (TEXT_MAX + 50)))
    assert len(r["text"]) == TEXT_MAX
    assert r["text_truncated"] is True


def size(rendered: dict[str, Any]) -> int:
    return len(json.dumps(rendered, ensure_ascii=False).encode())


def test_ascii_text_at_the_cap_is_sent_whole() -> None:
    # The cap is in bytes so it bounds tokens; ordinary text under TEXT_MAX is not cut by it.
    long_url = "https://e.com/" + "u" * 2000
    r = render_state(state(text="x" * TEXT_MAX, title="t" * 1024, url=long_url))
    assert r["text"] == "x" * TEXT_MAX
    assert size(r) <= STATE_BYTES_MAX


@pytest.mark.parametrize(
    "text",
    [
        "\u4e2d" * TEXT_MAX,  # CJK: 3 bytes a character, measured 2.1 tokens a character
        "\U0001f600" * TEXT_MAX,  # 4 bytes a character
        "\x01" * TEXT_MAX,  # JSON escapes it as 6 bytes
    ],
    ids=["cjk", "emoji", "control"],
)
def test_state_fits_the_byte_budget_whatever_the_text(text: str) -> None:
    # Byte-level BPE: tokens <= bytes, so the budget keeps every sequence inside the
    # sidecar's batch (measured 2026-12-23: 4,000 CJK characters were 8,549 tokens).
    wide = "\u4e2d" * 1024
    r = render_state(state(text=text, title=wide, document=wide, url="https://e.com/" + "u" * 2000))
    assert size(r) <= STATE_BYTES_MAX
    assert len(r["text"]) > 0
    assert text.startswith(r["text"])
    assert r["text_truncated"] is True


def test_window_fields_are_cut_when_they_alone_overflow() -> None:
    r = render_state(
        state(
            text=None,
            title="\u4e2d" * 1024,
            document="\U0001f600" * 1024,
            url="https://e.com/" + "\u4e2d" * 2000,
        )
    )
    assert size(r) <= STATE_BYTES_MAX
    assert r["text"] == ""


def test_escaped_window_fields_do_not_starve_the_text() -> None:
    # gemini review of #84: shares counted in raw bytes let "\x01" (6 JSON bytes) window
    # fields fill the budget, so a short text was cut to nothing first.
    short = "AssertionError: test failed"
    ctl = "\x01"
    r = render_state(
        state(
            text=short + "x" * TEXT_MAX,
            title=ctl * 1024,
            document=ctl * 1024,
            url="https://e.com/" + ctl * 2000,
        )
    )
    assert size(r) <= STATE_BYTES_MAX
    assert r["text"].startswith(short)
    for key, share in (("title", 512), ("document", 512), ("url", 1024)):
        assert len(json.dumps(r[key]).encode()) - 2 <= share, key


def test_fields_never_cut_are_bounded_by_the_contract() -> None:
    # app and bundle_id are not cut: RawEvent caps them at 255 characters (Name), so with the
    # window shares they leave the text room, whatever the other fields hold.
    wide = "\U0001f600" * 255
    r = render_state(
        state(
            app=wide,
            bundle_id=wide,
            text="\u4e2d" * TEXT_MAX,
            title="\u4e2d" * 1024,
            document="\u4e2d" * 1024,
            url="https://e.com/" + "\u4e2d" * 2000,
        )
    )
    assert size(r) <= STATE_BYTES_MAX
    assert len(r["text"]) > 0


def test_every_question_fits_the_room_the_state_leaves() -> None:
    # Byte-level BPE: tokens <= bytes. 8,192 is the sidecar's -ub; 256 bytes are left for the
    # server's own framing of state and question.
    for name, q in QUESTIONS.items():
        for options in (_options(name, q), tuple(reversed(_options(name, q)))):
            asked = json.dumps({name: _question(name, q, options)}, ensure_ascii=False)
            assert len(asked.encode()) <= 8192 - STATE_BYTES_MAX - 256, name


def test_state_without_text() -> None:
    r = render_state(state(text=None))
    assert r["text"] == ""
    assert r["text_source"] is None


# --- answers ---------------------------------------------------------------------------


def test_choice_answer_is_passed_through(server: Callable[[Reply], FakeJulia]) -> None:
    fake = server(answering(TOPS, p=0.8))
    answers = JuliaAnswerer(fake.url).answer(state(), QUESTIONS)

    label = answers["label"]
    assert label["choice"] == "error_output"
    assert label["probabilities"]["error_output"] == pytest.approx(0.8)
    assert set(label["probabilities"]) == set(LABELS)
    assert label["confidence"] == pytest.approx(0.77)
    assert answers["disposition"]["choice"] == "aggregate"


@pytest.mark.parametrize(("top", "yes"), [("action_needed", 0.8), ("no_action", 0.2)])
def test_actionable_maps_back_to_noul_shape(
    server: Callable[[Reply], FakeJulia], top: str, yes: float
) -> None:
    fake = server(answering({**TOPS, "actionable": top}, p=0.8))
    a = JuliaAnswerer(fake.url).answer(state(), QUESTIONS)["actionable"]

    assert a["choice"] is None
    assert a["probabilities"]["yes"] == pytest.approx(yes)
    assert a["probabilities"]["no"] == pytest.approx(1 - yes)
    assert a["confidence"] == pytest.approx(0.8)


def edited(edit: Callable[[dict[str, Any]], None]) -> Reply:
    """A valid ``answering(TOPS)`` reply, changed by ``edit`` before it is sent."""
    base = answering(TOPS)

    def reply(body: dict[str, Any]) -> tuple[int, bytes]:
        _, raw = base(body)
        doc = json.loads(raw)
        edit(doc)
        return 200, json.dumps(doc).encode()

    return reply


def test_actionable_is_normalised_over_its_two_options(
    server: Callable[[Reply], FakeJulia],
) -> None:
    def unnormalised(doc: dict[str, Any]) -> None:
        doc["answers"]["actionable"]["probabilities"] = {"action_needed": 0.3, "no_action": 0.2}

    a = JuliaAnswerer(server(edited(unnormalised)).url).answer(state(), QUESTIONS)["actionable"]
    assert a["probabilities"]["yes"] == pytest.approx(0.6)
    assert a["confidence"] == pytest.approx(0.6)


def test_both_orders_asks_reversed_copies_and_averages(
    server: Callable[[Reply], FakeJulia],
) -> None:
    def reply(body: dict[str, Any]) -> tuple[int, bytes]:
        answers = {}
        for key, q in body["questions"].items():
            options = list(q["criteria"])
            # Position bias: the first listed option wins in each order.
            answers[key] = choice_answer(options, options[0], 0.6)
        return 200, json.dumps({"model": "m", "answers": answers, "usage": {}}).encode()

    fake = server(reply)
    answers = JuliaAnswerer(fake.url, both_orders=True).answer(state(), QUESTIONS)

    qs = fake.requests[0][1]["questions"]
    assert list(qs["label~rev"]["criteria"]) == list(reversed(LABELS))
    assert set(qs) == {
        "disposition",
        "disposition~rev",
        "label",
        "label~rev",
        "actionable",
        "actionable~rev",
    }
    probs = answers["actionable"]["probabilities"]
    assert probs["yes"] == pytest.approx(0.5)  # 0.6 and 0.4 averaged
    label = answers["label"]["probabilities"]
    assert label[LABELS[0]] == pytest.approx((0.6 + 0.4 / 7) / 2)
    assert answers["label"]["choice"] in (LABELS[0], LABELS[-1])
    assert answers["label"]["confidence"] == pytest.approx(max(label.values()))


def test_both_orders_records_which_questions_flip(
    server: Callable[[Reply], FakeJulia],
) -> None:
    def first_listed_wins(body: dict[str, Any]) -> tuple[int, bytes]:
        answers = {}
        for key, q in body["questions"].items():
            options = list(q["criteria"])
            answers[key] = choice_answer(options, options[0], 0.6)
        return 200, json.dumps({"model": "m", "answers": answers, "usage": {}}).encode()

    julia = JuliaAnswerer(server(first_listed_wins).url, both_orders=True)
    julia.answer(state(), QUESTIONS)
    assert julia.last_flips == {"disposition": True, "label": True, "actionable": True}

    steady = JuliaAnswerer(server(answering(TOPS)).url, both_orders=True)
    steady.answer(state(), QUESTIONS)
    assert steady.last_flips == {"disposition": False, "label": False, "actionable": False}


def test_one_order_records_no_flips(server: Callable[[Reply], FakeJulia]) -> None:
    julia = JuliaAnswerer(server(answering(TOPS)).url)
    julia.answer(state(), QUESTIONS)
    assert julia.last_flips == {}


def test_records_last_call(server: Callable[[Reply], FakeJulia]) -> None:
    fake = server(answering(TOPS))
    julia = JuliaAnswerer(fake.url)
    assert julia.last_call is None
    julia.answer(state(), QUESTIONS)

    call = julia.last_call
    assert call is not None
    assert call.model == "ggml-org/Julia-1-GGUF"
    assert call.input_tokens == 150
    assert call.elapsed_ms >= 0


def test_method() -> None:
    assert JuliaAnswerer("http://127.0.0.1:1").method == "julia-1"


@pytest.mark.parametrize("url", ["file:///etc/passwd", "127.0.0.1:8731", "ftp://x"])
def test_only_http_urls(url: str) -> None:
    with pytest.raises(ValueError, match="http"):
        JuliaAnswerer(url)


@pytest.mark.parametrize(
    "url",
    ["http://example.com:8731", "http://10.0.0.5:8731", "https://julia.example.com"],
)
def test_only_loopback_hosts(url: str) -> None:
    """Event text must not leave the machine (local-first; review on PR #66)."""
    with pytest.raises(ValueError, match="loopback"):
        JuliaAnswerer(url)


@pytest.mark.parametrize("url", ["http://127.0.0.1:1", "http://localhost:1", "http://[::1]:1"])
def test_loopback_hosts_are_accepted(url: str) -> None:
    JuliaAnswerer(url)


# --- errors ----------------------------------------------------------------------------


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_connection_refused_raises() -> None:
    with pytest.raises(JuliaError):
        JuliaAnswerer(f"http://127.0.0.1:{free_port()}").answer(state(), QUESTIONS)


def _nan_label(doc: dict[str, Any]) -> None:
    doc["answers"]["label"]["probabilities"]["error_output"] = float("nan")


def _zero_actionable(doc: dict[str, Any]) -> None:
    doc["answers"]["actionable"]["probabilities"] = {"action_needed": 0.0, "no_action": 0.0}


def _negative_actionable(doc: dict[str, Any]) -> None:
    doc["answers"]["actionable"]["probabilities"] = {"action_needed": 0.6, "no_action": -0.1}


def _over_one_label(doc: dict[str, Any]) -> None:
    doc["answers"]["label"]["probabilities"]["error_output"] = 1.5


@pytest.mark.parametrize(
    "edit",
    [_nan_label, _zero_actionable, _negative_actionable, _over_one_label],
    ids=["nan", "zero-sum", "negative", "over-one"],
)
def test_unusable_probabilities_raise(
    server: Callable[[Reply], FakeJulia], edit: Callable[[dict[str, Any]], None]
) -> None:
    with pytest.raises(JuliaError):
        JuliaAnswerer(server(edited(edit)).url).answer(state(), QUESTIONS)


@pytest.mark.parametrize(
    "usage", [[1], {"input_tokens": "n/a"}, {"input_tokens": True}, None], ids=repr
)
def test_malformed_usage_counts_zero_tokens(
    server: Callable[[Reply], FakeJulia], usage: Any
) -> None:
    """Usage is telemetry: a bad value must not fail the answer."""

    def bad_usage(doc: dict[str, Any]) -> None:
        doc["usage"] = usage

    julia = JuliaAnswerer(server(edited(bad_usage)).url)
    julia.answer(state(), QUESTIONS)
    assert julia.last_call is not None
    assert julia.last_call.input_tokens == 0


@pytest.mark.parametrize(
    "reply",
    [
        lambda body: (500, b'{"error": "boom"}'),
        lambda body: (200, b"not json"),
        lambda body: (200, b'{"answers": {}}'),
        lambda body: (200, b'{"answers": {"label": {"type": "choice"}}}'),
    ],
    ids=["http-500", "bad-json", "missing-answers", "malformed-answer"],
)
def test_bad_replies_raise(server: Callable[[Reply], FakeJulia], reply: Reply) -> None:
    fake = server(reply)
    with pytest.raises(JuliaError):
        JuliaAnswerer(fake.url).answer(state(), QUESTIONS)


def test_timeout_raises(server: Callable[[Reply], FakeJulia]) -> None:
    gate = threading.Event()

    def slow(body: dict[str, Any]) -> tuple[int, bytes]:
        gate.wait(2)
        return answering(TOPS)(body)

    fake = server(slow)
    try:
        with pytest.raises(JuliaError):
            JuliaAnswerer(fake.url, timeout_s=0.1).answer(state(), QUESTIONS)
    finally:
        gate.set()


def test_a_configured_proxy_never_sees_event_text(
    server: Callable[[Reply], FakeJulia], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``urllib`` honours proxy settings even for 127.0.0.1; captured text must not follow."""
    proxy, real = server(answering(TOPS)), server(answering(TOPS))
    for var in ("http_proxy", "HTTP_PROXY"):
        monkeypatch.setenv(var, proxy.url)
    for var in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(var, raising=False)
    JuliaAnswerer(real.url).answer(state(), QUESTIONS)
    assert (len(proxy.requests), len(real.requests)) == (0, 1)


# --- live (opt-in) ---------------------------------------------------------------------


@pytest.mark.skipif("SEESAW_JULIA_URL" not in os.environ, reason="set SEESAW_JULIA_URL")
def test_live_server_answers_a_failing_test_as_error_output() -> None:
    julia = JuliaAnswerer(os.environ["SEESAW_JULIA_URL"], both_orders=True)
    s = state(
        bundle_id="com.mitchellh.ghostty",
        app="Ghostty",
        adapter="terminal",
        title="uv run pytest",
        text="FAILED tests/x.py::test_a - AssertionError\n1 failed, 3 passed",
        text_source="terminal_tail",
    )
    answers = julia.answer(s, QUESTIONS)
    assert answers["label"]["choice"] == "error_output"
    assert julia.last_call is not None
    assert julia.last_call.input_tokens > 0
