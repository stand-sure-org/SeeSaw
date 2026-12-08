"""K4: ``display_url`` and ``sanitize_urls_in_text`` (AC3.1, DESIGN 5 "Browser adapter as built").

A browser URL is reduced to what says which page it is, and nothing that can carry a token:
userinfo, query values, fragments, ``;params``, encoded or opaque path tokens, ``data:`` bodies
and the rest of unknown schemes all go. Every planted value is built from fragments at runtime
(``planted.py``); the repo is public and scanned.
"""

from __future__ import annotations

from urllib.parse import quote

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from planted import PLANTERS, github_pat, high_entropy, jwt, secret_part, seeded

from seesaw.privacy.url import (
    MAX_URL_INPUT,
    TOKEN_SEGMENT,
    display_url,
    sanitize_url,
    sanitize_urls_in_text,
)


def encode_all(value: str) -> str:
    """Percent-encode every character, unreserved ones too (a hostile but valid URL)."""
    return "".join(f"%{b:02X}" for b in value.encode())


# --- the shape that is kept ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://Example.COM/a/b", "https://example.com/a/b"),
        ("https://example.com", "https://example.com"),
        ("https://example.com:8443/x", "https://example.com:8443/x"),
        ("http://[::1]:8080/x", "http://[::1]:8080/x"),
        ("https://example.com/search?q=hello&page=2", "https://example.com/search?q=&page="),
        ("https://example.com/p?q=1#section-2", "https://example.com/p?q="),
        ("https://example.com/p?&&=x&q", "https://example.com/p"),
        ("https://example.com/My%20Notes/caf%C3%A9", "https://example.com/My%20Notes/café"),
        ("https://example.com/app;jsessionid=XYZ/page;v=1", "https://example.com/app/page"),
        ("https://example.com/a%3Fsession%3Dabc/b", "https://example.com/a"),
        ("https://example.com/a%23frag/b", "https://example.com/a"),
        ("file:///Users/me/notes.txt?x=1#y", "file:///Users/me/notes.txt?x="),
        ("FILE:///tmp/a.txt", "file:///tmp/a.txt"),
        ("chrome://settings/passwords", "chrome://settings/passwords"),
        ("about:blank", "about:blank"),
        ("about:blank#x", "about:blank"),
        ("  https://example.com/x \n", "https://example.com/x"),
        ("https://exa\tmple.com/x", "https://example.com/x"),
        (
            "https://github.com/o/r/blob/main/src/app.py",
            "https://github.com/o/r/blob/main/src/app.py",
        ),
        (
            "https://blog.example/2024/my-long-post-title-2024-edition",
            "https://blog.example/2024/my-long-post-title-2024-edition",
        ),
        (
            "https://example.com/items/123456789012345678901234",
            "https://example.com/items/123456789012345678901234",
        ),
    ],
)
def test_kept_shape(url: str, expected: str) -> None:
    assert display_url(url) == expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("data:text/html;base64,PGgxPmhpPC9oMT4=", "data:text/html"),
        ("DATA:Text/Plain,hello", "data:text/plain"),
        ("data:,hello", "data:"),
        ("data:text/html", "data:text/html"),
        ("javascript:alert(document.cookie)", "javascript:"),
        (
            "blob:https://example.com/550e8400-e29b-41d4-a716-446655440000",
            "blob:https://example.com",
        ),
        ("blob:null/abc", "blob:"),
        ("view-source:https://example.com/x?t=1#f", "view-source:https://example.com/x?t="),
        ("view-source:view-source:https://example.com/x", "view-source:"),
        ("ftp://example.com/f", "ftp:"),
        ("mailto:alice@example.com?subject=hi", "mailto:"),
        ("chrome-extension://abcdefghijklmnop/popup.html#x", "chrome-extension:"),
        ("about:<script>", "about:"),
        ("x-custom:anything-at-all", "x-custom:"),
    ],
)
def test_other_schemes_keep_only_what_is_safe(url: str, expected: str) -> None:
    assert display_url(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "",
        "   ",
        "example.com/x",
        "//example.com/x",
        "1http://example.com",
        "https://",
        "https://exa mple.com/x",
        "https://exa%2Emple.com/x",
        "https://host/" + "a" * MAX_URL_INPUT,
        "https://ex\x00ample.com/",
    ],
)
def test_unusable_urls_are_dropped(url: str) -> None:
    assert display_url(url) is None


