"""K3: the terminal adapter (Ghostty, iTerm2, Terminal) over fake AX trees (FR-007, SPEC US2,
DESIGN 4 "Terminal adapter as built").

Selected text first (AC2.1, the buffer is then not read); otherwise the newest lines of the
buffer, at most 60 lines and 8 KiB of UTF-8, never the full scrollback (AC2.2); no usable
text -> ``degraded`` so the crop fallback applies (AC2.3). The golden extractions live in
``golden/terminal/*.json`` as data: a fake tree plus the expected ``Extraction``.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest
from ax_fakes import (
    TIMEOUTS_SERVED,
    FakeAxReader,
    FakeNode,
    hostile_tree,
    spec_node,
    spec_value,
    text_area,
    window,
)
from capture_fakes import FakePublisher, rig
from hypothesis import given, settings
from hypothesis import strategies as st
from planted import github_pat, private_key_block, seeded

from seesaw.capture.adapters.base import Probe, TailLimits, WalkLimits, clip_tail, squeeze_padding
from seesaw.capture.adapters.generic import GenericAdapter
from seesaw.capture.adapters.registry import default_registry
from seesaw.capture.adapters.terminal import TERMINAL_BUNDLE_IDS, TerminalAdapter
from seesaw.capture.ports import TIMED_OUT, AppInfo, Extraction
from seesaw.contracts.models import Ax, RawEvent
from seesaw.privacy.scrubber import GitleaksScrubber

PID = 91
TAIL = TailLimits()
GOLDEN = sorted((Path(__file__).parent / "golden" / "terminal").glob("*.json"))


@pytest.fixture(autouse=True)
def _fresh_timeouts() -> None:
    TIMEOUTS_SERVED.clear()


def extract(reader: FakeAxReader, adapter: TerminalAdapter | None = None) -> Extraction:
    result = (adapter or TerminalAdapter()).extract(reader, PID)
    assert result is not None
    Ax(health=result.health, reasons=list(result.reasons), elapsed_ms=0,
       nodes_visited=result.nodes_visited)  # fmt: skip
    return result


def lines(n: int, start: int = 0, fmt: str = "line {i}") -> str:
    return "\n".join(fmt.format(i=i) for i in range(start, start + n))


# --- golden extractions ---------------------------------------------------------------------


def test_golden_set_covers_every_terminal_and_the_key_cases() -> None:
    names = {p.stem for p in GOLDEN}
    assert len(names) >= 12
    bundles = {json.loads(p.read_text(encoding="utf-8"))["bundle_id"] for p in GOLDEN}
    assert bundles == set(TERMINAL_BUNDLE_IDS)


@pytest.mark.parametrize("path", GOLDEN, ids=lambda p: p.stem)
def test_golden_extraction(path: Path) -> None:
    case = json.loads(path.read_text(encoding="utf-8"))
    win, element = spec_node(case["window"]), spec_node(case["element"])
    reader = FakeAxReader(window=win, element=element)
    adapter = default_registry()(case["bundle_id"])
    assert isinstance(adapter, TerminalAdapter)
    ex = extract(reader, adapter)
    want = dict(case["expected"])
    want["text"] = spec_value(want["text"])
    want["reasons"] = tuple(want["reasons"])
    got = {name: getattr(ex, name) for name in want}
    assert got == want
    nodes = {"window": win, "element": element}
    for which, names in case.get("unread", {}).items():
        node = nodes[which]
        assert isinstance(node, FakeNode)
        assert not set(names) & set(node.reads), f"{which} read {node.reads}"


# --- AC2.1: selection first, the buffer is not read -----------------------------------------


def test_selection_is_used_and_the_buffer_is_not_read() -> None:
    element = text_area(value=lines(500), selected="git push --force-with-lease")
    ex = extract(FakeAxReader(window=window("zsh"), element=element))
    assert (ex.text, ex.text_source, ex.health) == (
        "git push --force-with-lease",
        "selected_text",
        "ok",
    )
    assert element.reads == ["AXSelectedText"]


@pytest.mark.parametrize("selected", ["", " \n\t ", 7, None])
def test_blank_or_non_string_selection_falls_through_to_the_tail(selected: object) -> None:
    element = text_area(value="$ ls\nREADME.md\n$ ", selected=selected)
    ex = extract(FakeAxReader(window=window(), element=element))
    assert (ex.text, ex.text_source) == ("$ ls\nREADME.md\n$", "terminal_tail")


def test_value_falls_through_to_ax_text_as_a_tail() -> None:
    element = FakeNode(role="AXTextArea", attrs={"AXText": lines(100)})
    ex = extract(FakeAxReader(window=window(), element=element))
    assert ex.text == lines(60, start=40)
    assert (ex.text_source, ex.truncated) == ("terminal_tail", True)
    assert element.reads == ["AXSelectedText", "AXValue", "AXText"]


def test_huge_selection_keeps_its_head_like_the_generic_adapter() -> None:
    ex = extract(FakeAxReader(window=window(), element=text_area(selected="word " * 300_000)))
    assert ex.text is not None
    assert ex.text_source == "selected_text"
    assert len(ex.text) <= WalkLimits().max_text_chars
    assert ex.text.startswith("word word")
    assert ex.truncated


def test_value_timeout_after_blank_selection_is_partial() -> None:
    element = text_area(selected="", timeouts=frozenset({"AXValue"}))
    ex = extract(FakeAxReader(window=window("vim"), element=element))
    assert element.reads == ["AXSelectedText", "AXValue"]
    assert (ex.text, ex.health, ex.title) == (None, "partial", "vim")
    assert len(TIMEOUTS_SERVED) == 1


def test_focus_timeout_is_partial_and_not_walked() -> None:
    reader = FakeAxReader(window=window("tmux"), element=TIMED_OUT)
    ex = extract(reader)
    assert (ex.health, ex.title) == ("partial", "tmux")
    assert "focus_timeout" in ex.reasons


@pytest.mark.parametrize(
    "node",
    [
        FakeNode(role="AXTextArea", secure=True),
        FakeNode(role="AXTextArea", subrole="AXSecureTextField"),
        FakeNode(role="AXSecureTextField"),
    ],
    ids=["is_secure", "subrole", "role"],
)
def test_secure_element_is_never_read(node: FakeNode) -> None:
    secret = github_pat(seeded(31))
    node.attrs.update({"AXValue": secret, "AXSelectedText": secret, "AXText": secret})
    ex = extract(FakeAxReader(window=window(), element=node))
    assert node.reads == []
    assert ex.text is None
    assert "secure_field" in ex.reasons
    assert secret not in repr(ex)


# --- AC2.3 / health: a terminal with no usable text is degraded, never empty ----------------


def test_nothing_at_all_is_degraded_not_empty() -> None:
    ex = extract(FakeAxReader())
    assert (ex.health, ex.text) == ("degraded", None)
    assert ex.reasons == ("no_focus", "no_text")


def test_generic_adapter_still_reports_empty_for_the_same_tree() -> None:
    assert GenericAdapter().extract(FakeAxReader(), PID).health == "empty"


def test_walk_cap_without_text_is_partial() -> None:
    limits = WalkLimits(max_nodes=2)
    kids = [FakeNode(role="AXGroup") for _ in range(5)]
    ex = extract(FakeAxReader(window=window("w", kids=kids)), TerminalAdapter(limits=limits))
    assert ex.health == "partial"
    assert "node_budget" in ex.reasons


def test_window_timeout_is_timeout() -> None:
    reader = FakeAxReader(window=TIMED_OUT, element=text_area("never"))
    ex = extract(reader)
    assert reader.calls == ["focused_window"]
    assert (ex.health, ex.reasons) == ("timeout", ("window_timeout",))


def test_prepare_makes_no_reader_calls_and_identity() -> None:
    reader = FakeAxReader(window=window(), element=text_area("x"))
    adapter = TerminalAdapter()
    adapter.prepare(reader, PID)
    assert reader.calls == []
    assert (adapter.adapter_id, adapter.version) == ("terminal", "1.0.0")


# --- AC2.2: the tail itself (clip_tail) ------------------------------------------------------


def tail(value: str, limits: TailLimits = TAIL) -> tuple[str | None, bool, tuple[str, ...]]:
    probe = Probe()
    text, truncated = clip_tail(value, limits, probe)
    return text, truncated, probe.reasons


def test_exactly_60_lines_is_not_truncated_and_61_is() -> None:
    assert tail(lines(60)) == (lines(60), False, ())
    assert tail(lines(61)) == (lines(60, start=1), True, ("text_clipped",))


def test_trailing_blank_rows_do_not_count_as_lines_or_truncation() -> None:
    value = lines(60) + "\n" * 500 + "   \n \t\n"
    assert tail(value) == (lines(60), False, ())


def test_exactly_8_kib_of_bytes_is_kept() -> None:
    line = "b" * 127  # 128 bytes with its newline
    value = "\n".join([line] * 59 + ["c" * (8192 - 59 * 128)])
    assert len(value.encode()) == 8192
    assert tail(value) == (value, False, ())
    assert tail(value + "d")[1] is True


def test_byte_cap_drops_whole_leading_lines() -> None:
    value = lines(60, fmt="{i:03d} " + "a" * 196)
    text, truncated, reasons = tail(value)
    assert text == lines(40, start=20, fmt="{i:03d} " + "a" * 196)
    assert truncated
    assert reasons == ("text_clipped",)


def test_bytes_not_characters_are_capped() -> None:
    value = lines(60, fmt="{i:02d} " + "构建" * 25)
    assert len(value) < 8192 < len(value.encode())
    text, truncated, _ = tail(value)
    assert text is not None
    assert len(text.encode()) <= 8192
    assert text.endswith("59 " + "构建" * 25)
    assert truncated


def test_newest_line_over_the_cap_is_cut_at_whitespace_keeping_the_end() -> None:
    value = "word " * 3000 + "END"
    text, truncated, _ = tail(value)
    assert text is not None
    assert text.endswith("word END")
    assert text.startswith("word ")
    assert len(text.encode()) <= 8192
    assert truncated


def test_unbroken_newest_line_over_the_cap_is_dropped() -> None:
    assert tail("short\n" + "x" * 9000) == (None, False, ("text_unbounded",))


def test_crlf_line_ends_are_normalised() -> None:
    assert tail("a\r\nb\r\nc\r\n") == ("a\nb\nc", False, ())


def test_crlf_scrollback_longer_than_the_window_starts_on_a_whole_line() -> None:
    """CRLF -> LF shrinks the window; the tail must still start on a line boundary and fill."""
    fmt = "{i:03d} " + "y" * 146
    value = "\r\n".join(fmt.format(i=i) for i in range(200)) + "\r\n"
    assert tail(value) == (lines(54, start=146, fmt=fmt), True, ("text_clipped",))


@pytest.mark.parametrize("value", ["", "   ", "\n\n\n", " \t \n "])
def test_blank_buffer_gives_no_text(value: str) -> None:
    assert tail(value) == (None, False, ())


def test_secret_straddling_the_byte_cut_leaves_no_suffix_behind() -> None:
    secret = github_pat(seeded(41))
    newest = "z" * (8192 - len(secret) // 2 - 1)
    value = "older line\n" + "prefix " + secret + " " + newest
    text, truncated, _ = tail(value)
    assert text == newest
    assert truncated
    assert secret[-6:] not in text


def test_huge_scrollback_is_not_split_whole() -> None:
    """A 50 MB buffer is tailed from its end; only a bounded window is ever examined."""
    value = lines(2_000_000, fmt="{i:07d} build output")
    text, truncated, _ = tail(value)
    assert text == lines(60, start=1_999_940, fmt="{i:07d} build output")
    assert truncated


def test_blank_padding_does_not_use_up_the_byte_cap() -> None:
    """Zellij in Ghostty, two panes side by side, 232 columns (2026-12-26): 8,038 characters of
    which 178 were not spaces, cut off at 35 of the screen's rows."""
    rows = [f"$ left {i:02d}".ljust(115) + "│" + f"$ right {i:02d}".ljust(116) for i in range(56)]
    text, truncated, reasons = tail("\n".join(rows))
    assert text is not None
    assert (truncated, reasons) == (False, ())
    got = text.split("\n")
    assert len(got) == 56
    assert got[0] == "$ left 00" + " " * 16 + "│$ right 00"


