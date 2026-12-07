"""Scrubber rules added after the external review of 2026-12-07 (DESIGN 5.1, v1.27).

Every secret-shaped value is built from fragments at runtime (see ``planted.py``).
"""

from __future__ import annotations

import string

import pytest
from planted import ALNUM, _mixed, _rand, seeded

from seesaw.privacy.scrubber import GitleaksScrubber

SCRUBBER = GitleaksScrubber()
HEX = string.hexdigits[:16]


def value(seed: int = 11, n: int = 14) -> str:
    return _mixed(seeded(seed), n)


def hex_value(seed: int = 12, n: int = 32) -> str:
    return _rand(seeded(seed), HEX, n)


def assert_gone(text: str, *secrets: str) -> str:
    out, counts = SCRUBBER.scrub(text)
    for secret in secrets:
        assert secret not in out, (text, out)
        # no 6-char window of it either (a partial redaction is a leak)
        assert not any(secret[i : i + 6] in out for i in range(len(secret) - 5)), out
    assert counts
    again, recount = SCRUBBER.scrub(out)
    assert (again, recount) == (out, {}), "re-scrub must be a no-op"
    return out


# --- 1a: CLI secret flags ----------------------------------------------------------------------

FLAGS = [
    "--pass" + "word",
    "--pass" + "wd",
    "--to" + "ken",
    "--sec" + "ret",
    "--api" + "-key",
    "--api" + "key",
    "--api" + "_key",
    "--access" + "-token",
    "--client" + "-secret",
    "--pass" + "phrase",
    "--db-pass" + "word",
]


@pytest.mark.parametrize("flag", FLAGS)
def test_space_separated_secret_flag_value_is_redacted(flag: str) -> None:
    secret = value()
    out = assert_gone(f"mysql {flag} {secret} -h db.internal", secret)
    assert out.startswith(f"mysql {flag} ")
    assert out.endswith(" -h db.internal")


@pytest.mark.parametrize("flag", FLAGS)
def test_equals_secret_flag_value_is_redacted(flag: str) -> None:
    secret = value(13)
    assert_gone(f"tool {flag}={secret} --verbose", secret)


@pytest.mark.parametrize("quote", ['"', "'"])
def test_quoted_flag_value_with_spaces_is_redacted_whole(quote: str) -> None:
    words = [value(21, 8), value(22, 8)]
    assert_gone("tool --pass" + f"word {quote}{' '.join(words)}{quote} -v", *words)


def test_flag_followed_by_another_flag_is_not_a_value() -> None:
    text = "gh auth login --with-to" + "ken --hostname example.com"
    assert SCRUBBER.scrub(text) == (text, {})
    text = "tool --to" + "ken --verbose"
    assert SCRUBBER.scrub(text) == (text, {})


@pytest.mark.parametrize(
    "text",
    [
        "tool --to" + "ken-file ./creds.txt",  # a file path flag, not the value
        "my password manager is great",
        "the secret ingredient",
        "a token of appreciation",
        "ls -p /usr/local/bin",  # -p is not treated as a password flag (decision)
        "grep -p pattern file.txt",
    ],
)
def test_flag_like_prose_is_kept(text: str) -> None:
    assert SCRUBBER.scrub(text) == (text, {})


# --- 1b: Cookie headers and session ids -----------------------------------------------------------


@pytest.mark.parametrize("header", ["Coo" + "kie", "coo" + "kie", "Set-Coo" + "kie"])
def test_cookie_header_values_are_redacted(header: str) -> None:
    a, b = hex_value(), value(14, 10)
    out = assert_gone(f"{header}: sessid={a}; csrf={b}; Path=/; HttpOnly\nnext line", a, b)
    assert out.startswith(f"{header}: [REDACTED:")
    assert out.endswith("\nnext line")