def test_huge_data_url_is_reduced_without_reading_its_body() -> None:
    url = "data:image/png;base64," + "A" * (8 * MAX_URL_INPUT)
    assert display_url(url) == "data:image/png"


@pytest.mark.parametrize(
    "mediatype", ["text/" + "x" * 80, "text", "te xt/html", "text/ht<ml", "a/b/c"]
)
def test_data_mediatype_must_be_a_short_type_token(mediatype: str) -> None:
    assert display_url(f"data:{mediatype},x") == "data:"


# --- planted tokens: userinfo, query, fragment, path, encodings ------------------------------


@pytest.mark.parametrize("name", sorted(PLANTERS))
def test_no_planted_secret_survives_any_url_position(name: str) -> None:
    planted = PLANTERS[name](seeded(7))
    secret = secret_part(name, planted)
    enc = quote(planted, safe="")
    urls = [
        f"https://example.com/cb?token={enc}",
        f"https://example.com/cb#access_token={enc}",
        f"https://example.com/cb?{enc}",
        f"https://u:{enc}@example.com/",
        f"https://example.com/p;sid={enc}/x",
        f"data:text/plain,{enc}",
        f"javascript:{enc}",
        f"view-source:https://example.com/?k={enc}",
    ]
    for url in urls:
        out = display_url(url)
        for piece in (secret, enc):
            assert out is None or piece[-12:] not in out, (url, out)


@pytest.mark.parametrize(
    "token",
    [github_pat(seeded(1)), high_entropy(seeded(2)), "a1b2c3d4" * 5, "0f" * 20],
    ids=["github-pat", "high-entropy", "hex-mixed", "hex-pairs"],
)
def test_opaque_path_segments_are_replaced(token: str) -> None:
    out = display_url(f"https://example.com/reset/{token}/confirm")
    assert out == f"https://example.com/reset/{TOKEN_SEGMENT}/confirm"


def test_jwt_in_the_path_is_replaced() -> None:
    token = jwt(seeded(3))
    out = display_url(f"https://example.com/magic/{token}")
    assert out == f"https://example.com/magic/{TOKEN_SEGMENT}"


def test_percent_encoded_token_in_the_path_is_decoded_then_replaced() -> None:
    token = github_pat(seeded(4))
    for encoded in (encode_all(token), encode_all(encode_all(token))):
        out = display_url(f"https://example.com/t/{encoded}")
        assert out == f"https://example.com/t/{TOKEN_SEGMENT}"


def test_path_still_encoded_after_the_decode_rounds_is_dropped() -> None:
    nested = "g"
    for _ in range(5):
        nested = encode_all(nested)
    assert display_url(f"https://example.com/a/{nested}") == "https://example.com/"


@pytest.mark.parametrize("junk", ["%E2%80%8B", "%E2%80%AE", "%00", "%7F"])
def test_zero_width_and_control_characters_cannot_split_a_token(junk: str) -> None:
    """Junk every 8 chars would leave only short runs for the opaque rule and the scrubber."""
    token = github_pat(seeded(5))
    split = junk.join(token[i : i + 8] for i in range(0, len(token), 8))
    assert display_url(f"https://example.com/t/{split}") == f"https://example.com/t/{TOKEN_SEGMENT}"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://example.com/app%3Bjsessionid%3DXYZ/page", "https://example.com/app/page"),
        ("https://example.com/app;s=%25252525/page", "https://example.com/app/page"),
    ],
)
def test_params_are_dropped_raw_and_decoded(url: str, expected: str) -> None:
    assert display_url(url) == expected


def test_encoded_nested_url_with_userinfo_is_exposed_to_the_userinfo_rule() -> None:
    inner = quote("https://bob:" + "hunter2" + "@evil.example/x", safe="")
    out = display_url(f"https://example.com/redirect/{inner}")
    assert out is not None
    assert "hunter2" not in out


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://bob:p@ss@example.com/x", "https://example.com/x"),
        ("https://us[er:pw@example.com/x", "https://example.com/x"),
        ("https:\\\\bob:pw@example.com\\x", "https://example.com/x"),
        ("https:bob:pw@example.com/x", "https://example.com/x"),
        ("https:///bob:pw@example.com/x", "https://example.com/x"),
        ("HTTPS://BOB:PW@EXAMPLE.COM/x", "https://example.com/x"),
    ],
)
def test_userinfo_never_survives(url: str, expected: str) -> None:
    assert display_url(url) == expected