def test_indentation_up_to_16_spaces_is_kept_and_row_ends_are_trimmed() -> None:
    value = "def f():   \n" + " " * 16 + "x = 1\n" + " " * 40 + "y\n\tz\t"
    assert tail(value)[0] == "def f():\n" + " " * 16 + "x = 1\n" + " " * 16 + "y\n\tz"


def test_a_window_that_starts_inside_a_token_drops_it_when_padding_shrinks_the_rest() -> None:
    """Squeezed, the window can fit the cap, so no later cut removes the token's tail."""
    secret = github_pat(seeded(43))
    window = 4 * (8192 + 1)
    after = "\n" + "a" + " " * (window - 12) + "b"
    value = "old\n" + secret + after
    assert len(after) < window < len(secret + after)
    text, truncated, _ = tail(value)
    assert text == "a" + " " * 16 + "b"
    assert truncated


def test_a_window_starting_on_a_line_boundary_keeps_its_first_line() -> None:
    window = 4 * (8192 + 1)
    kept = "first\n" + "a" + " " * (window - 8) + "b"
    assert len(kept) == window
    text, truncated, _ = tail("old\n" + kept)
    assert text == "first\na" + " " * 16 + "b"
    assert truncated


def test_long_runs_of_blanks_take_linear_time() -> None:
    value = "a" + " \t" * 16_000 + "b" + " " * 32_000 + "c"
    started = time.perf_counter()
    assert squeeze_padding(value).endswith("b" + " " * 16 + "c")
    assert time.perf_counter() - started < 0.1  # about 0.2 ms; a backtracking pattern takes seconds


