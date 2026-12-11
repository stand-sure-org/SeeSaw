"""GitleaksScrubber: vendored rules, SeeSaw rules, fail-closed paths, idempotency, no leaks."""

from __future__ import annotations

import random
import time

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from planted import PLANTERS, github_pat, secret_part, seeded

from seesaw.privacy.rules import SCRUBBER_VERSION, RulesError, load_rules, shannon_entropy
from seesaw.privacy.scrubber import GitleaksScrubber, ScrubBudgetExceeded
from seesaw.privacy.url import sanitize_url

SCRUBBER = GitleaksScrubber()


def rng(seed: int = 7) -> random.Random:
    return seeded(seed)


# --- loading -------------------------------------------------------------------------------


def test_all_vendored_regex_rules_compile() -> None:
    rules = load_rules()
    assert len(rules.rules) == 221  # 222 rules, pkcs12-file is path-only
    assert rules.version == SCRUBBER_VERSION == "gitleaks-8.30.1+seesaw-2"
    assert SCRUBBER.version == SCRUBBER_VERSION


def test_scrubber_version_matches_the_contract_fixtures() -> None:
    import json
    from pathlib import Path

    raw = Path(__file__).resolve().parents[2] / "contracts" / "fixtures" / "typical" / "raw.json"
    assert json.loads(raw.read_text())["privacy"]["scrubber"] == SCRUBBER.version


@pytest.mark.parametrize(
    "toml",
    [
        "this is not toml [[[",
        '[[rules]]\nid = "x"\nregex = "(unclosed"\n',
        '[[rules]]\nid = "x"\nregex = "(?<=lookbehind)a"\n',  # RE2 rejects
        'title = "no rules"\n',
        '[[rules]]\nid = "x"\nregex = "a"\n[[rules.allowlists]]\ndescription = "empty"\n',
    ],
)
def test_corrupt_rule_set_fails_to_load(toml: str) -> None:
    with pytest.raises(RulesError):
        load_rules(toml)


def test_entropy_matches_gitleaks() -> None:
    assert shannon_entropy("") == 0
    assert shannon_entropy("aaaa") == 0
    assert shannon_entropy("abcd") == 2.0
    assert shannon_entropy("0123456789abcdef") == 4.0


# --- redaction -------------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(PLANTERS))
def test_each_planted_kind_is_redacted(name: str) -> None:
    planted = PLANTERS[name](rng())
    # A Cookie header's value runs to the end of its line (DESIGN 5.1), so "after" goes there.
    sep = "\n" if name == "cookie-header" else " "
    text, counts = SCRUBBER.scrub(f"before {planted}{sep}after")
    assert secret_part(name, planted) not in text
    assert "[REDACTED:" in text
    assert sum(counts.values()) >= 1
    assert text.startswith("before ")
    assert text.endswith(f"{sep}after")


def test_marker_names_the_rule_and_counts_it() -> None:
    token = github_pat(rng())
    text, counts = SCRUBBER.scrub(f"export GH={token}\nexport GH2={github_pat(rng(8))}")
    assert text.count("[REDACTED:github-pat]") == 2
    assert counts == {"github-pat": 2}


def test_path_only_rule_allowlist_does_not_allow_everything() -> None:
    # github-pat's allowlist has only `paths`; with no path it must not match vacuously.
    text, _ = SCRUBBER.scrub(github_pat(rng()))
    assert text == "[REDACTED:github-pat]"


def test_gitleaks_rule_redacts_the_whole_match_not_a_group_fragment() -> None:
    url = PLANTERS["teams-webhook"](rng())
    text, counts = SCRUBBER.scrub(f"posting to {url} now")
    assert text == "posting to [REDACTED:microsoft-teams-webhook] now"
    assert counts == {"microsoft-teams-webhook": 1}


def test_spans_are_character_offsets_with_non_ascii_prefix() -> None:
    token = github_pat(rng())
    text, _ = SCRUBBER.scrub(f"é… ü {token} ✓")
    assert text == "é… ü [REDACTED:github-pat] ✓"


