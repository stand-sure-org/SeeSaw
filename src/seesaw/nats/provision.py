"""Idempotent create-or-update of the SEESAW topology (DESIGN 9.1), run as ``seesaw-gate``.

Each item is created when missing. When it exists, only the fields declared in the topology are
compared (the server fills in the rest); a difference in an editable field is updated in place,
a difference in an immutable one raises ``ProvisionError``. Nothing is ever deleted.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from nats.js import JetStreamContext, api
from nats.js.errors import NotFoundError

from seesaw.nats.topology import (
    TOPOLOGY,
    ConsumerSpec,
    KvSpec,
    ObjectStoreSpec,
    StreamSpec,
    Topology,
)

Action = Literal["created", "updated", "unchanged"]

_IMMUTABLE_STREAM = frozenset({"storage", "retention"})
_IMMUTABLE_CONSUMER = frozenset({"ack_policy", "deliver_policy"})


class ProvisionError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class Change:
    kind: Literal["stream", "kv", "object_store", "consumer"]
    name: str
    action: Action
    fields: tuple[str, ...] = ()


def _stream_fields(spec: StreamSpec) -> dict[str, Any]:
    return {
        "subjects": list(spec.subjects),
        "storage": api.StorageType.FILE,
        "retention": api.RetentionPolicy.LIMITS,
        "discard": api.DiscardPolicy.OLD,
        "max_age": spec.max_age_s,
        "max_bytes": spec.max_bytes,
        "duplicate_window": spec.duplicate_window_s,
        "num_replicas": 1,
    }


def _kv_fields(spec: KvSpec) -> dict[str, Any]:
    return {
        "storage": api.StorageType.FILE,
        "max_age": spec.ttl_s,
        "max_bytes": spec.max_bytes,
        "max_msgs_per_subject": spec.history,
        "allow_direct": True,
        "num_replicas": 1,
    }


def _obj_fields(spec: ObjectStoreSpec) -> dict[str, Any]:
    return {
        "storage": api.StorageType.FILE,
        "max_age": spec.ttl_s,
        "max_bytes": spec.max_bytes,
        "allow_direct": True,  # seesaw.nats.objstore reads crops with direct gets only
        "num_replicas": 1,
    }


def _consumer_fields(spec: ConsumerSpec) -> dict[str, Any]:
    return {
        "durable_name": spec.durable,
        "ack_policy": api.AckPolicy.EXPLICIT,
        "deliver_policy": api.DeliverPolicy.ALL,
        "ack_wait": spec.ack_wait_s,
        "max_deliver": spec.max_deliver,
        "max_ack_pending": spec.max_ack_pending,
    }


def _diff(current: Any, wanted: Mapping[str, Any]) -> tuple[str, ...]:
    return tuple(k for k, v in wanted.items() if getattr(current, k) != v)


async def _ensure_stream(
    js: JetStreamContext,
    kind: Literal["stream", "kv", "object_store"],
    name: str,
    wanted: Mapping[str, Any],
    create: Callable[[], Any],
) -> Change:
    try:
        info = await js.stream_info(name)
    except NotFoundError:
        await create()
        return Change(kind, name, "created")
    changed = _diff(info.config, wanted)
    if not changed:
        return Change(kind, name, "unchanged")
    immutable = sorted(_IMMUTABLE_STREAM.intersection(changed))
    if immutable:
        raise ProvisionError(f"{name}: cannot change {immutable} in place; migrate by hand")
    await js.update_stream(info.config.evolve(**{k: wanted[k] for k in changed}))
    return Change(kind, name, "updated", changed)


async def _ensure_consumer(js: JetStreamContext, spec: ConsumerSpec) -> Change:
    wanted = _consumer_fields(spec)
    config = api.ConsumerConfig(name=spec.durable, **wanted)
    try:
        info = await js.consumer_info(spec.stream, spec.durable)
    except NotFoundError:
        await js.add_consumer(spec.stream, config)
        return Change("consumer", spec.durable, "created")
    changed = _diff(info.config, wanted)
    if not changed:
        return Change("consumer", spec.durable, "unchanged")
    immutable = sorted(_IMMUTABLE_CONSUMER.intersection(changed))
    if immutable:
        raise ProvisionError(f"{spec.durable}: cannot change {immutable} in place")
    await js.add_consumer(spec.stream, config)
    return Change("consumer", spec.durable, "updated", changed)


async def provision(js: JetStreamContext, topology: Topology = TOPOLOGY) -> list[Change]:
    t = topology
    changes = []
    for spec in (t.raw, t.memos):
        fields = _stream_fields(spec)
        changes.append(
            await _ensure_stream(
                js,
                "stream",
                spec.name,
                fields,
                lambda s=spec, f=fields: js.add_stream(api.StreamConfig(name=s.name, **f)),
            )
        )
    kv = t.payloads
    changes.append(
        await _ensure_stream(
            js,
            "kv",
            kv.stream,
            _kv_fields(kv),
            lambda: js.create_key_value(
                bucket=kv.bucket,
                ttl=kv.ttl_s,
                max_bytes=kv.max_bytes,
                history=kv.history,
                storage=api.StorageType.FILE,
                direct=True,
            ),
        )
    )
    obj = t.crops
    changes.append(
        await _ensure_stream(
            js,
            "object_store",
            obj.stream,
            _obj_fields(obj),
            lambda: js.create_object_store(
                obj.bucket,
                config=api.ObjectStoreConfig(
                    bucket=obj.bucket,
                    ttl=obj.ttl_s,
                    max_bytes=obj.max_bytes,
                    storage=api.StorageType.FILE,
                ),
            ),
        )
    )
    changes.append(await _ensure_consumer(js, t.gate))
    changes.append(await _ensure_consumer(js, t.ypka))
    changes.append(await _ensure_consumer(js, t.schaumbett))
    return changes


@dataclass(frozen=True, slots=True)
class Finding:
    """What ``inspect`` saw for one item: ``ok``, ``missing``, or ``drift`` (``fields``)."""

    kind: Literal["stream", "kv", "object_store", "consumer"]
    name: str
    state: Literal["ok", "missing", "drift"]
    fields: tuple[str, ...] = ()


async def inspect(js: JetStreamContext, topology: Topology = TOPOLOGY) -> list[Finding]:
    """Read-only twin of ``provision`` for ``seesaw doctor`` (K9b): the same items and the
    same declared fields, compared but never created or changed (info requests only)."""
    t = topology
    streams: list[tuple[Literal["stream", "kv", "object_store"], str, Mapping[str, Any]]] = [
        ("stream", t.raw.name, _stream_fields(t.raw)),
        ("stream", t.memos.name, _stream_fields(t.memos)),
        ("kv", t.payloads.stream, _kv_fields(t.payloads)),
        ("object_store", t.crops.stream, _obj_fields(t.crops)),
    ]
    found: list[Finding] = []
    for kind, name, wanted in streams:
        try:
            info = await js.stream_info(name)
        except NotFoundError:
            found.append(Finding(kind, name, "missing"))
            continue
        changed = _diff(info.config, wanted)
        found.append(Finding(kind, name, "drift" if changed else "ok", changed))
    for spec in (t.gate, t.ypka, t.schaumbett):
        try:
            cinfo = await js.consumer_info(spec.stream, spec.durable)
        except NotFoundError:
            found.append(Finding("consumer", spec.durable, "missing"))
            continue
        changed = _diff(cinfo.config, _consumer_fields(spec))
        found.append(Finding("consumer", spec.durable, "drift" if changed else "ok", changed))
    return found
