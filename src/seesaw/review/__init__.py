"""Reviewing the second opinion: deciding ``shadow`` -> ``on`` (julia-eval DESIGN 9.6).

``seesaw second-opinion review`` lists the events where the model and the rules disagreed,
with each event's text from the payload KV while it lives; ``mark`` records the owner's verdict
(rules right / model right / both useful / neither); ``summary`` counts, times and tests them.
Nothing here asks for input, so each step is one command that can run anywhere.

The marks file (``MARKS``) sits beside the daily logs and holds ids and labels, never text. Its
name is not a daily file's, so the 30-day prune keeps it, and the summary still counts verdicts
whose log lines have gone.
"""

from __future__ import annotations

import json
import math
import os
import random
import stat
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal, Protocol, get_args

from seesaw.gate.second import DEADLINE_S
from seesaw.nats.topology import TOPOLOGY
from seesaw.settings import support_dir

Verdict = Literal["rules", "model", "both", "neither"]
VERDICTS: tuple[str, ...] = get_args(Verdict)
MARKS = "marks.jsonl"
LOG_DIR = "second-opinion"
"""The gate's ``SECOND_OPINION_DIR``; a test keeps the two equal."""
TEXT_CHARS = 600
TITLE_CHARS = 160
LIMIT = 20
MIN_DISCORDANT = 10
"""Below this many rules-right plus model-right marks, the test cannot tell them apart."""
REFERENCE_P50_MS = 8.8
"""Julia 1, label alone, in both orders (julia-eval DESIGN 9.5)."""
TTL_MS = int(TOPOLOGY.payloads.ttl_s * 1000)


class MarkError(ValueError):
    """A verdict that is not one of ``VERDICTS``, or a line that is not a disagreement."""


@dataclass(frozen=True, slots=True)
class Mark:
    raw_id: str
    verdict: str
    rules_label: str
    model_label: str
    ts_ms: int


class Payloads(Protocol):
    async def get(self, raw_id: str) -> bytes | None:
        """The stored payload, or None when the key is not there (expired, deleted, never)."""
        ...


def default_dir() -> Path:
    return support_dir() / LOG_DIR