def test_truncated_private_key_block_is_redacted_to_the_end() -> None:
    block = PLANTERS["private-key"](rng())
    cut = block[: len(block) // 2]  # terminal tail lost the END line
    text, counts = SCRUBBER.scrub("$ cat id_rsa\n" + cut)
    assert cut.split("\n")[1] not in text
    assert sum(counts.values()) >= 1


def test_private_key_block_without_its_begin_line_is_redacted_from_the_start() -> None:
    """PR #22: a terminal tail keeps the END line and loses BEGIN; the body must still go."""
    block = PLANTERS["private-key"](rng(), lines=20)
    body = block.split("\n")[1:-1]
    orphan = "\n".join(body[5:]) + "\n" + block.rsplit("\n", 1)[1]
    text, counts = SCRUBBER.scrub(orphan + "\n$ git status\nclean")
    assert text.endswith("\n$ git status\nclean")
    assert not any(line[i : i + 16] in text for line in body for i in range(0, 49))
    assert counts.get("seesaw-private-key-tail") == 1


def test_whole_private_key_block_keeps_the_text_before_it() -> None:
    """The BEGIN-less rule must not swallow the prompt before a complete block."""
    block = PLANTERS["private-key"](rng())
    text, counts = SCRUBBER.scrub("$ cat id_rsa\n" + block + "\n$ ls")
    assert text.startswith("$ cat id_rsa\n[REDACTED:")
    assert text.endswith("]\n$ ls")
    assert block.split("\n")[1] not in text
    assert "seesaw-private-key-tail" not in counts


def test_url_userinfo_is_removed_not_marked() -> None:
    text, counts = SCRUBBER.scrub("clone https://bob:" + "hunter2x@git.example.com/repo.git")
    assert text == "clone https://git.example.com/repo.git"
    assert counts == {"url-userinfo": 1}


@pytest.mark.parametrize(
    "value",
    [
        "commit 3f2a1b9c0d1122334455667788990011aabbccdd",  # hex SHA: entropy <= 4.0
        "id 01M8XK00000000000000000001 and 01JEZ3Q7K2M5N8P1R4S6T9V0WX",  # ULIDs: no lowercase
        "uuid 123e4567-e89b-12d3-a456-426614174000",
        "/Users/me/src/seesaw/gate/model.py",
        "password=$DB_PASSWORD and token: ${TOKEN}",  # gitleaks global allowlist
        "the secret is out, the token went missing",
        "https://example.com/blog/how-we-built-the-gate-in-2026-part-3",
        "sha256 9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
    ],
)
def test_common_non_secrets_are_kept(value: str) -> None:
    assert SCRUBBER.scrub(value) == (value, {})


def test_gitleaks_allow_marker_is_not_honoured() -> None:
    token = github_pat(rng())
    text, _ = SCRUBBER.scrub(f"{token} # gitleaks:allow")
    assert token not in text


# --- fail closed -----------------------------------------------------------------------------


def test_lone_surrogate_raises() -> None:
    with pytest.raises(UnicodeEncodeError):
        SCRUBBER.scrub("value \udc80 here")


def test_budget_overrun_raises() -> None:
    slow = GitleaksScrubber(budget_ms=0.0)
    with pytest.raises(ScrubBudgetExceeded):
        slow.scrub("token secret password key " * 50)


# --- idempotency and no-leak properties --------------------------------------------------------

FILLER = st.text(
    alphabet=st.sampled_from(list("abcdefghij klmnop qrstuvwxyz ABC 0123 .,:;-_/\n")),
    max_size=200,
)


@settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    before=FILLER,
    after=FILLER,
    kind=st.sampled_from(sorted(PLANTERS)),
    seed=st.integers(0, 10_000),
)
def test_planted_secret_never_survives(before: str, after: str, kind: str, seed: int) -> None:
    planted = PLANTERS[kind](seeded(seed))
    text, counts = SCRUBBER.scrub(f"{before}\n{planted}\n{after}")
    assert secret_part(kind, planted) not in text
    assert counts


@settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    before=FILLER,
    after=FILLER,
    kind=st.sampled_from(sorted(PLANTERS)),
    seed=st.integers(0, 10_000),
)
def test_rescrub_is_idempotent(before: str, after: str, kind: str, seed: int) -> None:
    once, _ = SCRUBBER.scrub(f"{before} {PLANTERS[kind](seeded(seed))} {after}")
    assert SCRUBBER.scrub(once) == (once, {})


@settings(max_examples=100, deadline=None)
@given(st.text(max_size=300).filter(lambda s: not any(0xD800 <= ord(c) <= 0xDFFF for c in s)))
def test_arbitrary_text_scrubs_and_rescrubs_stably(value: str) -> None:
    once, _ = SCRUBBER.scrub(value)
    assert SCRUBBER.scrub(once) == (once, {})


# --- performance -----------------------------------------------------------------------------


