"""``seesaw`` command line: provision | account-config | gate (DESIGN 8, 9) | capture (K9) |
sidecar (J1 S3) | second-opinion (J1 S4) | peek (dev, K6)."""

from __future__ import annotations

import argparse
import asyncio
import os
import random
import sys
from collections.abc import Sequence

DEFAULT_URL = "nats://127.0.0.1:4222"
"""Loopback by address, not ``localhost`` (DESIGN 9.3)."""

EXIT_OK = 0
EXIT_START = 1
"""A start-up or run failure (rules, connect, AppKit, a stop overrun); stderr names the type."""
EXIT_CONFIG = 2
"""A ``ConfigError``: a bad ``capture.toml`` or argument."""
EXIT_PASSWORD = 3
"""``seesaw capture``: no password in the environment and ``fnox get`` failed."""


async def _provision(url: str) -> int:
    import nats

    from seesaw.nats.accounts import GATE
    from seesaw.nats.provision import ProvisionError, provision

    password = os.environ.get(GATE.auth_env)
    if not password:
        print(f"seesaw provision: set {GATE.auth_env} (e.g. via fnox exec)", file=sys.stderr)
        return 2
    nc = await nats.connect(
        url,
        user=GATE.name,
        password=password,
        inbox_prefix=GATE.inbox_prefix,
        allow_reconnect=False,
        connect_timeout=5,
    )
    try:
        changes = await provision(nc.jetstream())
    except ProvisionError as e:
        print(f"seesaw provision: {e}", file=sys.stderr)
        return 1
    finally:
        await nc.close()
    for c in changes:
        detail = f" ({', '.join(c.fields)})" if c.fields else ""
        print(f"{c.action:9} {c.kind:12} {c.name}{detail}")
    return 0


def _gate(url: str | None, log_level: str | None = None) -> int:
    import logging

    from seesaw.gate.app import serve
    from seesaw.gate.config import ConfigError, GateConfig
    from seesaw.gate.nats_ports import GateNotProvisionedError
    from seesaw.log import output_handler, resolve_level

    try:
        config = GateConfig.from_env(os.environ, url=url)
        level = resolve_level(log_level, os.environ, None)  # the gate has no config file
    except ValueError as e:  # ConfigError is one
        print(f"seesaw gate: {e}", file=sys.stderr)
        return 2
    handler = output_handler(os.environ)  # SEESAW_LOG_FILE: rotated file, else stderr
    logger = logging.getLogger("seesaw")
    logger.addHandler(handler)
    previous = logger.level
    logger.setLevel(level)
    try:
        return asyncio.run(serve(config))
    except ConfigError as e:
        print(f"seesaw gate: {e}", file=sys.stderr)
        return 2
    except GateNotProvisionedError as e:
        print(f"seesaw gate: {e}", file=sys.stderr)
        return 1
    except Exception as e:  # connection refused, auth, a corrupt scrubber rule file, ...
        print(f"seesaw gate: cannot start ({type(e).__name__})", file=sys.stderr)
        return 1
    finally:
        logger.removeHandler(handler)
        handler.close()
        logger.setLevel(previous)


def _fetch_capture_password(fnox_path: str | None) -> str:
    """``fnox get SEESAW_NATS_CAPTURE_PASSWORD`` (owner decision 1); module attributes are
    read at call time, so tests can point them at fakes."""
    from seesaw import fnox
    from seesaw.nats.accounts import CAPTURE

    return fnox.fnox_get(
        CAPTURE.auth_env, fnox=fnox_path or fnox.DEFAULT_FNOX, timeout_s=fnox.FETCH_TIMEOUT_S
    )


