"""K8: the crop worker's Object Store put, against an ephemeral nats-server (as H1/N1 do).

As ``seesaw-capture``: provisioned bucket, ``CropService.flush`` through the real
``ObjectStoreCropStore`` and a JetStream raw publisher. The crop is then read back with
direct gets (``read_object``) and described by the gate's ``ObjectStoreCrops`` (size and
dimensions from the JPEG), the bucket's TTL is the 24 h of D8, and the visual raw event
names it. No permission violation.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from gate_fakes import jpeg_bytes
from harness import Server, connect

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "capture"))

from crop_fakes import FakeEncoder, crop_rig, request

from seesaw.contracts.models import RawEvent
from seesaw.gate.nats_ports import ObjectStoreCrops
from seesaw.nats.accounts import CAPTURE, GATE
from seesaw.nats.cropstore import ObjectStoreCropStore
from seesaw.nats.objstore import read_object
from seesaw.nats.provision import provision
from seesaw.nats.topology import TOPOLOGY

DAY_S = 24 * 3600


class JetStreamRaw:
    """The smallest ``RawPublisher`` (K9 builds the real one): acked, with Nats-Msg-Id."""

    def __init__(self, js) -> None:  # type: ignore[no-untyped-def]
        self.js = js

    async def publish(self, subject: str, data: bytes, msg_id: str) -> None:
        await self.js.publish(
            subject, data, stream=TOPOLOGY.raw.name, headers={"Nats-Msg-Id": msg_id}
        )


class JpegEncoder(FakeEncoder):
    def encode(self, image, *, quality, long_edge):  # type: ignore[no-untyped-def]
        out = super().encode(image, quality=quality, long_edge=long_edge)
        return type(out)(jpeg_bytes(out.width, out.height, body=50_000), out.width, out.height)


async def test_k8_crop_put_then_visual_event_round_trip(server: Server) -> None:
    gate = await connect(server, GATE)
    await provision(gate.nc.jetstream(), TOPOLOGY)

    cap = await connect(server, CAPTURE)
    js = cap.nc.jetstream(prefix=CAPTURE.api_prefix, timeout=2)
    r = crop_rig(encoder=JpegEncoder(width=3200, height=2000))
    r.crops.request(request())
    assert r.crops.run_once() == 1
    assert (
        await r.crops.flush(ObjectStoreCropStore(js), JetStreamRaw(js), text_pending=lambda: False)
        == 1
    )
    assert cap.violations() == []
    await cap.nc.close()

    gjs = gate.nc.jetstream(timeout=2)
    msg = await gjs.get_last_msg(TOPOLOGY.raw.name, "seesaw.raw.v1.visual")
    visual = RawEvent.model_validate_json(msg.data)
    assert visual.crop_ref == f"obj://SEESAW_CROPS/{visual.id}.jpg"
    assert json.loads(msg.data)["related_id"] == visual.related_id

    data = await read_object(gjs, "SEESAW_CROPS", f"{visual.id}.jpg")
    assert data is not None
    assert len(data) <= 1024 * 1024
    crop = await ObjectStoreCrops(gjs).describe(visual.crop_ref)
    assert crop is not None
    assert (crop.width, crop.height, crop.bytes) == (1600, 1000, len(data))

    info = await gjs.stream_info(TOPOLOGY.crops.stream)
    assert info.config.max_age == DAY_S  # D8: crops expire after 24 h
    await gate.nc.close()


async def test_k8_a_failed_put_publishes_no_visual_event(server: Server) -> None:
    """No bucket (not provisioned): the put fails, so the gate never sees a crop_ref that
    does not exist."""
    cap = await connect(server, CAPTURE)
    js = cap.nc.jetstream(prefix=CAPTURE.api_prefix, timeout=1)
    r = crop_rig()
    r.crops.request(request())
    assert r.crops.run_once() == 1
    sent: list[str] = []

    class Spy:
        async def publish(self, subject: str, data: bytes, msg_id: str) -> None:
            sent.append(msg_id)

    assert await r.crops.flush(ObjectStoreCropStore(js), Spy(), text_pending=lambda: False) == 0
    assert sent == []
    assert r.crops.counters()["crop_store_error"] == 1
    await cap.nc.close()
