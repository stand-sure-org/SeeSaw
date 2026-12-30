"""FR-022 / AC5.3: the bundle-id denylist and its safe built-in default."""

from __future__ import annotations

import pytest

from seesaw.privacy.denylist import DEFAULT_BUNDLE_IDS, Denylist


def test_default_covers_password_managers_and_login_window() -> None:
    d = Denylist.default()
    for bundle_id in (
        "com.apple.keychainaccess",
        "com.apple.Passwords",
        "com.1password.1password",
        "com.agilebits.onepassword7",
        "com.bitwarden.desktop",
        "com.apple.loginwindow",
        "com.apple.ScreenSaver.Engine",
    ):
        assert bundle_id in d
    assert "com.mitchellh.ghostty" not in d
    assert d.bundle_ids == DEFAULT_BUNDLE_IDS


def test_extra_ids_add_to_the_default_never_replace_it() -> None:
    d = Denylist.default().with_extra(["com.example.vault", "  "])
    assert "com.example.vault" in d
    assert "com.apple.keychainaccess" in d
    assert "" not in d.bundle_ids


def test_match_is_exact_but_case_insensitive() -> None:
    d = Denylist.default()
    assert "com.apple.keychainaccess.helper" not in d
    # CFBundleIdentifier comparison is case-insensitive in LaunchServices; be safe and match both.
    assert "COM.APPLE.KEYCHAINACCESS" in d


def test_empty_or_none_bundle_id_is_denied() -> None:
    """An app without a bundle id can't be checked against the list: fail closed."""
    d = Denylist.default()
    assert "" in d
    assert None in d


@pytest.mark.parametrize("bad", [123, b"bytes"])
def test_non_string_is_denied(bad: object) -> None:
    assert bad in Denylist.default()


def test_lookup_uses_a_precomputed_casefolded_set() -> None:
    d = Denylist.default().with_extra(["Com.Example.Vault"])
    assert d.folded == frozenset(b.casefold() for b in d.bundle_ids)
    assert "com.example.vault" in d


# --- external review 2026-12-07 ------------------------------------------------------------------

AUTH_PROMPTS = (
    "com.apple.SecurityAgent",
    "com.apple.CoreAuthenticationUI",
    "com.apple.LocalAuthentication.UIAgent",
    "org.keepassxc.keepassxc",
)
UNSUPPORTED_BROWSERS = (
    "org.mozilla.firefox",
    "org.mozilla.firefoxdeveloperedition",
    "org.mozilla.nightly",
    "app.zen-browser.zen",
    "com.kagi.kagimacOS",
    "company.thebrowser.Browser",
    # PR #24 review round 1: Firefox-engine, WebKit and Chromium browsers with no known
    # private-window marker.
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
)


@pytest.mark.parametrize("bundle_id", AUTH_PROMPTS)
def test_default_covers_system_auth_prompts_and_keepassxc(bundle_id: str) -> None:
    assert bundle_id in Denylist.default()


def test_chromes_own_password_manager_app_is_denied() -> None:
    """Chrome apps are captured as Chrome, so this one needs its own entry."""
    bundle_id = "com.google.Chrome.app.kajebgjangihfbkjfejcanhanjmmbcfd"
    assert bundle_id in Denylist.default()
    assert bundle_id.lower() in Denylist.default()


@pytest.mark.parametrize("bundle_id", UNSUPPORTED_BROWSERS)
def test_browsers_without_an_adapter_are_denied_by_default(bundle_id: str) -> None:
    """No adapter means no private-window check: fail closed rather than fall to generic."""
    assert bundle_id in Denylist.default()
    assert bundle_id.upper() in Denylist.default()


def test_supported_browsers_are_not_denied() -> None:
    from seesaw.capture.adapters.browser import CHROMIUM_BUNDLE_IDS, SAFARI_BUNDLE_IDS

    for bundle_id in (*CHROMIUM_BUNDLE_IDS, *SAFARI_BUNDLE_IDS):
        assert bundle_id not in Denylist.default()