def test_tail_limits_must_be_positive() -> None:
    for bad in ({"max_lines": 0}, {"max_bytes": 0}):
        with pytest.raises(ValueError, match="must be >= 1"):
            TailLimits(**bad)


def test_custom_tail_limits() -> None:
    assert tail(lines(10), TailLimits(max_lines=3)) == (lines(3, start=7), True, ("text_clipped",))


# --- properties ------------------------------------------------------------------------------

_CHARS = ["a", "Z", "0", " ", "\t", "é", "构", "🙂", "\r"]
_LINE = st.one_of(
    st.text(alphabet=st.sampled_from(_CHARS), max_size=400),
    st.lists(st.sampled_from([*_CHARS, " " * 30, " " * 200]), max_size=40).map("".join),  # padded
)


@settings(max_examples=200, deadline=None)
@given(rows=st.lists(_LINE, max_size=150), pad=st.integers(0, 5))
def test_any_buffer_tail_is_bounded_and_a_suffix_cut_on_whitespace(
    rows: list[str], pad: int
) -> None:
    value = "\n".join(rows) + "\n" * pad
    text, truncated, _ = tail(value)
    whole = squeeze_padding(value.replace("\r\n", "\n")).rstrip()
    if text is None:
        assert not truncated
        return
    assert text.strip()
    assert text.count("\n") < TAIL.max_lines
    assert len(text.encode()) <= TAIL.max_bytes
    assert whole.endswith(text)  # the newest text, never the head
    cut = len(whole) - len(text)
    assert cut == 0 or whole[cut - 1].isspace()  # never mid-token
    assert truncated == (cut > 0)