def _capture(
    config_path: str | None,
    url: str | None,
    *,
    wait_for_nats: bool = False,
    log_level: str | None = None,
) -> int:
    import logging
    from pathlib import Path

    from seesaw.capture import app
    from seesaw.capture.config import ConfigError, default_path, load
    from seesaw.fnox import PasswordUnavailable
    from seesaw.log import output_handler, resolve_level

    path = Path(config_path) if config_path else default_path()
    try:
        config = load(path, os.environ, url=url, fetch=_fetch_capture_password)
    except ConfigError as e:
        print(f"seesaw capture: {e}", file=sys.stderr)
        return EXIT_CONFIG
    except PasswordUnavailable as e:
        print(f"seesaw capture: password unavailable ({e.cause})", file=sys.stderr)
        return EXIT_PASSWORD
    try:
        level = resolve_level(log_level, os.environ, config.log_level)
    except ValueError as e:
        print(f"seesaw capture: {e}", file=sys.stderr)
        return EXIT_CONFIG
    handler = output_handler(os.environ)  # SEESAW_LOG_FILE: rotated file, else stderr
    logger = logging.getLogger("seesaw")
    logger.addHandler(handler)
    previous = logger.level
    logger.setLevel(level)
    try:
        deps = app.CaptureDeps(config_path=path, wait_for_nats=wait_for_nats)
        return app.run_capture(config, deps)
    except Exception as e:  # a corrupt scrubber rule file, connection refused, auth, AppKit
        print(f"seesaw capture: cannot start ({type(e).__name__})", file=sys.stderr)
        return 1
    finally:
        logger.removeHandler(handler)
        handler.close()
        logger.setLevel(previous)


def _resolve_url(url: str | None) -> str:
    """Issue #48: ``--url``, then ``SEESAW_NATS_URL``, then capture.toml; only the winner is
    read. Loopback only (NFR-S1: never send a password off this Mac); raises ``ConfigError``."""
    from seesaw.capture.config import default_path, read_settings
    from seesaw.settings import NATS_URL_ENV, resolve_nats_url

    file_url: str | None = None
    if url is None and not os.environ.get(NATS_URL_ENV, ""):
        try:
            file_url = read_settings(default_path()).nats.url
        except Exception:  # the doctor's config check reports it; use the default meanwhile
            file_url = None
    return resolve_nats_url(url, os.environ, file_url)


def _fnox_secret(name: str, fnox_path: str | None) -> str:
    from seesaw import fnox

    return fnox.fnox_get(name, fnox=fnox_path or fnox.DEFAULT_FNOX, timeout_s=fnox.FETCH_TIMEOUT_S)


def _doctor(*, as_json: bool, wait_s: float | None, url: str | None) -> int:
    """AC7.1. Read-only; publishes nothing. Log in as seesaw-gate and seesaw-capture with
    the passwords in the environment (``fnox exec -- seesaw doctor``) or from ``fnox get``."""
    from pathlib import Path

    from seesaw.capture.config import ConfigError
    from seesaw.doctor import DoctorDeps, run_doctor
    from seesaw.doctor.bus import connector
    from seesaw.doctor.probes import (
        LocalSidecar,
        MacCodeSigning,
        MacKeychain,
        MacLaunchd,
        MacSecureInput,
    )
    from seesaw.privacy.scrubber import GitleaksScrubber
    from seesaw.sidecar.model import models_dir

    try:
        url = _resolve_url(url)
    except ConfigError as e:
        print(f"seesaw doctor: {e}", file=sys.stderr)
        return EXIT_CONFIG

    deps = DoctorDeps(
        home=Path.home(),
        env=os.environ,
        codesign=MacCodeSigning(),
        launchd=MacLaunchd(uid=os.getuid()),
        keychain=MacKeychain(),
        secure_input=MacSecureInput(),
        sidecar=LocalSidecar(models_dir()),
        connect=connector(url),
        secret=_fnox_secret,
        scrubber=GitleaksScrubber,
        wait_s=wait_s,
    )
    report = run_doctor(deps)
    print(report.render_json() if as_json else report.render_text(), end="")
    return report.exit_code


def _init_config(config_path: str | None) -> int:
    from pathlib import Path

    from seesaw.capture.config import create_default, default_path

    path = Path(config_path) if config_path else default_path()
    created = create_default(path)
    print(f"{'created' if created else 'exists '} {path}")
    return EXIT_OK