def test_cookie_header_in_curl_and_json() -> None:
    a = hex_value(15)
    assert_gone("curl -H 'Coo" + f"kie: sid={a}' https://example.com/", a)
    assert_gone('{"coo' + f'kie": "sid={a}"}}', a)


@pytest.mark.parametrize(
    "key", ["session_id", "sessionid", "session-id", "SESSIONID", "sid", "PHPSESS" + "ID", "sessid"]
)
@pytest.mark.parametrize("sep", ["=", ": ", '": "'])
def test_session_id_assignments_are_redacted(key: str, sep: str) -> None:
    a = hex_value(16)
    assert_gone(f'"{key}{sep}{a}"', a)
    b = _rand(seeded(17), ALNUM + "+/", 22) + "=="
    assert_gone(f"{key}{sep}{b}", b)


@pytest.mark.parametrize(
    "text",
    [
        "sid: 12",
        "inside=0123456789abcdef0123",
        "consider=deadbeefdeadbeef",
        "session_id=42",
        "Cookie Monster eats cookies",
        "cookie: none set",
    ],
)
def test_session_and_cookie_negatives_are_kept(text: str) -> None:
    assert SCRUBBER.scrub(text) == (text, {})


# --- 1c: passphrase and pin ------------------------------------------------------------------


@pytest.mark.parametrize("key", ["pass" + "phrase", "pass_" + "phrase", "SSH_PASS" + "PHRASE"])
def test_passphrase_assignments_are_redacted(key: str) -> None:
    secret = value(18)
    assert_gone(f"{key}={secret}", secret)
    assert_gone(f'{key}: "{secret}"', secret)


@pytest.mark.parametrize("key", ["pin", "PIN", "pin_code", "pincode", "pin-code"])
def test_pin_assignments_are_redacted(key: str) -> None:
    digits = "48" + "29" + "13"
    assert_gone(f"{key}={digits}", digits)
    assert_gone(f"{key}: {digits}", digits)


@pytest.mark.parametrize(
    "text",
    [
        "spinning=482913",
        "mapping: 482913",
        "typing: 1234",
        "opinion=5678",
        "pin: none",
        "pin=1.2.3",
        "pinned=123456",
        "requests==2.31.0 pin==1.0",
    ],
)
def test_pin_negatives_are_kept(text: str) -> None:
    assert SCRUBBER.scrub(text) == (text, {})


# --- 1d: bare base64 with "/" -----------------------------------------------------------------


def aws_shaped(seed: int) -> str:
    s = _mixed(seeded(seed), 38)
    return s[:7] + "/" + s[7:30] + "+" + s[30:]


def padded(seed: int, n: int = 40) -> str:
    s = _mixed(seeded(seed), n)
    return s[:5] + "/" + s[5:] + "="


@pytest.mark.parametrize("seed", range(40))
def test_aws_secret_shaped_base64_is_redacted_whole(seed: int) -> None:
    secret = aws_shaped(seed)
    assert len(secret) == 40
    assert_gone(f"key {secret} end", secret)


@pytest.mark.parametrize("seed", range(40))
def test_padded_base64_is_redacted_whole(seed: int) -> None:
    secret = padded(seed)
    assert_gone(f"blob: {secret} end", secret)


def test_slash_heavy_base64_is_redacted_whole() -> None:
    # A secret that happens to start with "/" and has several slashes.
    s = _mixed(seeded(30), 36)
    secret = "/" + s[:9] + "/" + s[9:20] + "/" + s[20:] + "+"
    assert len(secret) == 40
    assert_gone(f"x {secret} y", secret)