@settings(max_examples=150, deadline=None)
@given(seed=st.integers(0, 2**32 - 1))
def test_any_hostile_tree_gives_a_valid_bounded_terminal_extraction(seed: int) -> None:
    rng = seeded(seed)
    TIMEOUTS_SERVED.clear()
    junk = [lines(300), "x" * 20_000, "row\n" * 5000]
    win = hostile_tree(rng, junk=junk)
    element = hostile_tree(rng, junk=junk) if rng.random() < 0.5 else None
    ex = extract(FakeAxReader(window=win, element=element))  # type: ignore[arg-type]
    assert ex.nodes_visited <= WalkLimits().max_nodes + 2
    assert len(set(ex.reasons)) == len(ex.reasons)
    assert (ex.text is None) == (ex.text_source == "none")
    if ex.text_source == "terminal_tail":
        assert ex.text is not None
        assert ex.text.count("\n") < TAIL.max_lines
        assert len(ex.text.encode()) <= TAIL.max_bytes
    assert ex.health != "empty"
    assert len(TIMEOUTS_SERVED) <= 1
    if TIMEOUTS_SERVED:
        assert ex.health in ("partial", "timeout")


# --- registry and end to end ----------------------------------------------------------------


@pytest.mark.parametrize("bundle_id", TERMINAL_BUNDLE_IDS)
def test_default_registry_routes_terminals_to_one_terminal_adapter(bundle_id: str) -> None:
    r = default_registry()
    assert isinstance(r(bundle_id), TerminalAdapter)
    assert r(bundle_id) is r(TERMINAL_BUNDLE_IDS[0])
    assert r.routes[bundle_id.casefold()] == "terminal"