@pytest.mark.parametrize(
    "key",
    [
        "1abc",
        "a" * 33,
        "tok" + "Ab1" * 8,
        "%6" + "1" + "Ab1" * 8,
        "a b",
    ],
)
def test_query_keys_that_could_be_values_are_dropped(key: str) -> None:
    assert display_url(f"https://example.com/p?{key}=1&ok=2") == "https://example.com/p?ok="


def test_query_keys_are_bounded() -> None:
    query = "&".join(f"k{i}=v" for i in range(100))
    out = display_url(f"https://example.com/p?{query}")
    assert out is not None
    assert out.count("=") == 16


# --- properties ------------------------------------------------------------------------------

_URL_CHARS = st.sampled_from(
    [*list("aZ09-._~:/?#[]@!$&'()*+,;=% \t\\"), "%2F", "%3F", "%23", "%40", "%25", "%E2%80%8B", "é"]
)
_URLS = st.builds(
    lambda scheme, body: scheme + "".join(body),
    st.sampled_from(
        ["https://", "http:", "file://", "data:", "view-source:https://", "blob:", "x:"]
    ),
    st.lists(_URL_CHARS, max_size=60),
)


@settings(max_examples=400, deadline=None)
@given(url=_URLS)
def test_display_url_is_idempotent_and_never_raises(url: str) -> None:
    out = display_url(url)
    if out is None:
        return
    assert display_url(out) == out
    assert sanitize_url(out) == out
    assert "#" not in out
    assert not any(c.isspace() for c in out)


@settings(max_examples=200, deadline=None)
@given(seed=st.integers(0, 2**32 - 1), where=st.sampled_from(["q", "frag", "user", "param"]))
def test_planted_tokens_never_survive(seed: int, where: str) -> None:
    rng = seeded(seed)
    token = high_entropy(rng)
    url = {
        "q": f"https://example.com/p?x={token}",
        "frag": f"https://example.com/p#{token}",
        "user": f"https://{token}:x@example.com/p",
        "param": f"https://example.com/p;s={token}/q",
    }[where]
    out = display_url(url)
    assert out is not None
    assert token[4:16] not in out


# --- URLs inside titles and documents (the builder's choke point) ----------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Inbox (3) - alice@example.com - Mail", "Inbox (3) - alice@example.com - Mail"),
        ("Note: data is ready", "Note: data is ready"),
        ("C# notes / F# notes?", "C# notes / F# notes?"),
        ("/Users/me/C#/proj", "/Users/me/C#/proj"),
        ("api.example.com/v1/users?key=abc123", "api.example.com/v1/users?key="),
        (
            "Loading https://example.com/cb?code=abc#state=x ...",
            "Loading https://example.com/cb?code= ...",
        ),
        ("open (https://bob:pw@example.com/x)", "open (https://example.com/x)"),
        ("data:text/html;base64,AAAA", "data:text/html"),
        ("javascript:void(0)", "javascript:"),
        ("file:///Users/me/notes.txt", "file:///Users/me/notes.txt"),
        ("example.com/ - Chrome", "example.com/ - Chrome"),
        ("curl example.com?token=abc123", "curl example.com?token="),
        ("example.com#k=v", "example.com"),
        ("Api.Example.com?Key=1#x", "api.example.com?Key="),
        ("Did you try example.com? It works.", "Did you try example.com? It works."),
        ("Is it Node.js?", "Is it Node.js?"),
        ("e.g.? i.e.# etc.?x", "e.g.? i.e.# etc.?x"),
        ("version 1.2?beta", "version 1.2?beta"),
        ("see #3 and C#.", "see #3 and C#."),
        ("see Docs.Example.com/Guide for more", "see Docs.Example.com/Guide for more"),
        ("Docs.Example.com/Guide?x=1", "docs.example.com/Guide?x="),
    ],
)
def test_sanitize_urls_in_text(text: str, expected: str) -> None:
    assert sanitize_urls_in_text(text) == expected