def _apps(args: argparse.Namespace) -> int:
    """DESIGN 5.2: the known-apps list. Exit 2 on a bad value or a bad list."""
    from pathlib import Path

    from seesaw import apps
    from seesaw.capture.config import default_path, read_settings
    from seesaw.privacy import known_apps
    from seesaw.settings import ConfigError

    config = Path(args.config) if args.config else default_path()
    path = config.with_name(known_apps.FILE_NAME)
    try:
        denylist = read_settings(config).denylist()
        if args.action == "set":
            change = apps.set_app(path, args.bundle_id, role=args.role, policy=args.policy)
            app, before = change.after, change.before
            print(f"{'updated' if before else 'added  '} {app.bundle_id} policy={app.policy}")
            was_ignored = before is not None and before.policy == known_apps.IGNORE
            if app.bundle_id in denylist:
                if app.policy == known_apps.CAPTURE:
                    print("no effect: this app is on the denylist, so it is never captured")
            elif app.policy == known_apps.IGNORE and not was_ignored:
                print(
                    "a running capture applies this within 2 s; events already published stay "
                    "until they expire"
                )
            elif app.policy == known_apps.CAPTURE and was_ignored:
                print("restart capture for this to take effect")
            return EXIT_OK
        known = apps.current(path)
        if args.action == "new":
            log = Path(args.log) if args.log else apps.default_log()
            found = apps.new_apps(log, known or known_apps.KnownApps(), denylist)
            print("\n".join(found) or f"no new apps in {log}")
            return EXIT_OK
    except ConfigError as e:
        print(f"seesaw apps: {e}", file=sys.stderr)
        return EXIT_CONFIG
    if known is None:
        print(f"no known-apps list at {path}")
        return EXIT_OK
    for app in known.apps:
        note = ""
        if app.policy == known_apps.CAPTURE and app.bundle_id in denylist:
            note = "  (on the denylist: never captured)"
        role = f"{app.role} ({app.source})" if app.role else "-"
        print(f"{app.policy:<8} {app.bundle_id}  {role}{note}")
    return EXIT_OK


def _sidecar(action: str, llama_server: str | None) -> int:
    """julia-eval DESIGN 9.3.1. ``run`` becomes ``llama-server`` and does not return."""
    from seesaw.sidecar import fetch, model, serve

    models = model.models_dir()
    try:
        if action == "run":
            serve.run(models, llama_server or serve.DEFAULT_LLAMA_SERVER, os.environ)
            return EXIT_OK
        print("seesaw sidecar: checking the model file (the first download is large)", flush=True)
        got = fetch.fetch(models, os.environ, fetch.HfHub())
    except (model.SidecarError, OSError) as e:
        why = str(e) if isinstance(e, model.SidecarError) else type(e).__name__
        print(f"seesaw sidecar: {why}", file=sys.stderr)
        return EXIT_START
    print(f"{'fetched' if got.downloaded else 'exists '} {got.lock.alias}")
    return EXIT_OK