def disagreements(lines: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Lines where the model answered with another label than the rules'."""
    return [x for x in lines if x.get("agree") is False and isinstance(x.get("model_label"), str)]


# --- marks --------------------------------------------------------------------------------


def add_mark(directory: Path, line: Mapping[str, Any], verdict: str, *, now_ms: int) -> Mark:
    """Append the verdict for ``line``; a later mark for the same event replaces it."""
    if verdict not in VERDICTS:
        raise MarkError(f"a verdict is one of {', '.join(VERDICTS)}")
    if not disagreements([line]):
        raise MarkError("not a disagreement in the log")
    mark = Mark(line["raw_id"], verdict, line["rules_label"], line["model_label"], now_ms)
    data = (json.dumps(asdict(mark), ensure_ascii=False) + "\n").encode()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if stat.S_IMODE(directory.stat().st_mode) != 0o700:
        directory.chmod(0o700)
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW
    fd = os.open(directory / MARKS, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        if os.write(fd, data) != len(data):
            raise OSError("short write")
    finally:
        os.close(fd)
    return mark


def read_marks(directory: Path) -> dict[str, Mark]:
    """The last mark per event; lines that do not parse or are incomplete are skipped."""
    try:
        raw = (directory / MARKS).read_bytes()
    except FileNotFoundError:
        return {}
    marks: dict[str, Mark] = {}
    for item in raw.splitlines():
        try:
            doc = json.loads(item)
            mark = Mark(**doc) if isinstance(doc, dict) else None
        except (ValueError, TypeError):
            continue
        if mark is None or mark.verdict not in VERDICTS:
            continue
        texts = (mark.raw_id, mark.rules_label, mark.model_label)
        if not all(isinstance(x, str) for x in texts) or not isinstance(mark.ts_ms, int):
            continue
        marks[mark.raw_id] = mark
    return marks


# --- review -------------------------------------------------------------------------------


def clean(text: str, limit: int) -> str:
    """One line of at most ``limit`` characters with no control characters: captured text
    must not drive the terminal."""
    flat = " ".join("".join(c if c.isprintable() or c.isspace() else "?" for c in text).split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


async def render_review(
    lines: Sequence[Mapping[str, Any]],
    marks: Mapping[str, Mark],
    payloads: Payloads,
    *,
    now_ms: int,
    show_marked: bool = False,
    limit: int = LIMIT,
    rng: random.Random | None = None,
) -> str:
    """The disagreements with text, oldest first, each with the command that marks it. With
    ``rng``, in random order: captures come in bursts from one app, so a session read in log
    order judges one burst, and its marks are not independent."""
    todo = [x for x in disagreements(lines) if show_marked or x["raw_id"] not in marks]
    if rng is not None:
        rng.shuffle(todo)
    if not todo:
        return "No disagreements to review.\n"
    shown: list[str] = []
    more = 0
    without: Counter[str] = Counter()
    for line in todo:
        if now_ms - line["ts_ms"] > TTL_MS:
            without["past the payload TTL"] += 1
            continue
        if len(shown) >= limit:
            more += 1
            continue
        data = await payloads.get(line["raw_id"])
        if data is None:
            without["not stored under its own id (aggregated into another event, or expired)"] += 1
            continue
        try:
            body = _describe(data)
        except (ValueError, KeyError, TypeError, AttributeError):
            without["unreadable payload"] += 1
            continue
        shown.append(_entry(line, marks.get(line["raw_id"]), body))
    out = "\n".join(shown)
    if more:
        out += f"\n{more} more with text; mark these, then run review again.\n"
    for why, n in without.items():
        out += f"{n} without text: {why}.\n"
    return out


def _entry(line: Mapping[str, Any], mark: Mark | None, body: list[str]) -> str:
    raw_id = line["raw_id"]
    head = raw_id if mark is None else f"{raw_id}  marked {mark.verdict}"
    head += f"  {clean(str(line.get('bundle_id')), TITLE_CHARS)}"
    labels = (
        f"  rules {line['rules_label']} {line['rules_confidence']:.2f}   "
        f"model {line['model_label']} {line['model_confidence']:.2f}"
    )
    how = f"  seesaw second-opinion mark {raw_id} {'|'.join(VERDICTS)}"
    return "\n".join([head, labels, *body, how, ""])


def _describe(data: bytes) -> list[str]:
    doc = json.loads(data)
    window = doc["window"]
    body = []
    for key in ("title", "document", "url"):
        if window.get(key):
            body.append(f"  {key}: {clean(window[key], TITLE_CHARS)}")
    count = doc["gate"]["aggregate_count"]
    if count > 1:
        body.append(f"  stands for {count} events")
    content = doc.get("content")
    text = clean(content["text"], TEXT_CHARS) if content else ""
    body.append(f"  text: {text or '(no text)'}")
    return body


# --- summary ------------------------------------------------------------------------------


def mcnemar_p(b: int, c: int) -> float:
    """Exact two-sided McNemar: the binomial test of ``b`` against ``c`` at one half."""
    n = b + c
    if n == 0:
        return 1.0
    tail = sum(math.comb(n, k) for k in range(min(b, c) + 1)) / 2**n
    return min(1.0, 2 * tail)


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """Wilson score interval of ``k`` of ``n`` (95% at the default ``z``)."""
    if n == 0:
        return 0.0, 1.0
    p = k / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return max(0.0, centre - half), min(1.0, centre + half)


def _percentile(values: Sequence[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q * len(ordered)) - 1)]


def summarize(lines: Sequence[Mapping[str, Any]], marks: Mapping[str, Mark]) -> str:
    answered = [x for x in lines if isinstance(x.get("model_label"), str)]
    failed = sum(1 for x in lines if x.get("error") and not isinstance(x.get("model_label"), str))
    late = sum(1 for x in lines if x.get("late"))
    agreed = sum(1 for x in answered if x.get("agree") is True)
    out = [f"{len(lines)} events asked, {len(answered)} answered, {failed} failed, {late} late"]
    if answered:
        pct = round(100 * agreed / len(answered))
        out.append(f"agree {agreed} of {len(answered)} ({pct}%)")
        ms = [float(x["ms"]) for x in answered]
        out.append(
            f"latency p50 {_percentile(ms, 0.5):.1f} ms, p95 {_percentile(ms, 0.95):.1f} ms, "
            f"max {max(ms):.1f} ms (Julia 1 measured {REFERENCE_P50_MS} ms p50)"
        )
        # The call alone: in on, time queued behind another call counts too, so this is a ceiling.
        deadline_ms = round(DEADLINE_S * 1000, 6)  # 0.07 * 1000 is 70.00000000000001
        inside = sum(1 for m in ms if m <= deadline_ms)
        out.append(
            f"inside the default on deadline ({deadline_ms:.0f} ms): {inside} of {len(ms)} "
            f"answered ({round(100 * inside / len(ms))}%)"
        )
    else:
        out.append("no answers yet")
    differ = disagreements(lines)
    pairs = Counter(f"{x['rules_label']} -> {x['model_label']}" for x in differ)
    for pair, n in pairs.most_common(5):
        out.append(f"  {pair}  {n}")
    done = sum(1 for x in differ if x["raw_id"] in marks)
    out.append(f"{len(differ)} disagreements, {done} marked, {len(differ) - done} left")
    v = Counter(m.verdict for m in marks.values())
    out.append(
        f"rules right {v['rules']}, model right {v['model']}, "
        f"both useful {v['both']}, neither {v['neither']}"
    )
    p = mcnemar_p(v["rules"], v["model"])
    test = f"McNemar (exact): p = {p:.3f}, on rules right vs model right"
    if v["rules"] + v["model"] < MIN_DISCORDANT:
        test += f"; too few to decide (under {MIN_DISCORDANT})"
    out.append(test)
    out.append("both useful is the case for on, whatever the test says (DESIGN 9.6)")
    if marks:
        useful = v["model"] + v["both"]
        lo, hi = wilson(useful, len(marks))
        out.append(
            f"second label useful (model right or both useful): {useful} of {len(marks)} "
            f"({round(100 * useful / len(marks))}%), 95% CI {round(100 * lo)}-{round(100 * hi)}%"
        )
        out.extend(_by_app(lines, marks))
    out.extend(_previous(lines, marks))
    return "\n".join(out) + "\n"


def _by_app(lines: Sequence[Mapping[str, Any]], marks: Mapping[str, Mark]) -> list[str]:
    """Marks per app, most first: one bursty app can carry a small sample."""
    app = {x["raw_id"]: x.get("bundle_id") or "(no app)" for x in lines}
    per: dict[str, Counter[str]] = {}
    for m in marks.values():
        per.setdefault(app.get(m.raw_id, "(not in the log)"), Counter())[m.verdict] += 1
    out = ["marks by app:"]
    for name, c in sorted(per.items(), key=lambda kv: (-sum(kv[1].values()), kv[0])):
        parts = ", ".join(f"{v} {c[v]}" for v in VERDICTS if c[v])
        out.append(f"  {name} {sum(c.values())}: {parts}")
    return out


def _previous(lines: Sequence[Mapping[str, Any]], marks: Mapping[str, Mark]) -> list[str]:
    """DESIGN 9.7: would the previous kept label of the same app process have helped? Counts
    only: the log holds the events the rules were unsure of, not every event."""
    logged = [x for x in lines if "prev_label" in x]
    if not logged:
        return ["previous label: not logged yet"]
    known = [x for x in logged if isinstance(x.get("prev_label"), str)]
    out = [
        f"previous label (same app process): {len(known)} of {len(lines)} events, "
        f"{len(logged) - len(known)} first, {len(lines) - len(logged)} not logged"
    ]
    for name, changed in (("same window", False), ("window changed", True)):
        group = [x for x in known if x.get("window_changed") is changed]
        rules = sum(1 for x in group if x["prev_label"] == x["rules_label"])
        model = sum(1 for x in group if x["prev_label"] == x.get("model_label"))
        out.append(f"  {name} {len(group)}: previous = rules {rules}, = model {model}")
    right: Counter[str] = Counter()
    for x in known:
        mark = marks.get(x["raw_id"])
        if mark is None or mark.verdict not in ("rules", "model"):
            continue  # both or neither: no single right label
        truth = mark.rules_label if mark.verdict == "rules" else mark.model_label
        right["marked"] += 1
        right[mark.verdict] += 1
        right["previous"] += x["prev_label"] == truth
    out.append(
        f"  marked {right['marked']}: previous right {right['previous']}, "
        f"rules right {right['rules']}, model right {right['model']}"
    )
    return out