@pytest.mark.parametrize(
    "text",
    [
        "/usr/local/bin/python3.13 -m seesaw",
        "/opt/homebrew/Cellar/python@3.13/3.13.1/Frameworks",
        "/Volumes/Repos/SeeSaw/src/seesaw/privacy/scrubber.py",
        "/Users/someone/Library/Application Support/SeeSaw/Logs",
        "src/seesaw/capture/adapters/browser.py:120",
        # 40 chars, upper, lower and digits, no dots: path-shaped, low entropy
        "/Users/Alice2/Repos/SeeSaw/Src/Capture42",
        "Volumes/Repos/SeeSaw/Tests/Privacy/Case1",
        "github.com/stand-sure-org/SeeSaw/pull/23/files",
        "image/png;base64,iVBOR",
        "and/or this/that either/or",
    ],
)
def test_paths_are_not_mangled(text: str) -> None:
    out, _ = SCRUBBER.scrub(text)
    assert "seesaw-base64" not in out, out


def test_forty_char_paths_with_mixed_classes_are_kept() -> None:
    for path in (
        "/Users/Alice2/Repos/SeeSaw/Src/Capture42",  # 6 slashes
        "Volumes/Repos/SeeSaw/Tests/Privacy/Case1",  # 5 slashes
        "/Users/Alice2/Development/SeeSawCapture7",  # 4 slashes, entropy 4.17
        "Documents/Projects2026/OnItPlanningNotes",  # 2 slashes, entropy 4.28
    ):
        assert len(path) == 40
        assert SCRUBBER.scrub(path) == (path, {})


def test_padded_base64_needs_mixed_case_and_entropy() -> None:
    for text in (
        "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa==",
        "abcd/abcd/abcd/abcd/abcd/abcd/abcd/ab==",
    ):
        assert SCRUBBER.scrub(text) == (text, {})
    low = "Aa1+" * 9 + "=="  # mixed classes, few slashes, entropy 2.0
    assert SCRUBBER.scrub(low) == (low, {})


def test_glued_flags_each_lose_their_value() -> None:
    a, b = value(31), value(32)
    assert_gone("x --pass" + f"word {a}=--pass" + f"word {b} y", a, b)


def test_flag_in_a_url_path_loses_its_value() -> None:
    secret = value(33)
    assert_gone("https://example.test/run/--to" + f"ken%20{secret}/x", secret)


@pytest.mark.parametrize("seed", range(30))
@pytest.mark.parametrize("where", ["{k}/rest/of/path", "some/path/{k}", "a/{k}/b", "{k}/{k2}"])
def test_base64_glued_by_slashes_is_redacted_whole(seed: int, where: str) -> None:
    """The run is only a candidate: 40-char windows on "/" boundaries are checked one by one."""
    key, key2 = aws_shaped(seed), aws_shaped(seed + 100)
    assert_gone("x " + where.format(k=key, k2=key2) + " y", key, *([key2] if "k2" in where else []))


def test_padded_base64_file_name_keeps_its_directory() -> None:
    name = padded(41)
    out, _ = SCRUBBER.scrub(f"/opt/data/chunks/{name}")
    assert out == "/opt/data/chunks/[REDACTED:seesaw-base64-secret]"


@pytest.mark.parametrize(
    "path",
    [
        # 40-char windows on "/" boundaries, found on a real disk, that are not secrets
        "/opt/homebrew/Cellar/llvm/23.1.7/include/llvm/Support/UnicodeCharRanges.h",
        "/opt/homebrew/lib/node_modules/es-abstract/2018/EnumerableOwnPropertyNames.js",
        "/opt/homebrew/Cellar/libx11/1.8.14/share/man/man3/XkbGetKeyVirtualModMap.3",
        "/opt/homebrew/var/minio/thanos/01JSSQQPG4Y063KV6XAB90JXHR/chunks/000001",
        "/opt/homebrew/Cellar/cmake/4.5.1/share/cmake/Modules/CMakeFindEclipseCDT4.cmake",
        "/opt/homebrew/lib/node_modules/@pnp/cli-microsoft365/dist/auth/MsalNetworkClient.js",
    ],
)
def test_real_paths_with_base64_shaped_windows_are_kept(path: str) -> None:
    out, _ = SCRUBBER.scrub(path)
    assert "seesaw-base64" not in out, out
