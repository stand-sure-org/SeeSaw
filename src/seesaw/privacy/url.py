"""URL sanitising before scrubbing (DESIGN 5, stage 5): drop userinfo, query values, fragment.

String-based on purpose: ``urllib.parse`` raises on some malformed netlocs (a lone ``[``), and a
sanitiser must never fail on what it is cleaning. Query keys are kept (``?q=&page=``) because
they say what kind of page it is without carrying the values.
"""

from __future__ import annotations

from seesaw.privacy.scrubber import USERINFO_RE


def sanitize_url(url: str) -> str:
    base = url.split("#", 1)[0]
    path, sep, query = base.partition("?")
    path = USERINFO_RE.sub(r"\1", path)
    if not sep:
        return path
    keys = [part.split("=", 1)[0] for part in query.split("&") if part]
    return f"{path}?{'&'.join(f'{k}=' for k in keys)}" if keys else path
