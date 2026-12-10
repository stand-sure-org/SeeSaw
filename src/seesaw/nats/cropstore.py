"""``CropStore`` on the JetStream Object Store (K8, DESIGN 6/9.1): capture's crop put.

Capture writes crops directly, as ``seesaw-capture``, into the provisioned ``SEESAW_CROPS``
bucket, whose stream ``max_age`` is the 24 h TTL (D8); capture never creates or changes the
bucket (``seesaw provision`` does, as the gate). The object is named ``<visual ulid>.jpg``,
the name the visual event's ``crop_ref`` carries. Readers use direct gets
(``objstore.read_object``), never a consumer.
"""

from __future__ import annotations

from typing import Any

from seesaw.nats.topology import TOPOLOGY


class ObjectStoreCropStore:
    """``capture.ports.CropStore``. ``js`` is a JetStream context for ``seesaw-capture``
    (its API prefix). The bucket handle is bound on the first put; a failed bind or put
    raises, and the crop worker counts ``crop_store_error`` and publishes nothing."""

    def __init__(self, js: Any, bucket: str = TOPOLOGY.crops.bucket) -> None:
        self._js = js
        self._bucket = bucket
        self._store: Any = None

    async def put(self, name: str, data: bytes) -> None:
        if self._store is None:
            self._store = await self._js.object_store(self._bucket)
        await self._store.put(name, data)
