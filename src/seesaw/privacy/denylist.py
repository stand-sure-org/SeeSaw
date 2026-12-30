"""Bundle-id denylist (DESIGN 5 stage 2, FR-022, AC5.3).

A denylisted app produces nothing: no observer, no AX reads, not even a title. The owner's
file can only add to the built-in default, never remove from it. Matching is exact on the
whole bundle id but case-insensitive (LaunchServices compares bundle ids that way), and an
app with no usable bundle id is treated as denylisted (fail closed).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

DEFAULT_BUNDLE_IDS: frozenset[str] = frozenset(
    {
        "com.apple.keychainaccess",
        "com.apple.Passwords",
        "com.1password.1password",
        "com.agilebits.onepassword7",
        "com.bitwarden.desktop",
        "com.apple.loginwindow",
        "com.apple.ScreenSaver.Engine",
        # System authentication prompts and another password manager (external review
        # 2026-12-07).
        "com.apple.SecurityAgent",
        "com.apple.CoreAuthenticationUI",
        "com.apple.LocalAuthentication.UIAgent",
        "org.keepassxc.keepassxc",
        # Google Password Manager installed as an app: other Chrome apps are captured as Chrome.
        "com.google.Chrome.app.kajebgjangihfbkjfejcanhanjmmbcfd",
        # Browsers with no adapter, so no private-window check: denied rather than left to
        # the generic adapter (fail closed). Lifting one needs a code change: the owner's
        # file can only add (DESIGN 4, "Browser adapter as built").
        "org.mozilla.firefox",
        "org.mozilla.firefoxdeveloperedition",
        "org.mozilla.nightly",
        "app.zen-browser.zen",
        "com.kagi.kagimacOS",
        "company.thebrowser.Browser",
        # PR #24 review round 1. Firefox engine (Tor Browser: every window is private),
        # WebKit without Safari's marker (DuckDuckGo), and Chromium browsers whose private
        # windows have no known marker (Opera, Sidekick, Dia). Ids not checked against an
        # installed Info.plist (Dia's was); alternates listed where builds differ. The
        # generic adapter's web-area guard backs this list up (DESIGN 4).
        "org.torproject.torbrowser",
        "net.mullvad.mullvadbrowser",
        "io.gitlab.librewolf-community.librewolf",
        "org.mozilla.librewolf",
        "net.waterfox.waterfox",
        "org.waterfoxproject.waterfox",
        "one.ablaze.floorp",
        "com.duckduckgo.macos.browser",
        "com.operasoftware.Opera",
        "com.operasoftware.OperaGX",
        "com.operasoftware.OperaNext",
        "com.operasoftware.OperaDeveloper",
        "com.pushplaylabs.sidekick",
        "company.thebrowser.dia",
    }
)


@dataclass(frozen=True, slots=True)
class Denylist:
    bundle_ids: frozenset[str]
    folded: frozenset[str] = field(init=False, repr=False, compare=False)
    """Casefolded ids, computed once: lookups run per drained signal on the worker."""

    def __post_init__(self) -> None:
        object.__setattr__(self, "folded", frozenset(b.casefold() for b in self.bundle_ids))

    @classmethod
    def default(cls) -> Denylist:
        return cls(DEFAULT_BUNDLE_IDS)

    def with_extra(self, bundle_ids: Iterable[str]) -> Denylist:
        extra = {b.strip() for b in bundle_ids if b.strip()}
        return Denylist(self.bundle_ids | extra)

    def __contains__(self, bundle_id: object) -> bool:
        if not isinstance(bundle_id, str) or not bundle_id.strip():
            return True
        return bundle_id.strip().casefold() in self.folded
