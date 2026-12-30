"""Bundle id -> adapter, with a fallback (FR-004, DESIGN 4). An ``AdapterResolver``.

Built-in routes come from the adapters (K3 terminals, K4 browsers); ``overrides``
come from owner config and map a bundle id to an adapter id, which lets a new Chromium
browser use the browser adapter, or opt a bundle out to the fallback. Overrides win.
Lookups are case-insensitive, like the denylist. Bad configuration fails at build time.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from types import MappingProxyType

from seesaw.capture.adapters.browser import (
    CHROMIUM_BUNDLE_IDS,
    CHROMIUM_TITLE_MARKERS,
    SAFARI_BUNDLE_IDS,
    SAFARI_TITLE_MARKERS,
    chrome_app_adapter,
    chromium_adapter,
    is_chrome_app,
    safari_adapter,
)
from seesaw.capture.adapters.generic import GenericAdapter
from seesaw.capture.adapters.terminal import TERMINAL_BUNDLE_IDS, TerminalAdapter
from seesaw.capture.ports import AppAdapter
from seesaw.log import EVENTS

log = logging.getLogger(__name__)

REGISTERED = EVENTS.define(
    4006,
    "capture_adapters_registered",
    logging.INFO,
    "{routes} bundle ids routed ({overrides} from config); fallback {fallback}",
)


def _key(bundle_id: str) -> str:
    return bundle_id.strip().casefold()


class AdapterRegistry:
    def __init__(
        self,
        fallback: AppAdapter,
        *,
        routes: Mapping[str, AppAdapter] | None = None,
        overrides: Mapping[str, str] | None = None,
        extra: Sequence[AppAdapter] = (),
        chrome_app: AppAdapter | None = None,
    ) -> None:
        """``extra`` adapters have no default route; overrides may name them. A routed or extra
        adapter may share the fallback's id (the explicitly routed ``generic``, which skips the
        unknown-browser guard, PR #24); an override naming that id then gets it, not the
        fallback, so only unrouted apps meet the guard. ``chrome_app`` takes every site installed
        as a Chrome app; their ids aren't known in advance."""
        self._fallback = fallback
        self._chrome_app = chrome_app
        by_id: dict[str, AppAdapter] = {}
        for adapter in extra:
            if by_id.setdefault(adapter.adapter_id, adapter) is not adapter:
                raise ValueError(f"adapter id {adapter.adapter_id!r} used by two adapters")
        table: dict[str, AppAdapter] = {}
        for bundle_id, adapter in (routes or {}).items():
            known = by_id.setdefault(adapter.adapter_id, adapter)
            if known is not adapter:
                raise ValueError(f"adapter id {adapter.adapter_id!r} used by two adapters")
            key = _key(bundle_id)
            if not key:
                raise ValueError("empty bundle id in adapter routes")
            if key in table:
                raise ValueError(f"duplicate bundle id {bundle_id!r} in adapter routes")
            table[key] = adapter
        by_id.setdefault(fallback.adapter_id, fallback)
        seen: set[str] = set()
        for bundle_id, adapter_id in (overrides or {}).items():
            key = _key(bundle_id)
            if not key:
                raise ValueError("empty bundle id in adapter overrides")
            if key in seen:
                raise ValueError(f"duplicate bundle id {bundle_id!r} in adapter overrides")
            seen.add(key)
            if adapter_id not in by_id:
                raise ValueError(f"override for {bundle_id!r} names unknown adapter {adapter_id!r}")
            table[key] = by_id[adapter_id]
        self._table = table
        REGISTERED(
            log,
            routes=len(table),
            overrides=len(seen),
            fallback=fallback.adapter_id,
        )

    def __call__(self, bundle_id: str) -> AppAdapter:
        adapter = self._table.get(_key(bundle_id))
        if adapter is None and is_chrome_app(bundle_id):
            adapter = self._chrome_app or self._table.get(_key("com.google.Chrome"))
        return adapter or self._fallback

    @property
    def routes(self) -> Mapping[str, str]:
        """Casefolded bundle id -> adapter id (for ``seesaw doctor``), read-only."""
        return MappingProxyType({k: a.adapter_id for k, a in self._table.items()})


