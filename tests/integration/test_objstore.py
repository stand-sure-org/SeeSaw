"""seesaw.nats.objstore: crop reads with direct gets only (no consumer is created)."""

from __future__ import annotations

import base64
import json

import pytest
from harness import CROP_BYTES, CROP_NAME, Server, connect, seed

from seesaw.nats.accounts import CONSUMER, GATE
from seesaw.nats.objstore import ObjectReadError, read_crop, read_object


async def test_repeated_reads_create_no_consumers(server: Server):
    await seed(server)
    gate = await connect(server, GATE)
    before = (await gate.nc.jetstream().account_info()).consumers
    conn = await connect(server, CONSUMER)
    js = conn.nc.jetstream(prefix=CONSUMER.api_prefix, timeout=2)
    for _ in range(40):
        assert await read_crop(js, f"obj://SEESAW_CROPS/{CROP_NAME}") == b"\xff\xd8" + bytes(
            CROP_BYTES
        )
    assert (await gate.nc.jetstream().account_info()).consumers == before
    assert conn.violations() == []
    for c in (conn, gate):
        await c.nc.close()


async def test_missing_or_deleted_object_is_none(server: Server):
    await seed(server)
    gate = await connect(server, GATE)
    js = gate.nc.jetstream()
    assert await read_object(js, "SEESAW_CROPS", "01KBQ8Z5V2W9N3J6T4R7Y1M0ZZ.jpg") is None
    obs = await js.object_store("SEESAW_CROPS")
    await obs.delete(CROP_NAME)
    assert await read_object(js, "SEESAW_CROPS", CROP_NAME) is None
    await gate.nc.close()


async def test_small_and_empty_objects(server: Server):
    await seed(server)
    gate = await connect(server, GATE)
    js = gate.nc.jetstream()
    obs = await js.object_store("SEESAW_CROPS")
    for name, data in (("small.jpg", b"\xff\xd8\xff"), ("empty.jpg", b"")):
        await obs.put(name, data)
        assert await read_object(js, "SEESAW_CROPS", name) == data
    await gate.nc.close()


@pytest.mark.parametrize("ref", ["SEESAW_CROPS/x.jpg", "obj://SEESAW_CROPS/", "obj://a/b/c"])
async def test_bad_reference(ref: str):
    with pytest.raises(ValueError, match="not an object reference"):
        await read_crop(None, ref)  # type: ignore[arg-type]


async def _rewrite_meta(js, name: str, **changes) -> None:
    """Replace an object's meta (as a corrupted or hostile writer would)."""
    subject = f"$O.SEESAW_CROPS.M.{base64.urlsafe_b64encode(name.encode()).decode()}"
    meta = json.loads((await js.get_msg("OBJ_SEESAW_CROPS", subject=subject, direct=True)).data)
    meta.update(changes)
    await js.publish(subject, json.dumps(meta).encode(), headers={"Nats-Rollup": "sub"})


@pytest.mark.parametrize(
    "changes",
    [{"size": CROP_BYTES + 3}, {"digest": "SHA-256=" + "A" * 43 + "="}, {"digest": "SHA-256=!!!"}],
    ids=["size", "digest", "malformed-digest"],
)
async def test_integrity_mismatch_raises(server: Server, changes):
    await seed(server)
    gate = await connect(server, GATE)
    js = gate.nc.jetstream()
    await _rewrite_meta(js, CROP_NAME, **changes)
    with pytest.raises(ObjectReadError):
        await read_object(js, "SEESAW_CROPS", CROP_NAME)
    await gate.nc.close()


async def test_overwritten_object_reads_the_new_bytes(server: Server):
    await seed(server)
    gate = await connect(server, GATE)
    js = gate.nc.jetstream()
    obs = await js.object_store("SEESAW_CROPS")
    await obs.put(CROP_NAME, b"second version")
    assert await read_object(js, "SEESAW_CROPS", CROP_NAME) == b"second version"
    await gate.nc.close()
