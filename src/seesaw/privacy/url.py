"""URL sanitising before scrubbing (DESIGN 5, stage 5): drop userinfo, query values, fragment.

String-based on purpose: ``urllib.parse`` raises on some malformed netlocs (a lone ``[``), and a
sanitiser must never fail on what it is cleaning. Query keys are kept (``?q=&page=``) because
they say what kind of page it is without carrying the values; bare parts without ``=`` and
keys that do not look like identifiers are dropped.
"""

from __future__ import annotations

import re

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
