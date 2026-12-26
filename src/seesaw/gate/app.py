"""``seesaw gate``: wire the real adapters, the heuristic model (with an optional second
opinion, julia-eval DESIGN 9) and the scrubber, then run.

Order at start: check config and timing, load the scrubber (a corrupt rule file fails here,
before any connection), connect as ``seesaw-gate``, bind the provisioned topology, run.
Order at stop (SIGTERM/SIGINT): the runner finishes its batch, ticks once more, hands held
events back and sends a ``stopping`` heartbeat; then the connection is flushed (pending acks
and the heartbeat) and closed, never drained (see ``close``). The whole stop is bounded by
``shutdown_timeout_s``, which the LaunchAgent's ExitTimeOut exceeds.
"""

from __future__ import annotations

import asyncio
import logging
import signal
from pathlib import Path

from nats.aio.client import Client

from seesaw import __version__
from seesaw.gate.config import GateConfig, SecondOpinionConfig, check_timing
from seesaw.gate.heuristic import HeuristicAnswerer
from seesaw.gate.julia import JuliaAnswerer
from seesaw.gate.model import DispositionModel, ModelConfig
from seesaw.gate.nats_ports import SystemClock, nats_ports
from seesaw.gate.ports import Scrubber
from seesaw.gate.runner import GateRunner, LoopConfig
from seesaw.gate.second import OpinionSink, SecondOpinionAnswerer
from seesaw.gate.second_log import OpinionLog
from seesaw.gate.service import GateService
from seesaw.log import EVENTS
from seesaw.nats.accounts import GATE
from seesaw.nats.client import DEFAULT_PENDING_BYTES, ConnectionEvents
from seesaw.nats.client import connect as nats_connect
from seesaw.nats.topology import TOPOLOGY, Topology
from seesaw.settings import support_dir

log = logging.getLogger(__name__)

STARTED = EVENTS.define(
    3020,
    "gate_started",
    logging.INFO,
    "gate {version} consuming {stream}/{durable}, scrubber {scrubber}",
)
STOPPED = EVENTS.define(3021, "gate_stopped", logging.INFO, "gate stopped (exit {code})")
SHUTDOWN_TIMEOUT = EVENTS.define(
    3022,
    "gate_shutdown_timeout",
    logging.ERROR,
    "graceful shutdown took longer than {timeout_s} s; cancelled",
)
FAILED = EVENTS.define(3023, "gate_failed", logging.ERROR, "gate loop failed ({error})")
NATS_ERROR = EVENTS.define(
    3024,
    "gate_nats_error",
    logging.WARNING,
    "NATS error ({error}); {repeats} more since the last such line",
)
DISCONNECTED = EVENTS.define(3025, "gate_disconnected", logging.WARNING, "NATS disconnected")
RECONNECTED = EVENTS.define(
    3026,
    "gate_reconnected",
    logging.INFO,
    "NATS reconnected after {outage_s} s, {attempts} failed attempts",
)
SECOND_OPINION = EVENTS.define(3027, "gate_second_opinion", logging.INFO, "second opinion {mode}")

SECOND_OPINION_DIR = "second-opinion"
"""Under ``support_dir()`` (julia-eval DESIGN 9.4)."""

SECOND_OPINION_CALL_TIMEOUT_S = 5.0
"""Socket timeout of one model call. Longer than any ``on`` deadline: the worker, not the gate,
waits it out, so a slow model's true latency is seen (julia-eval DESIGN 9.5). 5 s: at -ub 8192
the densest states (4,000 CJK or hex characters) took 2.2-2.9 s under load (2026-12-24)."""
INITIAL_CONNECT_ATTEMPTS = 2
"""Fail fast at start (launchd restarts the gate); once connected, reconnect forever: a NATS
restart can take over a minute (DESIGN 9.5 measured 68 s)."""
FLUSH_TIMEOUT_S = 5.0


CONNECTION_EVENTS = ConnectionEvents(
    error=NATS_ERROR, disconnected=DISCONNECTED, reconnected=RECONNECTED
)


async def connect(config: GateConfig) -> Client:
    return await nats_connect(
        config.url,
        user=GATE,
        password=config.password,
        name="seesaw-gate",
        connect_timeout=config.request_timeout_s,
        events=CONNECTION_EVENTS,
        logger=log,
        initial_attempts=INITIAL_CONNECT_ATTEMPTS,
        pending_size=DEFAULT_PENDING_BYTES,
    )


def second_opinion(
    config: SecondOpinionConfig | None, log: OpinionSink
) -> SecondOpinionAnswerer | None:
    """The rules plus a model's label on the side, or None when it is off."""
    if config is None:
        return None
    return SecondOpinionAnswerer(
        HeuristicAnswerer(),
        JuliaAnswerer(config.url, timeout_s=SECOND_OPINION_CALL_TIMEOUT_S, both_orders=True),
        mode=config.mode,
        deadline_s=config.timeout_ms / 1000,
        log=log,
    )


