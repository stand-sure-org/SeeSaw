"""Read Object Store objects with direct gets only, so a reader never creates a consumer.

nats-py's ``ObjectStore.get`` streams chunks through an ephemeral push consumer; creating
consumers means choosing a deliver subject, and a push consumer delivering onto a stream's
subject injects messages into that stream whenever anyone has interest there (proven in N1).
So ``seesaw-consumer`` may not create consumers at all, and reads crops this way instead:
meta via last-by-subject, then each chunk via next-by-subject, checking size and digest.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from hashlib import sha256

from nats.js import JetStreamContext, api
from nats.js.errors import NotFoundError

MAX_OBJECT_BYTES = 16 * 1024 * 1024
"""Largest object a reader buffers: crops are ~200 KB JPEGs (DESIGN §6-7), the bucket 512 MiB."""

CROP_REF = re.compile(r"^obj://(?P<bucket>[A-Za-z0-9_-]+)/(?P<name>[^/]+)$")


class ObjectReadError(RuntimeError):
    """The object exists but cannot be returned.

    Either it is over the reader's ``max_bytes`` limit (a size policy, not corruption), or its
    meta is malformed, or its chunks do not match the meta's size or digest.
    """


async def read_object(
    js: JetStreamContext, bucket: str, name: str, *, max_bytes: int = MAX_OBJECT_BYTES
) -> bytes | None:
    """The object's bytes, or None when it does not exist (crops expire after 24 h).

    Raises ObjectReadError when the object is larger than ``max_bytes`` (checked before any
    chunk is read, and again while reading in case the meta understates the size).
    """
    stream = f"OBJ_{bucket}"
    meta_subj = f"$O.{bucket}.M.{base64.urlsafe_b64encode(name.encode()).decode()}"
    try:
        meta = await js.get_msg(stream, subject=meta_subj, direct=True)
    except NotFoundError:
        return None
    info = api.ObjectInfo.from_response(json.loads(meta.data or b"{}"))
    if info.deleted:
        return None
    if (info.size or 0) > max_bytes:
        raise ObjectReadError(f"{bucket}/{name}: {info.size} bytes is over the {max_bytes} limit")
    chunk_subj = f"$O.{bucket}.C.{info.nuid}"
    digest = sha256()
    out = bytearray()
    seq = 1
    for _ in range(info.chunks or 0):
        try:
            msg = await js.get_msg(stream, seq=seq, subject=chunk_subj, next=True, direct=True)
        except NotFoundError:
            return None  # expired while reading
        data = msg.data or b""
        if len(out) + len(data) > max(info.size or 0, 0):
            raise ObjectReadError(f"{bucket}/{name}: chunks exceed the declared size")
        digest.update(data)
        out += data
        seq = (msg.seq or seq) + 1
    expected = (info.digest or "").removeprefix("SHA-256=").removeprefix("sha-256=")
    try:
        want = base64.urlsafe_b64decode(expected)
    except (binascii.Error, ValueError):
        raise ObjectReadError(f"{bucket}/{name}: malformed digest") from None
    if len(out) != info.size or want != digest.digest():
        raise ObjectReadError(f"{bucket}/{name}: size or digest mismatch")
    return bytes(out)


async def read_crop(js: JetStreamContext, ref: str) -> bytes | None:
    """Resolve a payload ``crop.ref`` (``obj://SEESAW_CROPS/<ulid>.jpg``)."""
    m = CROP_REF.match(ref)
    if m is None:
        raise ValueError(f"not an object reference: {ref!r}")
    return await read_object(js, m["bucket"], m["name"])
