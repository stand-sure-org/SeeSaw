"""HeuristicAnswerer: the DESIGN 8 rules answering the three Julia-shaped questions."""

from __future__ import annotations

import json
from typing import Any

import pytest
from gate_fakes import FIXTURES, event

from seesaw.capture.adapters.terminal import TERMINAL_BUNDLE_IDS
from seesaw.contracts.models import RawEvent
from seesaw.gate.heuristic import TERMINAL_BUNDLES, HeuristicAnswerer, HeuristicConfig
from seesaw.gate.questions import QUESTIONS, GateState


def ask(
    *, duplicate: bool = False, window_changed: bool = True, text_changed: bool = True, **kw: Any
) -> dict[str, Any]:
    state = GateState(event(1, **kw), duplicate, window_changed, text_changed)
    return dict(HeuristicAnswerer().answer(state, QUESTIONS))


def label(**kw: Any) -> str:
    return ask(**kw)["label"]["choice"]


def disposition(**kw: Any) -> str:
    return ask(**kw)["disposition"]["choice"]


# --- disposition -----------------------------------------------------------------------


def test_new_text_is_aggregated() -> None:
    assert disposition(text="Expected 200 but received 500 from /login") == "aggregate"


def test_duplicate_is_dropped() -> None:
    assert disposition(duplicate=True) == "drop"


@pytest.mark.parametrize("text", ["ok", "   hi there   ", "exit 0\n\n"])
def test_text_shorter_than_twelve_chars_after_trimming_is_dropped(text: str) -> None:
    assert disposition(text=text) == "drop"


def test_no_text_and_no_window_delta_is_dropped() -> None:
    assert disposition(text=None, window_changed=False) == "drop"


def test_no_text_but_a_new_title_is_kept() -> None:
    assert disposition(text=None, window_changed=True) == "aggregate"


def test_empty_title_with_unchanged_text_is_dropped() -> None:
    assert disposition(title=None, text_changed=False) == "drop"
    assert disposition(title="", text_changed=False) == "drop"
    assert disposition(title=None, text_changed=True) == "aggregate"


def test_visual_is_always_published_never_dropped() -> None:
    answers = ask(event_type="visual", text=None, window_changed=False, duplicate=True)
    assert answers["disposition"]["choice"] == "publish"
    assert answers["label"]["choice"] == "visual_only"


# --- labels ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Traceback (most recent call last):\n  File 'x.py', line 3",
        "FAIL src/auth.test.ts > login returns 200",
        "thread 'main' panicked at src/lib.rs:4:5",
        "Unhandled exception: System.NullReferenceException",
        "npm ERR! code ELIFECYCLE\nnpm ERR! errno 1",
        "Command failed with exit code 2 after 3.1s",
        "error[E0382]: borrow of moved value: `v`",
        "FAILED tests/test_gate.py::test_release - AssertionError: assert 1 == 2",
        "TypeError: Cannot read properties of undefined (reading 'id')",
    ],
)
def test_terminal_errors_are_error_output(text: str) -> None:
    assert label(text=text) == "error_output"


@pytest.mark.parametrize(
    "text",
    [
        "On branch feat/g2\nnothing to commit, working tree clean",
        "exit code 0 after 3 tests passed",
        "total 48 drwxr-xr-x 12 user staff 384 Dec 4 errors.log",
    ],
)
def test_other_terminal_text_is_terminal_output(text: str) -> None:
    assert label(text=text) == "terminal_output"


def test_every_terminal_capture_routes_is_a_terminal_here() -> None:
    assert frozenset(TERMINAL_BUNDLE_IDS) == TERMINAL_BUNDLES


def test_zellij_is_a_terminal_even_from_the_generic_adapter() -> None:
    """A capture app older than its route sends ``generic``, with a title and no text."""
    zellij = {"bundle_id": "dev.zellij.Zellij", "app": "Zellij", "adapter": "generic"}
    assert label(title="seesaw | review notes", text=None, **zellij) == "terminal_output"


def test_fail_is_case_sensitive_but_error_is_not() -> None:
    assert label(text="a failure-free run of the whole suite") == "terminal_output"
    assert label(text="Error: ENOENT no such file or directory") == "error_output"