def test_url_shaped_title_with_a_planted_token_loses_it() -> None:
    token = github_pat(seeded(9))
    for title in (
        f"api.example.com/v1/x?api_key={token}",
        f"https://example.com/x#{token}",
        f"https://example.com/reset/{token}",
        f"https://{token}@example.com/",
    ):
        assert token[4:16] not in sanitize_urls_in_text(title), title


@settings(max_examples=300, deadline=None)
@given(words=st.lists(_URLS | st.sampled_from(["word", "C#", "a/b?", "x.io/p?q=1"]), max_size=6))
def test_sanitize_urls_in_text_is_idempotent(words: list[str]) -> None:
    text = " ".join(words)
    once = sanitize_urls_in_text(text)
    assert sanitize_urls_in_text(once) == once


@pytest.mark.parametrize(
    "hostile",
    [
        "a." * 40_000,
        "a.a/" * 20_000,
        "https://" * 10_000,
        "data:" * 20_000,
        "%25" * 30_000,
        "[" + ":" * 60_000 + "/",
        "[" + "0:" * 30_000 + "/x",
        "u:" + "@" * 30_000 + "[" + ":" * 30_000 + "/",
    ],
    ids=["dots", "dotted-paths", "schemes", "data", "encoded", "ipv6", "ipv6-hex", "userinfo"],
)
def test_hostile_titles_and_urls_stay_linear(hostile: str) -> None:
    """Word by word with anchored matches: no quadratic backtracking on a 64 KiB title."""
    import time

    start = time.perf_counter()
    sanitize_urls_in_text(hostile)
    display_url("https://example.com/" + hostile[:60_000])
    assert time.perf_counter() - start < 1.0


def test_scheme_less_host_with_query_or_fragment_and_no_slash_loses_the_token() -> None:
    token = github_pat(seeded(51))
    for word in (f"example.com?token={token}", f"example.com#access_token={token}"):
        out = sanitize_urls_in_text(f"curl {word} | jq")
        assert token[4:16] not in out, out
        assert out.startswith("curl example.com")


# --- external review 2026-12-07: scheme-less local hosts, userinfo, opaque schemes in text ------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("localhost:8080/cb?code=abc123#frag", "localhost:8080/cb?code="),
        ("open localhost/x?state=s#t now", "open localhost/x?state= now"),
        ("localhost:3000?token=abc", "localhost:3000?token="),
        ("127.0.0.1:5000/login?token=xyz", "127.0.0.1:5000/login?token="),
        ("(192.168.1.20/admin?pw=1)", "(192.168.1.20/admin?pw=)"),
        ("[::1]:8080/a?b=c#d", "[::1]:8080/a?b="),
        ("at [fe80::1%25en0]/x?y=z now", "at  now"),  # zone id: display_url fails closed
        ("bob:hunter2@example.com/path?x=1", "example.com/path?x="),
        ("ci:pw@localhost:8080/", "localhost:8080/"),
        ("user:pw@10.0.0.5", "10.0.0.5"),
        ("tok@github.com/org/repo", "github.com/org/repo"),
        ("a@b@example.com/x", "example.com/x"),
        ("write mailto:alice@example.com?subject=hi now", "write mailto: now"),
        ("<mailto:alice@example.com>", "<mailto:>"),
        ("call tel:+15551234567", "call tel:"),
        ("sms:+15551234567?body=code", "sms:"),
    ],
)
def test_scheme_less_local_hosts_userinfo_and_opaque_schemes(text: str, expected: str) -> None:
    assert sanitize_urls_in_text(text) == expected
    assert sanitize_urls_in_text(expected) == expected


@pytest.mark.parametrize(
    "text",
    [
        "meet at 10:30, back by 11:45",
        "10:30/11:30 slots",
        "aspect 16:9 or 4:3",
        "ratio 1:2:3",
        "route 10.0.0.0/8 via gw",
        "version 1.2.3/4",
        "mail alice@example.com about it",
        "git@github.com:org/repo.git",
        "Note: TODO: Hotel: x",
        "telnet: no, Mailto: maybe",
        "at 12:00/13:00?",
        "localhost is fine",
        "localhost:8080",
        "127.0.0.1",
        "see [1]/[2] refs",
        "IPv6 ::1 or fe80::1",
        "chapter 3:16/17",
    ],
)
def test_prose_with_colons_and_at_signs_is_kept(text: str) -> None:
    assert sanitize_urls_in_text(text) == text


