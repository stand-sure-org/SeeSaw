"""URL sanitising before scrubbing (DESIGN 5, stage 5): drop userinfo, query values, fragment.

String-based on purpose: ``urllib.parse`` raises on some malformed netlocs (a lone ``[``), and a
sanitiser must never fail on what it is cleaning. Query keys are kept (``?q=&page=``) because
they say what kind of page it is without carrying the values; bare parts without ``=`` and
keys that do not look like identifiers are dropped.

``sanitize_url`` (G3) is the builder's last pass. ``display_url`` (K4) is the stricter one a
browser URL goes through first: it parses the URL the way a browser does (WHATWG: backslashes,
missing slashes, userinfo to the last ``@``), keeps only the page's shape and fails closed
(``None``) on anything it cannot parse. ``sanitize_urls_in_text`` applies it to URL-shaped
words in titles and documents, which is where an untitled page's URL turns up.
"""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import quote, unquote

from seesaw.privacy.scrubber import USERINFO_RE

_QUERY_KEY = re.compile(r"[A-Za-z0-9_.\[\]-]{1,64}")


def sanitize_url(url: str) -> str:
    base = url.split("#", 1)[0]
    path, sep, query = base.partition("?")
    path = USERINFO_RE.sub(r"\1", path)
    if not sep:
        return path
    # Only identifier-like keys of key=value parts: a bare "?<token>" is a value, not a key.
    keys = [
        key
        for key, eq, _ in (part.partition("=") for part in query.split("&"))
        if eq and _QUERY_KEY.fullmatch(key)
    ]
    return f"{path}?{'&'.join(f'{k}=' for k in keys)}" if keys else path


# --- display_url (K4) ----------------------------------------------------------------------------

MAX_URL_INPUT = 64 * 1024
"""A longer URL (other than ``data:``, which is reduced to its media type first) is dropped."""

TOKEN_SEGMENT = "{token}"  # noqa: S105 - a placeholder, not a secret
"""What replaces a path segment that looks like an opaque token."""

DECODE_ROUNDS = 3
"""Percent-decoding passes over a path segment; one still encoded after them drops the path."""

MAX_QUERY_KEYS = 16

_SCHEME = re.compile(r"([A-Za-z][A-Za-z0-9+.-]{0,31}):")
_HOST = re.compile(r"(?:[\w-]+(?:\.[\w-]+)*\.?|\[[0-9A-Fa-f:.]+\])(?::\d{1,5})?")
_STRICT_KEY = re.compile(r"[A-Za-z][A-Za-z0-9_.\[\]-]{0,31}")
_MEDIA_TYPE = re.compile(r"[a-z0-9][a-z0-9.+-]{0,31}/[a-z0-9][a-z0-9.+-]{0,31}")
_ABOUT = re.compile(r"[a-z0-9-]{1,32}")
_ENCODED = re.compile(r"%[0-9A-Fa-f]{2}")
_ALNUM_RUN = re.compile(r"[A-Za-z0-9]{20,}")
_C0_AND_SPACE = "".join(map(chr, range(0x21)))
_TAB_NEWLINE = str.maketrans("", "", "\t\n\r")

_HOST_SCHEMES = frozenset({"http", "https"})
"""Special schemes (WHATWG) that need a host: backslashes are slashes, extra slashes skipped."""
_PATH_SCHEMES = frozenset({"file", "chrome"})


def _opaque(value: str) -> bool:
    """A run of 20+ letters and digits holding both: the shape of a token, key or session id
    (base64url, hex digests, Google doc ids). Slugs and numeric ids have shorter runs."""
    return any(
        any(c.isdigit() for c in run) and any(c.isalpha() for c in run)
        for run in _ALNUM_RUN.findall(value)
    )


def _decode(value: str) -> str | None:
    """Percent-decode until stable, at most ``DECODE_ROUNDS`` times; None if still encoded."""
    for _ in range(DECODE_ROUNDS):
        decoded = unquote(value, errors="replace")
        if decoded == value:
            return value
        value = decoded
    return None if _ENCODED.search(value) else value


def _visible(value: str) -> str:
    """Drop control and format characters (zero-width, bidi) that could split a token in two
    for the scrubber, and percent-encode whitespace so the URL stays one word."""
    out: list[str] = []
    for ch in value:
        if unicodedata.category(ch) in ("Cc", "Cf"):
            continue
        out.append(quote(ch) if ch.isspace() else ch)
    return "".join(out)


def _path(raw: str) -> str:
    """``;params`` dropped (raw and decoded), each segment decoded and cut at a decoded ``?`` or
    ``#``, opaque segments replaced, userinfo of nested URLs removed. Fails closed to ``/``."""
    segments: list[str] = []
    for seg in raw.split("/"):
        decoded = _decode(seg.split(";", 1)[0])
        if decoded is None:
            return "/"
        cut = re.split(r"[?#]", decoded, maxsplit=1)
        decoded = _visible(cut[0].split(";", 1)[0])
        segments.append(TOKEN_SEGMENT if _opaque(decoded) else decoded)
        if len(cut) > 1:
            break
    path = "/".join(segments)
    for _ in range(DECODE_ROUNDS):  # "https%3A%2F%2Fbob%3Apw%40evil" decoded in a segment
        stripped = USERINFO_RE.sub(r"\1", path)
        if stripped == path:
            break
        path = stripped
    else:
        return "/"
    return path or "/"