def test_terminal_bundle_ids() -> None:
    assert TERMINAL_BUNDLE_IDS == (
        "com.mitchellh.ghostty",
        "com.googlecode.iterm2",
        "com.apple.Terminal",
        "dev.zellij.Zellij",
    )


def test_override_can_opt_a_terminal_out_to_generic() -> None:
    r = default_registry(overrides={"com.apple.Terminal": "generic"})
    assert isinstance(r("com.apple.Terminal"), GenericAdapter)
    assert isinstance(r("com.mitchellh.ghostty"), TerminalAdapter)


def test_capture_service_publishes_a_terminal_tail_event() -> None:
    reader = FakeAxReader(window=window("cargo test"), element=text_area(value=lines(200) + "\n\n"))
    r = rig(reader=reader, resolver=default_registry())
    app = AppInfo(pid=4242, bundle_id="com.mitchellh.ghostty", name="Ghostty")
    r.service.on_launch(app)
    r.service.signal(app.pid, "AXValueChanged")
    r.clock.advance(1000)
    r.service.step()
    pub = FakePublisher()
    asyncio.run(r.service.flush(pub))
    [(_, data, _)] = pub.sent
    event = RawEvent.model_validate_json(data)
    doc = json.loads(data)
    assert doc["adapter"] == {"id": "terminal", "version": "1.0.0"}
    assert event.text is not None
    assert doc["text"]["source"] == "terminal_tail"
    assert event.text.value == lines(60, start=140)
    assert doc["text"]["truncated"] is True
    assert doc["ax"]["health"] == "ok"


# --- review round 1 (PR #22): a tail that starts inside a private key ------------------------

KEY_LINES = 80


def key_session(
    seed: int, after: int, algo: str = "RSA ", end: bool = True, key_lines: int = KEY_LINES
) -> tuple[str, list[str]]:
    """``cat id_rsa`` of an 80-line key, then ``after`` command lines. Returns the buffer and
    the key's body lines (built from fragments, never a literal)."""
    block = private_key_block(seeded(seed), lines=key_lines, algo=algo)
    rows = block.split("\n")
    if not end:
        rows = rows[:-1]
    commands = [f"$ make step{i}" for i in range(after)]
    return "\n".join(["$ cat ~/.ssh/id_rsa", *rows, *commands]) + "\n", rows[1 : key_lines + 1]


def leaks(text: str | None, body: list[str]) -> list[str]:
    """Any 16-char run of a key body line that survived."""
    if not text:
        return []
    return [line[i : i + 16] for line in body for i in range(49) if line[i : i + 16] in text]


def test_tail_starting_inside_a_key_drops_the_body_through_the_end_line() -> None:
    value, body = key_session(1, after=10)
    text, truncated, reasons = tail(value)
    assert text == "\n".join(f"$ make step{i}" for i in range(10))
    assert truncated
    assert "private_key_cut" in reasons
    assert leaks(text, body) == []


def test_tail_inside_a_key_with_no_end_line_yet_is_dropped_whole() -> None:
    value, _ = key_session(2, after=0, end=False)
    assert tail(value) == (None, False, ("private_key_cut",))


def test_begin_line_before_the_split_window_is_still_seen() -> None:
    """A 26 KB key body with no END yet: BEGIN lies before the 16 KiB window, in the lookback."""
    value, _ = key_session(6, after=0, end=False, key_lines=400)
    assert value.index("BEGIN") < len(value) - 2 * (TAIL.max_bytes + 1)
    assert tail(value) == (None, False, ("private_key_cut",))


def test_orphan_end_line_at_the_buffer_start_drops_the_body() -> None:
    """Scrollback already evicted the BEGIN line: nothing was cut, the guard still applies."""
    value, body = key_session(3, after=3)
    orphan = value.split("\n", 2)[2]  # no "$ cat" line, no BEGIN line
    text, truncated, reasons = tail(orphan)
    assert text == "$ make step0\n$ make step1\n$ make step2"
    assert truncated
    assert "private_key_cut" in reasons
    assert leaks(text, body) == []


def test_complete_key_inside_the_tail_is_left_for_the_scrubber() -> None:
    whole = "$ cat k\n" + private_key_block(seeded(4)) + "\n$ ls"
    assert tail(whole) == (whole, False, ())


