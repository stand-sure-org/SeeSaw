"""Reports an app with no known-apps entry, once per run (FR-028, DESIGN 5.2)."""

from __future__ import annotations

import logging

from seesaw.log import EVENTS, MAX_FIELD_STR
from seesaw.privacy.known_apps import KnownApps

log = logging.getLogger(__name__)

NEW_APP = EVENTS.define(
    4047,
    "capture_new_app",
    logging.INFO,
    "first event from {bundle_id}, which has no entry in the known-apps list",
)


class NewApps:
    """``published`` is called on the asyncio thread for each published event. ``known`` is
    swapped whole by the reload, so a read sees the old list or the new one."""

    def __init__(self, known: KnownApps) -> None:
        self.known = known
        self._reported: set[str] = set()

    def published(self, bundle_id: str) -> None:
        folded = bundle_id.casefold()
        if folded in self._reported or bundle_id in self.known:
            return
        self._reported.add(folded)
        NEW_APP(log, bundle_id=bundle_id[:MAX_FIELD_STR])
