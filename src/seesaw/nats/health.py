"""Heartbeats on core NATS (no JetStream) under ``seesaw.ops.v1.health.*`` (DESIGN 9.1).

Shared by the gate (``seesaw.ops.v1.health.gate``) and capture
(``seesaw.ops.v1.health.capture``); extracted from the gate in K9a.
"""

from __future__ import annotations

from nats.aio.client import Client


class CoreHealth:
    """A ``HealthSink`` (gate and capture ports): one core publish per heartbeat."""

    def __init__(self, nc: Client, subject: str) -> None:  # required: no default service
        self._nc = nc
        self._subject = subject

    async def publish(self, data: bytes) -> None:
        await self._nc.publish(self._subject, data)