@pytest.mark.parametrize("document", ["file:///Users/me/src/app/service.py", "/src/build.rs"])
def test_code_file_document_is_code(document: str) -> None:
    got = label(
        bundle_id="com.jetbrains.rider",
        app="Rider",
        adapter="generic",
        title="service",
        document=document,
        text="return the value of the first matching element",
        text_source="focused_value",
    )
    assert got == "code"


def test_code_extension_in_title_is_code() -> None:
    got = label(
        bundle_id="com.microsoft.VSCode",
        app="Code",
        adapter="generic",
        title="ports.py - SeeSaw",
        text="some text that is long enough to keep",
        text_source="focused_value",
    )
    assert got == "code"


def test_punctuation_dense_text_is_code() -> None:
    got = label(
        bundle_id="com.apple.TextEdit",
        app="TextEdit",
        adapter="generic",
        title="Untitled",
        text="if (x > 0) { y[i] = f(x); } else { y[i] = g(x, z); return (a < b); }",
        text_source="focused_value",
    )
    assert got == "code"


def test_browser_page_is_web_page() -> None:
    got = label(
        bundle_id="com.google.Chrome",
        app="Google Chrome",
        adapter="browser",
        title="Rust Book",
        url="https://doc.rust-lang.org/book/ch04-01-what-is-ownership.html",
        text="Ownership is a set of rules that govern how a Rust program manages memory.",
        text_source="web_excerpt",
    )
    assert got == "web_page"


@pytest.mark.parametrize(
    "url",
    ["https://claude.ai/chat/abc", "https://app.slack.com/client/T1/C2", "https://chatgpt.com/"],
)
def test_known_chat_hosts_are_form_or_chat(url: str) -> None:
    got = label(
        bundle_id="com.apple.Safari",
        app="Safari",
        adapter="browser",
        title="Chat",
        url=url,
        text="Can you review the gate design before Friday please?",
        text_source="focused_value",
    )
    assert got == "form_or_chat"


def test_chat_host_match_is_by_domain_not_substring() -> None:
    got = label(
        bundle_id="com.apple.Safari",
        app="Safari",
        adapter="browser",
        title="Phishing",
        url="https://claude.ai.example.net/login",
        text="Please sign in to continue to your workspace now.",
        text_source="web_excerpt",
    )
    assert got == "web_page"


@pytest.mark.parametrize("text", ["Here is the plan we agreed on for tomorrow", None])
def test_claude_duet_is_a_chat_app(text: str | None) -> None:
    duet = {"bundle_id": "com.anthropic.aibo.macOS", "app": "Claude Duet", "adapter": "generic"}
    assert label(title="Claude Duet", text=text, **duet) == "form_or_chat"


def test_chat_app_bundles_are_form_or_chat() -> None:
    got = label(
        bundle_id="com.tinyspeck.slackmacgap",
        app="Slack",
        adapter="generic",
        title="#seesaw",
        text="can someone look at the failing gate build",
        text_source="focused_value",
    )
    assert got == "form_or_chat"


def test_plain_text_in_a_generic_app_is_prose() -> None:
    got = label(
        bundle_id="com.apple.Notes",
        app="Notes",
        adapter="generic",
        title="Groceries",
        text="Remember to buy oat milk and coffee beans on the way home tonight.",
        text_source="focused_value",
    )
    assert got == "prose"


def test_title_only_generic_event_is_other() -> None:
    got = label(
        bundle_id="com.apple.finder", app="Finder", adapter="generic", title="Downloads", text=None
    )
    assert got == "other"


def test_chat_hosts_come_from_config() -> None:
    answerer = HeuristicAnswerer(HeuristicConfig(chat_hosts=frozenset({"chat.example.org"})))
    ev = event(
        1,
        bundle_id="com.google.Chrome",
        app="Google Chrome",
        adapter="browser",
        title="Team chat",
        url="https://chat.example.org/room/7",
        text="Lunch at noon in the usual place?",
        text_source="focused_value",
    )
    answers = answerer.answer(GateState(ev, False, True, True), QUESTIONS)
    assert answers["label"]["choice"] == "form_or_chat"


# --- answer shape ----------------------------------------------------------------------