def test_key_after_the_cut_is_closed_by_an_earlier_end() -> None:
    """A block that ended before the cut does not make the tail look open."""
    old, _ = key_session(5, after=200)
    text, truncated, reasons = tail(old)
    assert text == "\n".join(f"$ make step{i}" for i in range(140, 200))
    assert truncated
    assert "private_key_cut" not in reasons


@settings(max_examples=40, deadline=None)
@given(
    after=st.integers(0, 70),
    seed=st.integers(0, 2**16),
    algo=st.sampled_from(["RSA ", "OPENSSH ", "EC ", ""]),
    end=st.booleans(),
)
def test_no_key_body_reaches_the_published_event(
    after: int, seed: int, algo: str, end: bool
) -> None:
    """End to end with the real scrubber: wherever the 60-line window starts in the key, no
    16-char run of a body line is published."""
    value, body = key_session(seed, after, algo, end)
    reader = FakeAxReader(window=window("zsh"), element=text_area(value=value))
    r = rig(reader=reader, resolver=default_registry(), scrubber=GitleaksScrubber())
    app = AppInfo(pid=4242, bundle_id="com.mitchellh.ghostty", name="Ghostty")
    r.service.on_launch(app)
    r.service.signal(app.pid, "AXValueChanged")
    r.clock.advance(1000)
    r.service.step()
    pub = FakePublisher()
    asyncio.run(r.service.flush(pub))
    for _, data, _ in pub.sent:
        event = RawEvent.model_validate_json(data)
        assert leaks(event.text.value if event.text else None, body) == []


# --- review round 1 (PR #22) nit: a byte cut on a whitespace boundary keeps the line ---------


def test_byte_cut_landing_before_whitespace_keeps_the_newest_line() -> None:
    newest = " tail " + "w " * 40 + "w\nend"
    value = "older\n" + "x" * 30 + newest
    text, truncated, _ = tail(value, TailLimits(max_bytes=len(newest)))
    assert text == newest.lstrip()
    assert truncated


def test_byte_cut_landing_on_a_newline_keeps_the_rest() -> None:
    value = "oldline" + "\nnew one\nnewest"
    text, _, _ = tail(value, TailLimits(max_bytes=len("\nnew one\nnewest")))
    assert text == "new one\nnewest"


# --- review round 2 (PR #22): a cut inside the BEGIN marker itself -------------------------

_DASH = "-" * 5
_BEGIN = f"{_DASH}BEGIN RSA PRIVATE KEY{_DASH}"


@pytest.mark.parametrize("end", [False, True], ids=["no_end", "end"])
@pytest.mark.parametrize("offset", range(len(_BEGIN) + 1))
def test_cut_anywhere_in_the_begin_marker_keeps_no_key_body(offset: int, end: bool) -> None:
    """An env dump puts a whole key on one line (newlines as spaces). Wherever the byte cut
    lands in the BEGIN marker, e.g. on the space in "BEGIN RSA", no body may survive."""
    block = private_key_block(seeded(50 + offset), lines=130)
    rows = block.split("\n")
    body = rows[1:-1]
    line = " ".join(rows if end else rows[:-1])
    assert line.startswith(_BEGIN)
    head = "older output\nPRIVATE_KEY="
    value = head + line
    cut = len(head) + offset  # ASCII: chars == bytes
    text, truncated, reasons = tail(value, TailLimits(max_bytes=len(value) - cut))
    assert leaks(text, body) == []
    assert text is None
    assert not truncated
    if not end:
        assert "private_key_cut" in reasons


_END = f"{_DASH}END RSA PRIVATE KEY{_DASH}"


@pytest.mark.parametrize("offset", range(1, len(_END)))
def test_cut_inside_the_end_marker_keeps_only_what_follows_it(offset: int) -> None:
    block = private_key_block(seeded(90 + offset), lines=20)
    line = " ".join(block.split("\n"))
    head = "KEY=" + line[: -len(_END)]
    value = "older\n" + head + line[-len(_END) :] + " next words here"
    cut = len("older\n") + len(head) + offset
    text, truncated, reasons = tail(value, TailLimits(max_bytes=len(value) - cut))
    assert text == "next words here"
    assert truncated
    assert "text_clipped" in reasons