def _second_opinion(
    action: str,
    *,
    raw_id: str | None = None,
    verdict: str | None = None,
    show_marked: bool = False,
    limit: int = 20,
    url: str | None = None,
    shuffle: bool = False,
) -> int:
    """julia-eval DESIGN 9.6. ``review`` reads payloads as seesaw-consumer (get only)."""
    import time

    from seesaw import review
    from seesaw.fnox import PasswordUnavailable
    from seesaw.gate.second_log import read
    from seesaw.nats.accounts import CONSUMER
    from seesaw.review import kv
    from seesaw.settings import ConfigError

    name = "seesaw second-opinion"
    directory = review.default_dir()
    now_ms = int(time.time() * 1000)
    try:
        lines = read(directory)
        marks = review.read_marks(directory)
        if action == "summary":
            print(review.summarize(lines, marks), end="")
            return EXIT_OK
        if action == "mark":
            found = [x for x in review.disagreements(lines) if x["raw_id"] == raw_id]
            if not found:
                print(f"{name}: {raw_id}: not a disagreement in the log", file=sys.stderr)
                return EXIT_CONFIG
            review.add_mark(directory, found[-1], str(verdict), now_ms=now_ms)
            print(f"marked {raw_id} {verdict}")
            return EXIT_OK
    except OSError as e:
        print(f"{name}: cannot read or write {directory} ({type(e).__name__})", file=sys.stderr)
        return EXIT_START
    todo = [x for x in review.disagreements(lines) if show_marked or x["raw_id"] not in marks]
    if not todo:
        print("No disagreements to review.")
        return EXIT_OK
    try:
        url = _resolve_url(url)
    except ConfigError as e:
        print(f"{name}: {e}", file=sys.stderr)
        return EXIT_CONFIG
    password = os.environ.get(CONSUMER.auth_env, "")
    if not password:
        try:
            password = _fnox_secret(CONSUMER.auth_env, None)
        except PasswordUnavailable as e:
            print(f"{name}: password unavailable ({e.cause})", file=sys.stderr)
            return EXIT_PASSWORD

    async def show() -> str:
        async with kv.open_payloads(url, CONSUMER, password) as payloads:
            return await review.render_review(
                lines,
                marks,
                payloads,
                now_ms=now_ms,
                show_marked=show_marked,
                limit=limit,
                rng=random.Random() if shuffle else None,  # noqa: S311 (an order, not a secret)
            )

    try:
        print(asyncio.run(show()), end="")
    except Exception as e:  # refused, auth, no bucket, timeout: the type only, never a value
        print(f"{name}: cannot read payloads ({type(e).__name__})", file=sys.stderr)
        return EXIT_START
    return EXIT_OK


