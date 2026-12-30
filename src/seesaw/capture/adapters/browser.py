"""The browser adapter (FR-008, FR-024, SPEC US3): Chrome, Edge, Brave, Vivaldi and Safari;
other Chromium browsers by config (an override to the adapter id ``browser``).

Order of reads, each one a step further into the page, and the first timeout ends them all:

1. The focused window (none: ``empty``, nothing more is read) and its ``AXTitle``.
2. **Private window** (AC3.3, best effort, unverified until E1): a marker word in the title,
   or a marker in a configured window attribute (``AXIdentifier``). On a match, or when a
   marker attribute timed out with the title already in hand ("on uncertainty prefer
   suppress"), the extraction is ``private`` with no title, URL or text, and nothing more is
   read. A window or title timeout has read nothing, so it stays a plain ``timeout``.
3. The focused element, then the ``AXWebArea``: the focused element if it is one, else a
   bounded walk below the window.
4. The URL: the web area's ``AXURL``, else the window's ``AXDocument`` (Safari), through
   ``display_url``. ``AXDocument`` is never published as the document: it is the page URL.
5. Text: none if the focused element is secure. Else ``AXSelectedText`` of the focused
   element, then of the web area (AC3.2); else an excerpt of the page. URL-shaped words in
   either go through ``display_url`` too: Cmd-L leaves the whole URL selected in the address
   field, and settings pages show webhook URLs.

The excerpt is the web area's rendered text (``AXStaticText`` values) in document order, by
an iterative depth-first walk within the node, depth and fan-out caps, at most 8 KiB. Form
fields and secure fields are skipped unread (a typed value is the user's, not the page's).
Pieces are joined with nothing between them, so a token that markup split over two nodes is
whole again for the scrubber. The first cap, timeout or the byte limit ends the excerpt: it
is always a prefix of the page, never a page with a hole in it, and a word the end cut
through is dropped. A private-key marker in it (spaces ignored) ends it before the marker.

``prepare`` wakes Chromium's tree with one ``AXManualAccessibility = true`` write on the
application element (AC3.4; never ``AXEnhancedUserInterface``, which disturbs window
management). The service calls it once per pid launch. The outcome is logged; a refusal or a
timeout is not retried (the frames come out ``degraded`` and the crop path applies).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from itertools import islice

from seesaw.capture.adapters.base import (
    Probe,
    WalkLimits,
    clip_text,
    health_of,
    is_secure,
    walk,
)
from seesaw.capture.ports import TIMED_OUT, AxNode, AxReader, Extraction
from seesaw.contracts.models import TextSource
from seesaw.log import EVENTS
from seesaw.privacy.url import display_url, sanitize_urls_in_text

log = logging.getLogger(__name__)

WAKE = EVENTS.define(
    4007,
    "capture_browser_wake",
    logging.INFO,
    "accessibility wake for pid {pid} ({adapter}): {outcome}",
)

CHROMIUM_BUNDLE_IDS: tuple[str, ...] = (
    "com.google.Chrome",
    "com.microsoft.edgemac",
    "com.brave.Browser",
    "com.vivaldi.Vivaldi",
    # Release channels (external review 2026-12-07): same engine, same private-window titles.
    "com.google.Chrome.beta",
    "com.google.Chrome.dev",
    "com.google.Chrome.canary",
    "com.microsoft.edgemac.Beta",
    "com.microsoft.edgemac.Dev",
    "com.microsoft.edgemac.Canary",
    "com.brave.Browser.beta",
    "com.brave.Browser.nightly",
    # PR #24 review round 1: Chromium builds that keep Chromium's private-window titles
    # (Ungoogled Chromium ships as org.chromium.Chromium too). Ids not checked against an
    # installed Info.plist; E1 confirms them with the markers.
    "org.chromium.Chromium",
    "org.chromium.Thorium",
    "com.vivaldi.Vivaldi.snapshot",
)
"""Routed to ``browser`` by default (PR #23 review): without a route these fall to the generic
adapter, which has no private-window check. Arc stays out (DECISION D6) and, like the browsers
with no adapter (Firefox, Zen, Orion), is on the default denylist instead."""
_CHROME_APP_ID = re.compile(r"com\.google\.chrome\.app\.[a-p]{32}")


def is_chrome_app(bundle_id: str) -> bool:
    """Whether this is a site installed as an app from Chrome (``~/Applications/Chrome Apps``).
    It runs in Chrome, so it is treated as Chrome (owner, 2026-12-30). An app id is 32 letters
    from a to p."""
    return _CHROME_APP_ID.fullmatch(bundle_id.strip().casefold()) is not None


CHROMIUM_TITLE_MARKERS: tuple[str, ...] = (
    "incognito",  # Chrome
    "inprivate",  # Edge
    "private browsing",
    "private window",  # Brave, Vivaldi
    "private tab",
)
CHROMIUM_TITLE_SUFFIXES: tuple[str, ...] = ("private",)
"""Matched only as the title's last word after a separator (``Page - Private``, ``(Private)``),
so "Private equity" or "private key rotation" in a page title does not trigger it."""
SAFARI_BUNDLE_IDS: tuple[str, ...] = ("com.apple.Safari", "com.apple.SafariTechnologyPreview")
SAFARI_TITLE_MARKERS: tuple[str, ...] = ("private browsing",)
SAFARI_FAIL_CLOSED_TITLES: frozenset[str] = frozenset({"start page"})
"""E1 row 3.4 (2026-12-15): on macOS 27 a private window's start page is titled plain
"Start Page", with no marker. A whole title equal to one of these is treated as private;
start pages carry nothing worth capturing, so normal windows lose nothing. English only:
a localized start-page title is a known limit (DESIGN)."""

WAKE_ATTRIBUTE = "AXManualAccessibility"
WEB_AREA = "AXWebArea"
STATIC_TEXT = "AXStaticText"
FIELD_ROLES = frozenset({"AXTextField", "AXTextArea", "AXComboBox", "AXSearchField"})
"""Editable roles: their values are what the user typed, never part of the excerpt."""

NAVIGATION = "AXLandmarkNavigation"
"""The subrole of a page's menus (``<nav>``, ``role=navigation``)."""

EXCERPT_BYTES = 8192
"""AC3.2 / FR-009: the excerpt's UTF-8 limit."""

_KEY_MARKER = re.compile(r"(?:BEGIN|END)[A-Z0-9]*PRIVATEKEY")
"""A PEM/OpenSSH marker with its spaces removed (markup can split a marker anywhere)."""


@dataclass(frozen=True, slots=True)
class _Markers:
    title: re.Pattern[str] | None
    suffix: re.Pattern[str] | None
    attribute: re.Pattern[str] | None
    attributes: tuple[str, ...]


def _words(markers: Sequence[str]) -> re.Pattern[str] | None:
    if not markers:
        return None
    # Not ``\b``: it never holds beside a marker that starts or ends with punctuation
    # (``[private]``), which would fail open. For word markers the two are the same.
    return re.compile(r"(?i)(?<!\w)(?:" + "|".join(re.escape(m) for m in markers) + r")(?!\w)")


def _suffix(markers: Sequence[str]) -> re.Pattern[str] | None:
    """The title's last word, after ``-``, an en or em dash, ``|``, ``:`` or ``(``."""
    if not markers:
        return None
    words = "|".join(re.escape(m) for m in markers)
    return re.compile(r"(?i)[-\u2013\u2014|:(]\s*(?:" + words + r")\)?\s*$")


def _anywhere(markers: Sequence[str]) -> re.Pattern[str] | None:
    if not markers:
        return None
    return re.compile("(?i)" + "|".join(re.escape(m) for m in markers))


@dataclass(slots=True)
class _Excerpt:
    pieces: list[str] = field(default_factory=list)
    size: int = 0
    complete: bool = True
    menus: bool = False
    """Whether a menu was skipped."""

    def has_text(self) -> bool:
        return any(not piece.isspace() for piece in self.pieces)

    def add(self, text: str) -> None:
        self.pieces.append(text)
        self.size += len(text.encode("utf-8"))

    def gap(self) -> None:
        """A skipped field: a line break, once, never at the start."""
        if self.pieces and not self.pieces[-1].endswith("\n"):
            self.add("\n")


class BrowserAdapter:
    version = "1.0.0"

    def __init__(
        self,
        adapter_id: str,
        *,
        wake: bool,
        title_markers: Sequence[str] = CHROMIUM_TITLE_MARKERS,
        title_suffixes: Sequence[str] = CHROMIUM_TITLE_SUFFIXES,
        attribute_markers: Sequence[str] = ("incognito", "private"),
        marker_attributes: Sequence[str] = ("AXIdentifier",),
        fail_closed_titles: frozenset[str] = frozenset(),
        no_window_is_private: bool = False,
        title_optional: bool = False,
        limits: WalkLimits | None = None,
        excerpt_bytes: int = EXCERPT_BYTES,
    ) -> None:
        if excerpt_bytes < 1:
            raise ValueError("excerpt_bytes must be >= 1")
        self.adapter_id = adapter_id
        self.wake = wake
        self.limits = limits or WalkLimits()
        self.excerpt_bytes = excerpt_bytes
        self._fail_closed_titles = fail_closed_titles
        self._no_window_is_private = no_window_is_private
        self._title_optional = title_optional
        self._markers = _Markers(
            _words(title_markers),
            _suffix(title_suffixes),
            _anywhere(attribute_markers),
            tuple(marker_attributes),
        )

    # --- AC3.4 -------------------------------------------------------------------------------

    def prepare(self, reader: AxReader, pid: int) -> None:
        """One ``AXManualAccessibility`` write for Chromium; nothing for Safari. Never raises
        for a refusal or a timeout: the frame goes on, degraded if the tree stays asleep."""
        if not self.wake:
            return
        result = reader.set_attr(reader.app(pid), WAKE_ATTRIBUTE, True)
        outcome = "timeout" if result is TIMED_OUT else "ok" if result is True else "refused"
        WAKE(log, pid=pid, adapter=self.adapter_id, outcome=outcome)

    # --- extract -----------------------------------------------------------------------------

    def extract(self, reader: AxReader, pid: int) -> Extraction:
        probe = Probe()
        win = reader.focused_window(pid)
        if win is TIMED_OUT:
            probe.timeout("window_timeout")
            return self._result(probe)
        if win is None:
            probe.note("no_window")
            # Safari (E1 3.4): a window it cannot see could be private; nothing to lose.
            return self._result(probe, private=self._no_window_is_private)
        probe.nodes_visited += 1
        title = probe.text(win, "AXTitle", optional=self._title_optional)
        if probe.timed_out:
            return self._result(probe)
        if self._private(win, title, probe):
            return self._result(probe, private=True)
        title = (sanitize_urls_in_text(title) or None) if title else None

        element = reader.focused_element(pid)
        if element is TIMED_OUT:
            probe.timeout("focus_timeout")
            return self._result(probe, title=title)
        if element is not None:
            probe.nodes_visited += 1
        web = element if element is not None and element.role == WEB_AREA else None
        if web is None:
            web = walk(win, lambda node, _: node.role == WEB_AREA, self.limits, probe)
            if probe.timed_out:
                return self._result(probe, title=title)
            if web is None:
                probe.note("no_web_area")

        if title is None and self._title_optional and web is not None:
            title = probe.text(web, "AXTitle")
            if probe.timed_out:
                return self._result(probe)
            if self._marked(title, probe):
                return self._result(probe, private=True)
            title = (sanitize_urls_in_text(title) or None) if title else None

        url = self._url(win, web, probe)
        if probe.timed_out:
            return self._result(probe, title=title, url=url)
        text, source, truncated = self._text(element, web, probe)
        return self._result(
            probe, title=title, url=url, text=text, source=source, truncated=truncated
        )

    def _result(
        self,
        probe: Probe,
        *,
        private: bool = False,
        title: str | None = None,
        url: str | None = None,
        text: str | None = None,
        source: TextSource = "none",
        truncated: bool = False,
    ) -> Extraction:
        health = health_of(text=text is not None, meta=bool(title or url), probe=probe)
        return Extraction(
            title=title,
            document=None,
            url=url,
            text=text,
            text_source=source,
            truncated=truncated,
            health=health,
            reasons=probe.reasons,
            nodes_visited=probe.nodes_visited,
            private=private,
        )

    def _marked(self, title: str | None, probe: Probe) -> bool:
        """Whether a title, the window's or a Chrome app's page's, says that it is private."""
        m = self._markers
        if title is not None and title.strip().lower() in self._fail_closed_titles:
            probe.note("private_fail_closed")  # distinct from a marker hit, for E1
            return True
        if title is not None and any(
            pattern is not None and pattern.search(title) for pattern in (m.title, m.suffix)
        ):
            probe.note("private_marker")
            return True
        return False

    def _private(self, win: AxNode, title: str | None, probe: Probe) -> bool:
        """FR-024. Called with the title in hand and nothing else read yet."""
        if self._marked(title, probe):
            return True
        m = self._markers
        for name in m.attributes:
            value = probe.attr(win, name)
            if probe.timed_out:
                probe.note("private_unknown")  # could not tell: suppress
                return True
            if isinstance(value, str) and m.attribute is not None and m.attribute.search(value):
                probe.note("private_marker")
                return True
        return False

    def _url(self, win: AxNode, web: AxNode | None, probe: Probe) -> str | None:
        raw = probe.attr(web, "AXURL") if web is not None else None
        if probe.timed_out:
            return None
        if not isinstance(raw, str):
            raw = probe.attr(win, "AXDocument")  # Safari: the window's document is the page
            if probe.timed_out or not isinstance(raw, str):
                return None
        url = display_url(raw)
        if url is None:
            probe.note("url_dropped")
        return url

    def _text(
        self, element: AxNode | None, web: AxNode | None, probe: Probe
    ) -> tuple[str | None, TextSource, bool]:
        if element is not None and is_secure(element):
            probe.note("secure_field")
            return None, "none", False
        sources = [n for n in (element, web) if n is not None]
        if len(sources) == 2 and sources[0] is sources[1]:
            sources.pop()
        for node in sources:
            selected = probe.text(node, "AXSelectedText")
            if probe.timed_out:
                return None, "none", False
            if selected is not None:
                clipped, truncated = clip_text(selected, self.limits.max_text_chars, probe)
                if clipped is None:
                    return None, "none", False
                # Cmd-L selects the whole URL in the address field: reduce it like the URL.
                return sanitize_urls_in_text(clipped), "selected_text", truncated
        if web is None:
            return None, "none", False
        excerpt, truncated = self._excerpt(web, probe)
        if excerpt is None:
            return None, "none", False
        return excerpt, "web_excerpt", truncated

    # --- the excerpt (AC3.2) -----------------------------------------------------------------

    def _excerpt(self, web: AxNode, probe: Probe) -> tuple[str | None, bool]:
        collected = self._collect(web, probe, skip_menus=True)
        if collected.menus and not probe.timed_out and not collected.has_text():
            collected = self._collect(web, probe, skip_menus=False)  # menus are all it has
        text = "".join(collected.pieces)
        truncated = not collected.complete
        raw = text.encode("utf-8")
        if len(raw) > self.excerpt_bytes:
            text = raw[: self.excerpt_bytes].decode("utf-8", "ignore")
            truncated = True
        if truncated and text and not text[-1].isspace():
            # The end cut through a word, which may be a token's head: drop it.
            cut = max(text.rfind(c) for c in " \t\n\r\f\v")
            if cut < 0:
                probe.note("text_unbounded")
                return None, False
            text = text[:cut]
        text = sanitize_urls_in_text(_before_key(text, probe)).strip()
        if truncated:
            probe.note("text_clipped")
        return (text or None), truncated and bool(text)

    def _collect(self, web: AxNode, probe: Probe, *, skip_menus: bool) -> _Excerpt:
        """Depth-first, in document order, without recursion. Every cap ends the walk at the
        point where the skipped nodes would have come, so what is kept is a prefix (of the
        page without its menus, with ``skip_menus``: a long one can use up every cap)."""
        lim = self.limits
        out = _Excerpt()
        stop = object()  # pushed where a fan-out cap cut children off
        stack: list[tuple[object, int]] = [(web, 0)]
        visited = 0
        first = True
        while stack:
            item, depth = stack.pop()
            if item is stop:
                probe.limit("fanout_limit")
                out.complete = False
                return out
            node: AxNode = item  # type: ignore[assignment]
            if not first:
                if visited >= lim.max_nodes:
                    probe.limit("node_budget")
                    out.complete = False
                    return out
                visited += 1
                probe.nodes_visited += 1
                if is_secure(node) or node.role in FIELD_ROLES:
                    out.gap()
                    continue
                if skip_menus and node.subrole == NAVIGATION:
                    out.menus = True
                    out.gap()
                    continue
                if node.role == STATIC_TEXT:
                    value = probe.attr(node, "AXValue")
                    if probe.timed_out:
                        out.complete = False
                        return out
                    if isinstance(value, str) and value:
                        need = self.excerpt_bytes - out.size
                        out.add(value[: need + 1])
                        if out.size > self.excerpt_bytes:
                            out.complete = False
                            return out
                    continue
            first = False
            if depth >= lim.max_depth:
                probe.limit("depth_limit")
                out.complete = False
                return out
            kids = node.children(lim.max_children + 1)
            if kids is TIMED_OUT:
                probe.timeout("children_timeout")
                out.complete = False
                return out
            taken = list(islice(kids, lim.max_children + 1))
            if len(taken) > lim.max_children:
                stack.append((stop, depth + 1))
                taken = taken[: lim.max_children]
            stack.extend((kid, depth + 1) for kid in reversed(taken))
        return out


def _before_key(text: str, probe: Probe) -> str:
    """Cut the excerpt before the first private-key marker, whitespace ignored, since markup
    can split a marker over nodes and lines (K3 round 2 in page form). An END marker first
    means the body came before it: everything up to it goes and the scan goes on."""
    while True:
        kept = [i for i, ch in enumerate(text) if not ch.isspace()]
        compact = "".join(text[i] for i in kept)
        m = _KEY_MARKER.search(compact)
        if m is None:
            return text
        probe.note("private_key_cut")
        if m.group(0).startswith("BEGIN"):
            return text[: kept[m.start()]].rstrip().rstrip("-")
        end = kept[m.end() - 1] + 1
        while end < len(text) and text[end] == "-":
            end += 1
        text = text[end:]


def chromium_adapter(**kw: object) -> BrowserAdapter:
    """Chrome and other Chromium browsers (overrides to ``browser``): wakes the tree."""
    return BrowserAdapter("browser", wake=True, **kw)  # type: ignore[arg-type]


def chrome_app_adapter(**kw: object) -> BrowserAdapter:
    """Sites installed as Chrome apps: Chrome's adapter, except that the window may refuse its
    title, as these windows do (-25200). Then there is no title to check for a private window,
    which the owner accepted (2026-12-30), and the page's own title is used.

    The id stays ``browser``, because the crop and gate rules for browsers go by it. The version
    tells a memo made under this looser rule from Chrome's."""
    adapter = chromium_adapter(title_optional=True, **kw)
    adapter.version = f"{BrowserAdapter.version}-app"
    return adapter


def safari_adapter(**kw: object) -> BrowserAdapter:
    """Safari (WebKit): no wake; its private windows' title marker is "Private Browsing"."""
    kw.setdefault("title_markers", SAFARI_TITLE_MARKERS)
    kw.setdefault("title_suffixes", ())
    kw.setdefault("fail_closed_titles", SAFARI_FAIL_CLOSED_TITLES)
    kw.setdefault("no_window_is_private", True)
    return BrowserAdapter("safari", wake=False, **kw)  # type: ignore[arg-type]
