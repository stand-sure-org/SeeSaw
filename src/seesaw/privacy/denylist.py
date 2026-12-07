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