ADAPTER_IDS: frozenset[str] = frozenset({"terminal", "browser", "safari", "generic", "generic-web"})
"""Every id ``default_registry`` can hand out: what an owner override may name (K9a config
checks it at load, so the registry's own ``ValueError`` never reaches the CLI)."""

BROWSER_ADAPTER_IDS: frozenset[str] = frozenset({"browser", "safari"})
"""The adapters with a private-window check (FR-024)."""

WEB_IDE_BUNDLE_IDS = (
    "com.microsoft.VSCode",  # not verified on a local install (DESIGN 4)
    "com.google.antigravity-ide",
    "abnerworks.Typora",  # K9a: verified from /Applications/Typora.app's Info.plist
)
"""Electron editors routed to ``generic-web``: they show web areas but have no private
windows (owner decision, PR #24)."""

NATIVE_IDE_BUNDLE_IDS = (
    "com.jetbrains.rider",
    "com.jetbrains.goland",
    "com.jetbrains.pycharm",
    "com.jetbrains.pycharm.ce",  # not verified on a local install
    "com.jetbrains.intellij",  # not verified on a local install
    "com.jetbrains.intellij.ce",  # not verified on a local install
    "com.jetbrains.WebStorm",
    "com.jetbrains.CLion",  # not verified on a local install
    "com.jetbrains.datagrip",
    "com.jetbrains.rustrover",
    "com.jetbrains.dataspell",
    "com.apple.dt.Xcode",  # E1 P3: verified from /Applications/Xcode.app's Info.plist
)
"""Native IDEs (JetBrains, Xcode) routed to ``generic`` without the unknown-browser guard:
not browsers, and their AX trees are too large for the window scan to cover (owner decision;
Xcode added after E1 found a frame with a web view dropped as ``unsupported_browser``)."""


def default_registry(
    overrides: Mapping[str, str] | None = None,
    *,
    browser_title_markers: Sequence[str] = (),
) -> AdapterRegistry:
    """The registry capture runs with: the terminals (K3) share one ``TerminalAdapter``; Chrome,
    Edge, Brave and Vivaldi get the Chromium browser adapter (id ``browser``, which a config
    override can give to another Chromium browser) and Safari its own (id ``safari``, no
    wake) (K4). Electron editors get ``generic-web`` and native IDEs an explicitly routed
    ``generic`` (PR #24); every other app falls back to ``generic`` with the unknown-browser
    guard.

    ``browser_title_markers`` (owner config, K9a) are extra private-window title words for
    both browser adapters. Add-only: they are appended to the built-in markers, never in
    place of them. A blank marker would match every title and is refused."""
    extra = tuple(m.strip() for m in browser_title_markers)
    if any(not m for m in extra):
        raise ValueError("blank browser title marker")
    terminal = TerminalAdapter()
    generic_web = GenericAdapter(adapter_id="generic-web", allow_web_area=True)
    routes: dict[str, AppAdapter] = dict.fromkeys(TERMINAL_BUNDLE_IDS, terminal)
    chromium_markers = (*CHROMIUM_TITLE_MARKERS, *extra)
    chromium = chromium_adapter(title_markers=chromium_markers)
    safari = safari_adapter(title_markers=(*SAFARI_TITLE_MARKERS, *extra))
    routes.update(dict.fromkeys(CHROMIUM_BUNDLE_IDS, chromium))
    routes.update(dict.fromkeys(SAFARI_BUNDLE_IDS, safari))
    routes.update(dict.fromkeys(WEB_IDE_BUNDLE_IDS, generic_web))
    routes.update(dict.fromkeys(NATIVE_IDE_BUNDLE_IDS, GenericAdapter(allow_web_area=True)))
    return AdapterRegistry(
        GenericAdapter(),
        routes=routes,
        overrides=overrides,
        chrome_app=chrome_app_adapter(title_markers=chromium_markers),
    )