def _p95(values: list[float]) -> float:
    return sorted(values)[int(len(values) * 0.95) - 1]


def test_scrub_8_kib_within_25_ms() -> None:
    r = rng(3)
    prose = " ".join(
        "".join(r.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(6)) for _ in range(1300)
    )
    keyword_heavy = ("api key token secret password auth bearer " * 200)[:8192]
    samples = [prose[:8192], keyword_heavy, (prose[:4000] + github_pat(r) + prose[:4000])[:8192]]
    timings = []
    for _ in range(10):
        for s in samples:
            started = time.perf_counter()
            SCRUBBER.scrub(s)
            timings.append((time.perf_counter() - started) * 1000)
    assert _p95(timings) <= 25.0, f"p95 {_p95(timings):.1f} ms"


# --- url sanitiser ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://example.com/a?q=secret&page=2#frag", "https://example.com/a?q=&page="),
        ("https://bob:pw@example.com/a", "https://example.com/a"),
        ("https://example.com/a#token=abc", "https://example.com/a"),
        ("https://example.com/a?", "https://example.com/a"),
        ("http://[::1", "http://[::1"),
        ("https://example.com/cb?" + "a1B2c3D4e5F6g7H8", "https://example.com/cb"),
        ("https://example.com/x?ok=1&" + "we ird=2", "https://example.com/x?ok="),
        ("not a url at all", "not a url at all"),
    ],
)
def test_sanitize_url(url: str, expected: str) -> None:
    assert sanitize_url(url) == expected


@pytest.mark.parametrize(
    "template",
    ["token={}", "password: {}", 'api_key = "{}"', "Authorization: Bearer {}", "SECRET={}"],
)
def test_rescrub_of_assignments_does_not_nest_markers(template: str) -> None:
    once, counts = SCRUBBER.scrub(template.format(github_pat(rng())))
    assert counts
    assert SCRUBBER.scrub(once) == (once, {})


@settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    first=st.sampled_from(sorted(PLANTERS)),
    second=st.sampled_from(sorted(PLANTERS)),
    # No empty separator: two keys glued into one token defeat gitleaks too (no rule boundary,
    # entropy of the pair under the threshold); that limit is documented in DESIGN 5.1.
    sep=st.sampled_from(["=", ":", "/", "-", ".", ",", " "]),
    seed=st.integers(0, 10_000),
)
def test_adjacent_secrets_never_survive(first: str, second: str, sep: str, seed: int) -> None:
    a = PLANTERS[first](seeded(seed))
    b = PLANTERS[second](seeded(seed + 1))
    text, _ = SCRUBBER.scrub(f"x {a}{sep}{b} y")
    for kind, planted in ((first, a), (second, b)):
        assert secret_part(kind, planted) not in text


def test_seesaw_rules_use_an_anchored_allowlist() -> None:
    value = "pass" + "word=Kq7" + "false" + "Zr2x"
    text, counts = SCRUBBER.scrub(value)
    assert "Kq7" not in text
    assert counts == {"seesaw-secret-assignment": 1}
    assert SCRUBBER.scrub("password=false and token: null") == (
        "password=false and token: null",
        {},
    )


def test_every_rule_id_is_a_valid_contract_redaction() -> None:
    from seesaw.contracts.models import Redaction
    from seesaw.privacy.scrubber import SEESAW_RULES, USERINFO_RULE

    ids = load_rules().ids() + [r.id for r, _ in SEESAW_RULES] + [USERINFO_RULE]
    for rid in ids:
        Redaction(rule=rid, count=1)  # raises if the payload contract would reject it


def test_contract_fixtures_are_unchanged_by_the_real_scrubber() -> None:
    """The gate re-scrubs with this scrubber (G4); the golden pack must stay golden."""
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parents[2] / "contracts" / "fixtures"
    checked = 0
    for raw_file in sorted(root.glob("*/raw.json")):
        doc = json.loads(raw_file.read_text())
        window, text = doc["window"], doc.get("text") or {}
        for value in (window["title"], window["document"], window["url"], text.get("value")):
            if value is not None:
                assert SCRUBBER.scrub(value) == (value, {}), raw_file.parent.name
                checked += 1
    assert checked >= 10


# --- review round 1 (PR #16) -------------------------------------------------------------------