def test_scheme_less_userinfo_never_survives() -> None:
    token = github_pat(seeded(61))
    for word in (
        f"{token}@github.com/org/repo",
        f"x-access:{token}@github.com/org",
        f"bob:{token}@localhost:8080/",
        f"bob:{token}@127.0.0.1/",
        f"bob:{token}@[::1]:8080/",
        f"bob:{token}@example.com",
    ):
        out = sanitize_urls_in_text(f"clone {word} now")
        assert token[4:16] not in out, (word, out)


# --- PR #24 review round 1: trailing punctuation around scheme-less URLs ------------------------

_PW = "hun" + "ter2"
_TOKEN_VALUE = "Sx" + "9q" + "Lm4"
URL_WORDS = {
    f"admin:{_PW}@db.example.com": "db.example.com",
    f"admin:{_PW}@10.0.0.1": "10.0.0.1",
    f"admin:{_PW}@localhost:5432": "localhost:5432",
    f"admin:{_PW}@[::1]:5432": "[::1]:5432",
    f"localhost:8080/cb?code={_TOKEN_VALUE}": "localhost:8080/cb?code=",
    f"10.0.0.1/x?token={_TOKEN_VALUE}": "10.0.0.1/x?token=",
    f"example.com/x#{_TOKEN_VALUE}": "example.com/x",
    f"mailto:alice@example.com?subject={_TOKEN_VALUE}": "mailto:",
    f"https://admin:{_PW}@db.example.com/x": "https://db.example.com/x",
}
WRAPS = [("", ""), ("(", ")"), ("[", "]"), ("<", ">"), ('"', '"'), ("'", "'"), ("{", "}")]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"ssh admin:{_PW}@db.example.com, then", "ssh db.example.com, then"),
        (f"(admin:{_PW}@db.example.com)", "(db.example.com)"),
        (f"admin:{_PW}@10.0.0.1.", "10.0.0.1."),
        (f"admin:{_PW}@localhost:5432;", "localhost:5432;"),
        (f"admin:{_PW}@[::1]:5432]", "[::1]:5432]"),
        ("mail alice@example.com.", "mail alice@example.com."),
        ("see example.com.", "see example.com."),
        ("(see example.com/docs)", "(see example.com/docs)"),
        ("javascript:void(0)", "javascript:"),
        ("open http://[::1] now", "open http://[::1] now"),
        ("wiki en.example.org/wiki/Foo_(bar)", "wiki en.example.org/wiki/Foo_(bar)"),
    ],
)
def test_trailing_punctuation_does_not_hide_a_url(text: str, expected: str) -> None:
    assert sanitize_urls_in_text(text) == expected
    assert sanitize_urls_in_text(expected) == expected


@settings(max_examples=400, deadline=None)
@given(
    url=st.sampled_from(sorted(URL_WORDS)),
    wrap=st.sampled_from(WRAPS),
    trail=st.text(alphabet=",.;:!?)]}'\">", max_size=4),
)
def test_wrapped_and_punctuated_urls_never_leak(
    url: str, wrap: tuple[str, str], trail: str
) -> None:
    text = f"x {wrap[0]}{url}{wrap[1]}{trail} y"
    out = sanitize_urls_in_text(text)
    assert _PW not in out, out
    assert _TOKEN_VALUE not in out, out
    assert "alice" not in out or not url.startswith("mailto"), out
    assert out.endswith(f"{trail} y"), out
    assert sanitize_urls_in_text(out) == out


@pytest.mark.parametrize(
    "word",
    [
        f"admin:{_PW}@db_host!",  # host check fails: the userinfo still goes (fail closed)
        f"admin:{_PW}@weird~host/x?k={_TOKEN_VALUE}",
    ],
)
def test_userinfo_with_an_unparsed_host_fails_closed(word: str) -> None:
    out = sanitize_urls_in_text(f"x {word} y")
    assert _PW not in out, out
    assert _TOKEN_VALUE not in out, out