def _account_config() -> int:
    from seesaw.nats.accounts import USERS, render_accounts

    print(render_accounts({u.name: f"<bcrypt hash of {u.auth_env}>" for u in USERS}))
    return 0


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return value


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="seesaw")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("provision", help="create or update the SEESAW streams, KV, Object Store")
    p.add_argument("--url", default=None, help="NATS URL (default: $SEESAW_NATS_URL)")
    sub.add_parser("account-config", help="print the SEESAW account block for nats-server.conf")
    g = sub.add_parser("gate", help="run the gate (raw events -> payloads + memos) until SIGTERM")
    g.add_argument("--url", default=None, help="NATS URL (default: $SEESAW_NATS_URL)")
    g.add_argument(
        "--log-level",
        default=None,
        help="debug, info, warning or error (default: $SEESAW_LOG_LEVEL, else info)",
    )
    c = sub.add_parser("capture", help="run capture (AX -> raw events on NATS) until SIGTERM")
    c.add_argument(
        "--config",
        default=None,
        help="capture.toml (default: ~/Library/Application Support/SeeSaw/capture.toml)",
    )
    c.add_argument(
        "--url", default=None, help="NATS URL (default: $SEESAW_NATS_URL, then [nats] url)"
    )
    c.add_argument(
        "--log-level",
        default=None,
        help="debug, info, warning or error "
        "(default: $SEESAW_LOG_LEVEL, else [log] level in the config, else info)",
    )
    c.add_argument(
        "--wait-for-nats",
        action="store_true",
        help="retry the first connect forever (capped backoff) instead of exiting 1; "
        "what the LaunchAgent runs, since NATS may start after capture at login",
    )
    d = sub.add_parser(
        "doctor",
        help="check signing, TCC, NATS, LaunchAgents and config (read-only; exit 1 on FAIL)",
    )
    d.add_argument("--json", action="store_true", help="JSON instead of the checklist")
    d.add_argument(
        "--wait",
        type=float,
        default=None,
        help="seconds to listen for heartbeats (default: one interval plus 5)",
    )
    d.add_argument(
        "--url", default=None, help="NATS URL (default: $SEESAW_NATS_URL, then [nats] url)"
    )
    i = sub.add_parser(
        "init-config",
        help="create capture.toml (mode 600, defaults, crops off) unless it exists",
    )
    i.add_argument("--config", default=None, help="path (default: the capture default)")
    k = sub.add_parser(
        "peek",
        help="dev: capture the frontmost app once and print it (never publishes)",
    )
    k.add_argument(
        "--delay",
        type=float,
        default=3.0,
        help="seconds to wait first, to switch to the app to capture (default 3)",
    )
    ap = sub.add_parser(
        "apps", help="the known-apps list: what each app is for, and what to ignore"
    )
    ap.add_argument("--config", default=None, help="capture.toml path; the list is beside it")
    does = ap.add_subparsers(dest="action", required=True)
    does.add_parser("list", help="show the entries")
    nw = does.add_parser("new", help="show apps capture has seen that have no entry")
    nw.add_argument("--log", default=None, help="capture log (default: ~/Library/Logs/SeeSaw)")
    st = does.add_parser("set", help="add or change an entry; what is not given stays")
    st.add_argument("bundle_id")
    st.add_argument("--role", default=None, help="what the app is for (1 to 60 characters)")
    st.add_argument("--policy", default=None, choices=("capture", "ignore"))
    s = sub.add_parser("sidecar", help="the optional local model behind the second opinion")
    actions = s.add_subparsers(dest="action", required=True)
    actions.add_parser(
        "fetch",
        help="download the pinned model file and check its sha256 (another model: "
        "$SEESAW_SIDECAR_HF_REPO and $SEESAW_SIDECAR_HF_FILE)",
    )
    r = actions.add_parser("run", help="check the model file, then become llama-server")
    r.add_argument(
        "--llama-server",
        default=None,
        help="absolute path (default: /opt/homebrew/bin/llama-server)",
    )
    o = sub.add_parser(
        "second-opinion", help="review where the model and the rules disagreed (shadow -> on)"
    )
    steps = o.add_subparsers(dest="action", required=True)
    rv = steps.add_parser(
        "review", help="list unmarked disagreements with their text, while the payload lives"
    )
    rv.add_argument("--all", action="store_true", help="also list the ones already marked")
    rv.add_argument("--limit", type=_positive, default=20, help="how many to show (default 20)")
    rv.add_argument(
        "--shuffle",
        action="store_true",
        help="random order, so one session samples across apps instead of one burst",
    )
    rv.add_argument(
        "--url", default=None, help="NATS URL (default: $SEESAW_NATS_URL, then [nats] url)"
    )
    mk = steps.add_parser("mark", help="record which label was right for one disagreement")
    mk.add_argument("raw_id", help="the id review printed")
    mk.add_argument("verdict", choices=("rules", "model", "both", "neither"))
    steps.add_parser("summary", help="counts, latency, and McNemar on the marks")
    args = parser.parse_args(argv)
    if args.command == "second-opinion":
        return _second_opinion(
            args.action,
            raw_id=getattr(args, "raw_id", None),
            verdict=getattr(args, "verdict", None),
            show_marked=getattr(args, "all", False),
            limit=getattr(args, "limit", 20),
            url=getattr(args, "url", None),
            shuffle=getattr(args, "shuffle", False),
        )
    if args.command == "apps":
        return _apps(args)
    if args.command == "sidecar":
        return _sidecar(args.action, getattr(args, "llama_server", None))
    if args.command == "peek":
        from seesaw.capture.peek import run as peek

        return peek(args.delay)
    if args.command == "provision":
        from seesaw.settings import ConfigError, resolve_nats_url

        try:  # issue #48: --url, then SEESAW_NATS_URL, then the default
            url = resolve_nats_url(args.url, os.environ, None)
        except ConfigError as e:
            print(f"seesaw provision: {e}", file=sys.stderr)
            return EXIT_CONFIG
        return asyncio.run(_provision(url))
    if args.command == "gate":
        return _gate(args.url, args.log_level)
    if args.command == "doctor":
        return _doctor(as_json=args.json, wait_s=args.wait, url=args.url)
    if args.command == "init-config":
        return _init_config(args.config)
    if args.command == "capture":
        return _capture(
            args.config, args.url, wait_for_nats=args.wait_for_nats, log_level=args.log_level
        )
    return _account_config()