async def serve(
    config: GateConfig,
    *,
    topology: Topology = TOPOLOGY,
    model_config: ModelConfig | None = None,
    scrubber: Scrubber | None = None,
    install_signals: bool = True,
    opinion_dir: Path | None = None,
) -> int:
    """Run the gate until SIGTERM/SIGINT. 0 after a clean stop, 1 if the loop failed or the
    stop overran. Setup errors raise: ``ConfigError``, ``GateNotProvisionedError``, connection
    and scrubber-load errors (the CLI maps them to exit codes)."""
    model_config = model_config or ModelConfig()
    check_timing(
        config.tick_interval_s,
        config.request_timeout_s,
        topology,
        model_config,
        decide_wait_ms=config.second_opinion.decide_wait_ms if config.second_opinion else 0,
    )
    if scrubber is None:
        from seesaw.privacy.scrubber import GitleaksScrubber

        scrubber = GitleaksScrubber()

    nc = await connect(config)
    code = 0
    opinions = OpinionLog(opinion_dir or support_dir() / SECOND_OPINION_DIR)
    second = second_opinion(config.second_opinion, opinions)
    if second is not None:
        SECOND_OPINION(log, mode=second.mode)
    try:
        ports = await nats_ports(nc, topology, request_timeout_s=config.request_timeout_s)
        opinions.prune()  # in every mode: ``off`` must not keep old logs for good
        clock = SystemClock()
        gate = GateService(
            model=DispositionModel(
                second or HeuristicAnswerer(),
                model_config,
                second_opinion=lambda: second.last_opinion if second is not None else None,
            ),
            store=ports.store,
            publisher=ports.publisher,
            scrubber=scrubber,
            crops=ports.crops,
            clock=clock,
        )
        runner = GateRunner(
            gate=gate,
            source=ports.source,
            health=ports.health,
            clock=clock,
            config=LoopConfig(
                tick_interval_s=config.tick_interval_s,
                heartbeat_interval_s=config.heartbeat_interval_s,
                fetch_batch=config.fetch_batch,
            ),
            version=__version__,
            stats=lambda: {"reconnects": int(nc.stats["reconnects"])},
            extra_counters=second.counters if second is not None else None,
        )
        code = await _run(runner, config, topology, scrubber.version, install_signals)
    finally:
        if second is not None:
            second.close()
        await close(nc)
    STOPPED(log, code=code)
    return code


async def close(nc: Client) -> None:
    """Flush (acks, naks, the last heartbeat), then close at once.

    Never ``drain()`` a connection holding a pull subscription: nats-py's drain waits for a
    pending-queue join that pull subscriptions never complete, so it always runs into its
    30 s timeout. Observed in G4: during that stall a nak'd event was redelivered into the
    draining subscription and never read; under the scaled test topology (raw ``max_age``
    20 s) it then aged out of the stream (server advisory "Unacknowledged message was
    deleted"). With the default 1 h ``max_age`` that is a 30 s stall, past the shutdown
    bound, rather than a loss. Closing promptly hands any unread delivery back after
    ``ack_wait``.
    """
    try:
        await asyncio.wait_for(nc.flush(), FLUSH_TIMEOUT_S)
    except Exception as exc:
        NATS_ERROR(log, error=type(exc).__name__, repeats=0)
    await nc.close()


async def _run(
    runner: GateRunner,
    config: GateConfig,
    topology: Topology,
    scrubber_version: str,
    install_signals: bool,
) -> int:
    loop = asyncio.get_running_loop()
    signals = (signal.SIGTERM, signal.SIGINT) if install_signals else ()
    for sig in signals:
        loop.add_signal_handler(sig, runner.stop)
    STARTED(
        log,
        version=__version__,
        stream=topology.gate.stream,
        durable=topology.gate.durable,
        scrubber=scrubber_version,
    )
    run = asyncio.create_task(runner.run())
    stop = asyncio.create_task(runner.wait_stop_requested())
    try:
        await asyncio.wait({run, stop}, return_when=asyncio.FIRST_COMPLETED)
        if not run.done():
            try:
                await asyncio.wait_for(run, config.shutdown_timeout_s)  # cancels on timeout
            except TimeoutError:
                SHUTDOWN_TIMEOUT(log, timeout_s=config.shutdown_timeout_s)
                return 1
        run.result()  # re-raises a loop failure
        return 0
    except Exception as exc:
        FAILED(log, error=type(exc).__name__)
        return 1
    finally:
        stop.cancel()
        for sig in signals:
            loop.remove_signal_handler(sig)