def test_finding_overlapping_a_marker_is_clipped_not_dropped() -> None:
    block = PLANTERS["private-key"](rng())
    cut = block[: len(block) // 2]  # no END line: the block runs to the end of the text
    body = cut.split("\n")[1]
    once, counts = SCRUBBER.scrub(f"{cut}\n$ make\nlog: [REDACTED:github-pat] done")
    assert body not in once
    assert "[REDACTED:github-pat]" in once
    assert counts.get("seesaw-private-key-block", 0) >= 1
    assert SCRUBBER.scrub(once) == (once, {})


def test_marker_with_an_unknown_id_is_not_protected() -> None:
    token = github_pat(rng())
    once, counts = SCRUBBER.scrub("[REDACTED:" + token + "]")
    assert token not in once
    assert counts
    assert SCRUBBER.scrub(once) == (once, {})


def test_url_userinfo_runs_to_the_last_at_sign() -> None:
    value = "clone https://bob:" + "p@ss1234" + "@host.example/x"
    once, counts = SCRUBBER.scrub(value)
    assert once == "clone https://host.example/x"
    assert counts == {"url-userinfo": 1}
    assert SCRUBBER.scrub(once) == (once, {})


def test_sanitize_url_userinfo_runs_to_the_last_at_sign() -> None:
    assert sanitize_url("https://bob:" + "p@ss1234" + "@host/x") == "https://host/x"


@pytest.mark.parametrize(
    ("template", "words"),
    [
        ('pass{}word = "correct horse battery staple"', ["correct", "horse", "battery", "staple"]),
        ("export PGPASS{}WORD='my db pass'", ["my db pass", " db ", "pass'"]),
        ('pass{}word = "unterminated value runs on', ["unterminated", "value", "runs"]),
    ],
)
def test_quoted_assignment_with_spaces_loses_every_word(template: str, words: list[str]) -> None:
    once, counts = SCRUBBER.scrub(template.format(""))
    for word in words:
        assert word not in once
    assert counts.get("seesaw-secret-assignment") == 1
    assert SCRUBBER.scrub(once) == (once, {})


class _Clock:
    """A fake monotonic clock: every reading is one second after the last."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        self.now += 1.0
        return self.now


def test_budget_is_checked_after_the_rule_loop() -> None:
    # One reading sets the deadline, then one per rule: budget == rule_count seconds lets
    # every in-loop check pass, so only a check after the loop can raise.
    n = SCRUBBER.rule_count
    scrubber = GitleaksScrubber(budget_ms=n * 1000.0, clock=_Clock())
    with pytest.raises(ScrubBudgetExceeded):
        scrubber.scrub("nothing secret here")


def test_budget_is_checked_after_merging() -> None:
    n = SCRUBBER.rule_count
    scrubber = GitleaksScrubber(budget_ms=(n + 1) * 1000.0, clock=_Clock())
    with pytest.raises(ScrubBudgetExceeded):
        scrubber.scrub(github_pat(rng()))
    assert GitleaksScrubber(budget_ms=(n + 2) * 1000.0, clock=_Clock()).scrub("x") == ("x", {})


@settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    kind=st.sampled_from(sorted(PLANTERS)),
    marker=st.sampled_from(["github-pat", "seesaw-high-entropy", "url-userinfo", "x"]),
    sep=st.sampled_from(["", " ", "\n", "=", ":"]),
    marker_first=st.booleans(),
    seed=st.integers(0, 10_000),
)
def test_secrets_next_to_markers_never_survive(
    kind: str, marker: str, sep: str, marker_first: bool, seed: int
) -> None:
    planted = PLANTERS[kind](seeded(seed))
    parts = [f"[REDACTED:{marker}]", planted]
    if not marker_first:
        parts.reverse()
    once, _ = SCRUBBER.scrub(f"a {sep.join(parts)} b")
    assert secret_part(kind, planted) not in once
    assert SCRUBBER.scrub(once) == (once, {})


def test_the_aws_docs_example_key_is_allowlisted_but_a_random_one_is_redacted() -> None:
    """E1 checklist step 4.4 (PR #49 review): the vendored aws-access-token rule allowlists
    keys ending in EXAMPLE, so the AWS docs key cannot show a redaction. Built in pieces so
    no key-shaped literal sits in the repo."""
    docs_key = "AKIA" + "IOSFODNN7" + "EXAMPLE"
    assert SCRUBBER.scrub(f"key {docs_key} end")[1] == {}
    random_key = "AKIA" + "PUGYBSEM" + "Y2XVKWSS"
    out, counts = SCRUBBER.scrub(f"key {random_key} end")
    assert counts == {"aws-access-token": 1}
    assert random_key not in out
