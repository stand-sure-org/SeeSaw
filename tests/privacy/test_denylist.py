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