def _query_keys(query: str) -> str:
    keys: list[str] = []
    for part in query.split("&"):
        key, eq, _ = part.partition("=")
        decoded = _decode(key) if eq else None
        if decoded and _STRICT_KEY.fullmatch(decoded) and not _opaque(decoded):
            keys.append(decoded)
        if len(keys) == MAX_QUERY_KEYS:
            break
    return f"?{'&'.join(f'{k}=' for k in keys)}" if keys else ""


def _hierarchical(scheme: str, rest: str) -> str | None:
    if scheme in _HOST_SCHEMES or scheme == "file":
        rest = rest.replace("\\", "/")
    if scheme in _HOST_SCHEMES:
        rest = "//" + rest.lstrip("/")
    if rest.startswith("//"):
        end = min((i for i in (rest.find(c, 2) for c in "/?#") if i >= 0), default=len(rest))
        authority, rest = rest[2:end], rest[end:]
        host = authority.rpartition("@")[2]  # userinfo runs to the last "@" (WHATWG)
    elif scheme == "file":
        host = ""
    else:
        return None
    if host and not _HOST.fullmatch(host):
        return None
    if not host and scheme != "file":
        return None
    base = rest.split("#", 1)[0]
    path, _, query = base.partition("?")
    if path and not path.startswith("/"):
        path = "/" + path
    path = _path(path) if path else ("/" if scheme == "file" else "")
    return f"{scheme}://{host.lower()}{path}{_query_keys(query)}"


def display_url(url: str, *, _depth: int = 0) -> str | None:
    """A browser URL reduced to the page's shape (AC3.1), or None if it cannot be parsed.

    - ``http``/``https``/``file``/``chrome``: scheme, host and port, the path and the query
      keys. Userinfo (to the last ``@``), query values, the fragment and ``;params`` go. Each
      path segment is percent-decoded (at most three rounds; still encoded -> the path goes),
      cut at a decoded ``?`` or ``#``, cleared of control and format characters, and replaced
      by ``{token}`` if it holds an opaque run (``_opaque``). Only short identifier keys stay.
    - ``data:`` keeps its media type only, ``blob:`` its http(s) origin, ``view-source:`` the
      display form of an http(s) URL inside it, ``about:`` a plain page name.
    - Any other scheme (``javascript:``, ``mailto:``, extensions, ...) keeps the scheme only.
    """
    value = url.strip(_C0_AND_SPACE)
    head = _SCHEME.match(value[:40])
    if head is None:
        return None
    scheme = head.group(1).lower()
    rest = value[head.end() :]
    if scheme == "data":
        header = rest[:80].split(",", 1)[0].split(";", 1)[0].strip().lower()
        ok = _MEDIA_TYPE.fullmatch(header) and not _opaque(header)
        return f"data:{header}" if ok else "data:"
    known = _HOST_SCHEMES | _PATH_SCHEMES | {"blob", "view-source", "about"}
    if scheme not in known:
        return f"{scheme}:"
    if len(value) > MAX_URL_INPUT:
        return None
    rest = rest.translate(_TAB_NEWLINE)
    if scheme == "about":
        page = re.split(r"[?#]", rest, maxsplit=1)[0]
        return f"about:{page}" if _ABOUT.fullmatch(page) else "about:"
    if scheme in ("blob", "view-source"):
        inner = display_url(rest, _depth=_depth + 1) if _depth == 0 else None
        if inner is None or not inner.startswith(("http://", "https://")):
            return f"{scheme}:"
        if scheme == "blob":
            inner = "/".join(inner.split("/", 3)[:3]).split("?", 1)[0]
        return f"{scheme}:{inner}"
    return _hierarchical(scheme, rest)


_WORD = re.compile(r"\S+")
_LEADING = re.compile(r"[^\w]*")
_SCHEME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789+.-")
_OPAQUE_START = re.compile(
    # A finite list, never any "word:" ("Note:", "TODO:"): schemes with no "//" that carry
    # an address or a payload. ``display_url`` keeps only the scheme of the last six.
    r"(?i)(?<![A-Za-z0-9+.-])"
    r"(?:data|javascript|blob|view-source|mailto|tel|sms|callto|facetime(?:-audio)?|sips?):"
)
_HOST_PREFIX = re.compile(
    # A dotted name, localhost, IPv4, or a bracketed IPv6 address (with a ":" in it, so "[1]"
    # is not one), and a port. Bare IPv6 is not taken: it would swallow "10:30". The first
    # class has no ":", so the two runs cannot trade characters (no quadratic backtracking).
    r"(?:(?:[\w-]+\.)+[A-Za-z]{2,}|(?i:localhost)|\d{1,3}(?:\.\d{1,3}){3}"
    r"|\[[0-9A-Fa-f.]*:[^\]\s/?#]*\])(?::\d{1,5})?"
)