def test_answers_have_julia_shape_and_valid_probabilities() -> None:
    answers = ask(text="Traceback (most recent call last): boom")
    assert set(answers) == set(QUESTIONS)
    for key, ans in answers.items():
        probs = ans["probabilities"]
        assert abs(sum(probs.values()) - 1.0) < 1e-9, key
        assert all(0.0 <= p <= 1.0 for p in probs.values()), key
        assert 0.5 <= ans["confidence"] <= 0.95, key
        if QUESTIONS[key]["type"] == "choice":
            assert set(probs) == set(QUESTIONS[key]["options"]), key
            assert ans["choice"] == max(probs, key=lambda k: probs[k]), key
            assert probs[ans["choice"]] == ans["confidence"], key
        else:
            assert set(probs) == {"yes", "no"}
            assert ans["choice"] is None


def test_errors_are_actionable_and_plain_output_is_not() -> None:
    assert (
        ask(text="Traceback (most recent call last): boom")["actionable"]["probabilities"]["yes"]
        > 0.5
    )
    assert ask(text="On branch main, nothing to commit")["actionable"]["probabilities"]["yes"] < 0.5


def test_unknown_question_is_rejected() -> None:
    state = GateState(event(1), False, True, True)
    with pytest.raises(KeyError):
        HeuristicAnswerer().answer(
            state, {"mood": {"type": "choice", "instructions": "", "options": ()}}
        )


def test_pathological_text_is_answered_fast() -> None:
    import time

    text = ("e" * 4095 + " ") * 4  # 16 KiB of near-miss 'error' prefixes
    generic = {"bundle_id": "com.apple.TextEdit", "app": "TextEdit", "adapter": "generic"}
    for kw in ({}, generic):
        started = time.perf_counter()
        for _ in range(20):
            ask(text=text, **kw)
        assert (time.perf_counter() - started) / 20 < 0.005, kw


def test_php_page_outside_code_hosts_is_a_web_page() -> None:
    got = label(
        bundle_id="com.google.Chrome",
        app="Google Chrome",
        adapter="browser",
        title="Topic: fan noise",
        url="https://forums.example.com/viewtopic.php?t=123",
        text="My fan spins up every time Spotlight indexes a drive.",
        text_source="web_excerpt",
    )
    assert got == "web_page"


def test_code_file_on_a_code_host_is_code() -> None:
    got = label(
        bundle_id="com.google.Chrome",
        app="Google Chrome",
        adapter="browser",
        title="model.py at main",
        url="https://github.com/org/repo/blob/main/src/model.py",
        text="class DispositionModel: pass  # and some more words",
        text_source="web_excerpt",
    )
    assert got == "code"


def test_fixture_labels_match_the_heuristic() -> None:
    """The contract pack shows the labels the real gate produces for those inputs."""
    root = FIXTURES
    checked = 0
    for scenario in sorted(p for p in root.iterdir() if (p / "memo.json").exists()):
        raw = RawEvent.model_validate_json((scenario / "raw.json").read_text())
        answers = HeuristicAnswerer().answer(GateState(raw, False, True, True), QUESTIONS)
        expected = json.loads((scenario / "memo.json").read_text())["classification"]
        assert answers["label"]["choice"] == expected, scenario.name
        checked += 1
    assert checked >= 8


@pytest.mark.parametrize(
    "url", ["https://[REDACTED:github-pat]@github.com/o/r/blob/main/a.py", "http://[::1"]
)
def test_redacted_or_malformed_url_does_not_raise(url: str) -> None:
    got = label(
        bundle_id="com.google.Chrome",
        app="Google Chrome",
        adapter="browser",
        title="repo",
        url=url,
        text="a page whose URL carried a token before scrubbing",
        text_source="web_excerpt",
    )
    assert got == "web_page"


def test_safari_adapter_events_are_browser_pages_even_without_a_url() -> None:
    """K4: Safari has its own adapter id (no Chromium wake); it is still a browser."""
    got = label(
        bundle_id="com.apple.Safari",
        app="Safari",
        adapter="safari",
        title="Rust Book",
        url=None,
        text="Ownership is a set of rules that govern how a Rust program manages memory.",
        text_source="web_excerpt",
    )
    assert got == "web_page"