def _url_start(word: str) -> int | None:
    """Where a URL with a scheme starts in ``word`` (``(https://...``, ``url=data:...``)."""
    starts: list[int] = []
    sep = word.find("://")
    if sep > 0:
        i = sep
        while i > 0 and word[i - 1] in _SCHEME_CHARS:
            i -= 1
        while i < sep and not word[i].isalpha():  # a scheme starts with a letter
            i += 1
        if i < sep:
            starts.append(i)
    m = _OPAQUE_START.search(word)
    if m is not None:
        starts.append(m.start())
    return min(starts, default=None)


_TRAILING = ",.;:!?)]}'\">"
"""Sentence punctuation and closers after a URL (PR #24 review): peeled off before matching
and put back after, so ``admin:pw@host,`` or ``(localhost/x?k=v)`` is still a URL."""
_IPV6_CHARS = frozenset("0123456789abcdefABCDEF:.")


def _split_trailing(word: str) -> tuple[str, str]:
    """``word`` without its trailing punctuation, and that punctuation. A ``]`` that closes an
    IPv6 bracket in the word, or a ``)`` that closes a ``(`` inside the URL itself
    (``Foo_(bar)``), is given back to the word."""
    core = word.rstrip(_TRAILING)
    tail = word[len(core) :]
    lead = _LEADING.match(core)
    body = core[lead.end() if lead else 0 :]
    if tail[:1] == "]":
        open_at = core.rfind("[")
        inside = core[open_at + 1 :]
        if open_at >= 0 and ":" in inside and all(c in _IPV6_CHARS for c in inside):
            core, tail = core + "]", tail[1:]
    elif tail[:1] == ")" and body.count("(") > body.count(")"):
        core, tail = core + ")", tail[1:]
    return core, tail


def _sanitize_word(word: str) -> str:
    core, tail = _split_trailing(word)
    if not core:
        return word
    shown = _sanitize_core(core)
    return word if shown == core else shown + tail


def _sanitize_core(word: str) -> str:
    start = _url_start(word)
    if start is not None:
        shown = display_url(word[start:]) or ""
        # Nothing removed ("Mailto:" in prose): keep the word as written.
        return word if shown.lower() == word[start:].lower() else word[:start] + shown
    lead = _LEADING.match(word)
    at = lead.end() if lead else 0
    bracket = word.rfind("[", 0, at)  # "[::1]:8080/": the leading run ate the IPv6 bracket
    for begin in (bracket, at) if bracket >= 0 else (at,):
        shown = _scheme_less(word, begin)
        if shown is not None:
            return shown
    return _drop_userinfo(word, at)


def _drop_userinfo(word: str, at: int) -> str:
    """Fail closed (PR #24 review): a ``user:pass@`` with something after the "@" loses the
    userinfo, and any query or fragment, even when the host did not parse."""
    ends = [i for i in (word.find(c, at) for c in "/?#") if i >= 0]
    end = min(ends, default=len(word))
    userinfo, at_sign, host = word[at:end].rpartition("@")
    if not (at_sign and ":" in userinfo and any(c.isalnum() for c in host)):
        return word
    rest = word[at + len(userinfo) + 1 :]
    return word[:at] + re.split(r"[?#]", rest, maxsplit=1)[0]


def _scheme_less(word: str, at: int) -> str | None:
    """``word`` with a scheme-less URL from ``at`` reduced, or None if it is not one.

    ``[userinfo@]host[:port]`` then ``/``, ``?`` or ``#``; or, with no path, a userinfo
    that holds a ":" (``user:pass@host``), which an email address cannot. The userinfo runs to
    the last "@" before the path (WHATWG) and is dropped."""
    # The authority ends at the first "/", "?" or "#" (PR #23 review: "example.com?token=x").
    ends = [i for i in (word.find(c, at) for c in "/?#") if i >= 0]
    slash = min(ends, default=-1)
    if word[slash : slash + 1] in ("?", "#") and not any(c.isalnum() for c in word[slash:]):
        return None  # "Did you try example.com?" is a sentence, not a query
    end = slash if slash >= 0 else len(word)
    userinfo, at_sign, host = word[at:end].rpartition("@")
    if slash < 0 and not (at_sign and ":" in userinfo):
        return None  # "alice@example.com", "localhost:8080": nothing to remove
    if not host or not _HOST_PREFIX.fullmatch(host):
        return None
    # A scheme-less host/path, as Chrome titles an untitled page.
    shown = display_url("http://" + word[at:])
    if shown is None:
        return word[:at]
    shown = shown[len("http://") :]
    # Nothing removed (only the host lowercased): keep the word as written.
    return word if shown.lower() == word[at:].lower() else word[:at] + shown


def sanitize_urls_in_text(text: str) -> str:
    """Every URL-shaped word in a title or document goes through ``display_url``; a URL that
    does not parse is removed. Word by word with anchored matches, so it stays linear on a
    hostile title. Idempotent; plain prose, paths and email addresses are kept."""
    return _WORD.sub(lambda m: _sanitize_word(m.group(0)), text)
