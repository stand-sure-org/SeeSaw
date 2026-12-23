"""``seesaw doctor``: every check, in checklist order (AC7.1; PLAN K9b; external review folded).

Sources, one per fact:

- the config file: ``capture.read_settings`` (mode, owner, schema, loopback URL), as capture
  would read it; the scrubber: ``GitleaksScrubber()`` as capture builds it;
- the LaunchAgents: the installed plists (``plistlib``) and ``launchctl print`` (``Launchd``);
- the bundle: found through the installed capture plist's program (never searched for), its
  ``Info.plist``, and ``codesign`` (``CodeSigning``);
- signing prerequisites (S1): the keychain, only when ``SEESAW_SIGN_IDENTITY`` is set;
- the second opinion: the mode and URL in the installed gate plist, read as the gate would;
  when not ``off``, the sidecar's plist, model file and model list (``Sidecar``);
- credentials: the environment, else ``fnox get`` as the LaunchAgent runs it (from ``/``);
  never shown;
- NATS: a login as ``seesaw-capture`` (connect and close, nothing else) and as
  ``seesaw-gate``, which reads the topology (``provision.inspect``) and listens for both
  heartbeats (the only user that may subscribe to them). The bus port cannot publish;
- TCC (Accessibility, Screen Recording): **only** from capture's heartbeat
  (``permission_missing``). The grants belong to the signed bundle, so this terminal's own
  answer would say nothing about them;
- secure input: the session-wide state and its holder (``SecureInputProbe``).
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import plistlib
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from seesaw import __version__
from seesaw.capture.config import CaptureSettings, read_settings, resolve_capture_heartbeat
from seesaw.doctor.ports import (
    AgentState,
    Bus,
    BusConnector,
    CodeSigning,
    Keychain,
    Launchd,
    SecretSource,
    SecureInputProbe,
    Sidecar,
    Signature,
)
from seesaw.doctor.report import Check, Report, Status
from seesaw.fnox import PasswordUnavailable
from seesaw.gate.config import SecondOpinionConfig
from seesaw.nats.accounts import CAPTURE, GATE, User
from seesaw.nats.topology import HEALTH_CAPTURE, HEALTH_GATE
from seesaw.settings import ConfigError
from seesaw.sidecar.model import SidecarError
from seesaw.sidecar.serve import check_llama_server

GATE_LABEL = "com.standsure.seesaw.gate"
CAPTURE_LABEL = "com.standsure.seesaw.capture"
SIDECAR_LABEL = "com.standsure.seesaw.sidecar"
BUNDLE_ID = "com.standsure.seesaw.capture"
RELAXING_ENTITLEMENTS = (
    "com.apple.security.cs.allow-unsigned-executable-memory",
    "com.apple.security.cs.disable-library-validation",
)
SIGN_IDENTITY_ENV = "SEESAW_SIGN_IDENTITY"
GATE_HEARTBEAT_S = 30.0
"""The gate's default interval (``GateConfig.heartbeat_interval_s``; its plist sets none)."""
HEARTBEAT_SLACK_S = 5.0
CAPTURE_COUNTERS = ("scrub_error", "publish_error")
GATE_COUNTERS = ("scrub_failure",)
_BUNDLE_EXE = re.compile(r"(.+\.app)/Contents/MacOS/[^/]+")
_LAUNCHER = re.compile(r"(.+\.app)/Contents/MacOS/cygnus-launcher")
"""pyxis's launcher (packaging/pyxis): it execs ``CygnusLaunch.arguments`` from its app."""
_QUIET_EXITS = (None, "0", "(never exited)")
INSTALL = "scripts/seesaw-agents.sh install"
AX_PANE = (
    "System Settings > Privacy & Security > Accessibility (macOS 27: Device Control and Data "
    "Access)"
)


@dataclass(frozen=True, slots=True)
class DoctorDeps:
    home: Path
    env: Mapping[str, str]
    codesign: CodeSigning
    launchd: Launchd
    keychain: Keychain
    secure_input: SecureInputProbe
    sidecar: Sidecar
    connect: BusConnector
    secret: SecretSource
    scrubber: Callable[[], object]
    wait_s: float | None = None
    """How long to listen for heartbeats; None: one interval plus slack."""
    version: str = __version__


def run_doctor(deps: DoctorDeps) -> Report:
    d = _Doctor(deps)
    d.run()
    return Report(tuple(d.checks))


class _Doctor:
    def __init__(self, deps: DoctorDeps) -> None:
        self.deps = deps
        self.checks: list[Check] = []
        self.uid = os.getuid()
        self.settings: CaptureSettings | None = None
        self.autostart = False

    def add(self, name: str, status: Status, detail: str) -> None:
        self.checks.append(Check(name, status, detail))

    def run(self) -> None:
        self.config()
        self.env_layer()
        self.scrubber()
        gate_plist = self.agent(GATE_LABEL, capture=False)
        capture_plist = self.agent(CAPTURE_LABEL, capture=True)
        self.e1(capture_plist)
        self.second_opinion(gate_plist)
        self.bundle(capture_plist)
        self.signing_prereqs()
        passwords = {u.name: self.credentials(u) for u in (GATE, CAPTURE)}
        asyncio.run(self.nats(passwords))
        self.secure_input()

    # --- config ---------------------------------------------------------------------------

    @property
    def config_path(self) -> Path:
        return self.deps.home / "Library" / "Application Support" / "SeeSaw" / "capture.toml"

    def config(self) -> None:
        path = self.config_path
        if not os.path.lexists(path):
            self.settings = CaptureSettings()
            self.add(
                "config.file",
                Status.WARN,
                f"{path} missing: capture runs on defaults (create it: seesaw init-config)",
            )
            return
        try:
            self.settings = read_settings(path, missing_ok=False)
        except ConfigError as exc:
            self.add("config.file", Status.FAIL, f"{exc} (capture would exit 2)")
            return
        crops = "enabled" if self.settings.crops.enabled else "disabled"
        self.add("config.file", Status.OK, f"{path}: mode 600, yours, valid; crops {crops}")
        web = sorted(b for b, a in self.settings.adapter_overrides if a == "generic-web")
        if web:  # issue #44: an owner-accepted risk, so a WARN, not a FAIL
            self.add(
                "config.generic_web",
                Status.WARN,
                f"routed to generic-web by override: {', '.join(web)}. generic-web has no "
                "private-window check: if any of these is a browser, its private windows are "
                "captured as text (scrubbed); it gets no crops",
            )

    def env_layer(self) -> None:
        """Issue #48: capture's environment layer, checked on its own, with or without a
        valid file (PR #53 re-review). A bad value is named, never echoed."""
        file_s = (self.settings or CaptureSettings()).nats.heartbeat_s
        try:
            resolve_capture_heartbeat(self.deps.env, file_s)
        except ConfigError as exc:
            self.add("config.env", Status.FAIL, f"{exc} (capture would exit 2)")

    def scrubber(self) -> None:
        try:
            self.deps.scrubber()
        except Exception as exc:
            self.add(
                "config.scrubber",
                Status.FAIL,
                f"the gitleaks rules do not load ({type(exc).__name__})",
            )
            return
        self.add("config.scrubber", Status.OK, "the gitleaks rules compile")

    # --- LaunchAgents ---------------------------------------------------------------------

    def plist(self, label: str) -> tuple[Path, dict[str, Any] | None, str]:
        path = self.deps.home / "Library" / "LaunchAgents" / f"{label}.plist"
        try:
            with path.open("rb") as f:
                doc = plistlib.load(f)
        except FileNotFoundError:
            return path, None, f"{path} missing: run {INSTALL}"
        except Exception as exc:
            return path, None, f"{path} unreadable ({type(exc).__name__})"
        if not isinstance(doc, dict):
            return path, None, f"{path} is not a plist dictionary"
        return path, doc, ""

    def agent(self, label: str, *, capture: bool) -> dict[str, Any] | None:
        name = "launchd.capture" if capture else "launchd.gate"
        _, doc, problem = self.plist(label)
        if doc is None:
            self.add(name, Status.FAIL, problem)
            return None
        if capture:
            self.autostart = doc.get("RunAtLoad") is True
            program = _launched(doc)  # what launchd runs, not what a wrapper would exec
            if (
                not _BUNDLE_EXE.fullmatch(program)
                or _LAUNCHER.fullmatch(program)
                or "fnox" in program
            ):
                self.add(
                    name,
                    Status.FAIL,
                    f"the program must be the bundle executable (TCC stays with the "
                    f"bundle), not {program or 'nothing'}",
                )
                return doc
        else:
            args, problem = _command(doc)
            if problem:
                self.add(name, Status.FAIL, problem)
                return doc
            if not args or args[-1] != "gate":
                self.add(name, Status.FAIL, "ProgramArguments must end in `seesaw gate`")
                return doc
        try:
            state = self.deps.launchd.state(label)
        except Exception as exc:
            self.add(name, Status.FAIL, f"launchctl print failed ({type(exc).__name__})")
            return doc
        self.agent_state(name, label, state, capture=capture)
        return doc

    def agent_state(self, name: str, label: str, state: AgentState, *, capture: bool) -> None:
        target = f"gui/{self.uid}/{label}"
        if not state.loaded:
            self.add(name, Status.FAIL, f"not loaded: run {INSTALL} --load")
            return
        history = ""
        if state.last_exit not in _QUIET_EXITS:
            history = f"; last exit code {state.last_exit}, {state.runs} runs"
        if state.state == "running":
            status = Status.WARN if history else Status.OK
            self.add(name, status, f"running (pid {state.pid}){history}")
        elif capture and not self.autostart:
            self.add(
                name,
                Status.WARN,
                f"loaded, not running (E1 pending): start it once with "
                f"`launchctl kickstart {target}`{history}",
            )
        else:
            self.add(name, Status.FAIL, f"loaded but {state.state or 'not running'}{history}")

    def e1(self, capture_plist: dict[str, Any] | None) -> None:
        if capture_plist is None:
            self.add("launchd.e1", Status.INFO, "no capture plist")
            return
        run_at_load = capture_plist.get("RunAtLoad")
        keep_alive = capture_plist.get("KeepAlive")
        if run_at_load is None and keep_alive is None:
            self.add(
                "launchd.e1",
                Status.WARN,
                "E1 pending: capture auto-start is off (no RunAtLoad, no KeepAlive); after "
                f"E1: {INSTALL} --load --enable-capture-autostart",
            )
        elif run_at_load is True and keep_alive == {"Crashed": True}:
            self.add("launchd.e1", Status.OK, "capture auto-start on; KeepAlive Crashed only")
        else:
            self.add(
                "launchd.e1",
                Status.FAIL,
                "capture KeepAlive must be {Crashed: true} only, with RunAtLoad (a config "
                "error must never restart in a loop)",
            )

    # --- the second opinion (julia-eval DESIGN 9.3.1) ------------------------------------------

    def second_opinion(self, gate_plist: dict[str, Any] | None) -> None:
        name = "second_opinion.mode"
        if gate_plist is None:
            self.add(name, Status.INFO, "no gate plist")
            return
        env = gate_plist.get("EnvironmentVariables") or {}
        try:
            config = SecondOpinionConfig.from_env(env)
        except ConfigError as exc:
            self.add(name, Status.FAIL, f"{exc} (the gate would exit 2)")
            return
        path, plist, problem = self.plist(SIDECAR_LABEL)
        if config is None:
            if os.path.lexists(path):
                self.add(
                    name,
                    Status.WARN,
                    f"off, but the sidecar is installed: run {INSTALL} --load (to use it) or "
                    f"{INSTALL} --load --no-second-opinion (to remove it)",
                )
            else:
                self.add(name, Status.INFO, "off: the gate asks no model")
            return
        self.add(name, Status.OK, f"{config.mode}: the gate asks the sidecar about unsure labels")
        self.sidecar_agent(plist, problem)
        locked = self.sidecar_model()
        self.sidecar_server(config.url, locked)

    def sidecar_agent(self, plist: dict[str, Any] | None, problem: str) -> None:
        name = "launchd.sidecar"
        if plist is None:
            self.add(name, Status.FAIL, problem)
            return
        args, problem = _command(plist)
        if problem:
            self.add(name, Status.FAIL, problem)
            return
        if args[1:4] != ["sidecar", "run", "--llama-server"] or len(args) != 5:
            self.add(name, Status.FAIL, "ProgramArguments must be `seesaw sidecar run ...`")
            return
        try:
            check_llama_server(args[4])
        except SidecarError as exc:  # the likely reason it is not running, so it goes first
            self.add(name, Status.FAIL, str(exc))
            return
        try:
            state = self.deps.launchd.state(SIDECAR_LABEL)
        except Exception as exc:
            self.add(name, Status.FAIL, f"launchctl print failed ({type(exc).__name__})")
            return
        self.agent_state(name, SIDECAR_LABEL, state, capture=False)

    def sidecar_model(self) -> str | None:
        name = "sidecar.model"
        try:
            alias = self.deps.sidecar.locked_model()
        except Exception as exc:
            why = str(exc) if isinstance(exc, SidecarError) else type(exc).__name__
            self.add(name, Status.FAIL, f"{why} (the sidecar does not start; run {INSTALL} --load)")
            return None
        self.add(name, Status.OK, f"{alias}: the file matches its locked sha256")
        return alias

    def sidecar_server(self, url: str, locked: str | None) -> None:
        name = "sidecar.server"
        try:
            served = self.deps.sidecar.served_model(url)
        except Exception as exc:
            why = str(exc) if isinstance(exc, SidecarError) else type(exc).__name__
            self.add(name, Status.FAIL, f"no answer on the gate's URL: {why}")
            return
        if locked is not None and served != locked:
            self.add(
                name,
                Status.FAIL,
                f"serving {served}, not the installed {locked}: run {INSTALL} --load",
            )
            return
        self.add(name, Status.OK, f"answering as {served}")

    # --- the bundle -----------------------------------------------------------------------

    def bundle(self, capture_plist: dict[str, Any] | None) -> None:
        skipped = ("bundle.signature", "bundle.verify", "bundle.entitlements")
        app = self.app_path(capture_plist)
        if app is None:
            self.add("bundle.identity", Status.FAIL, "no capture bundle (see launchd.capture)")
            for n in skipped:
                self.add(n, Status.INFO, "skipped: no bundle")
            return
        if not self.identity(app):
            for n in skipped:
                self.add(n, Status.INFO, "skipped: no bundle")
            return
        try:
            sig = self.deps.codesign.inspect(app)
        except Exception as exc:
            self.add("bundle.signature", Status.FAIL, f"codesign failed ({type(exc).__name__})")
            self.add("bundle.verify", Status.INFO, "skipped: codesign failed")
            self.add("bundle.entitlements", Status.INFO, "skipped: codesign failed")
            return
        self.signature(sig)
        if sig.verified:
            self.add("bundle.verify", Status.OK, "codesign --verify --deep --strict: valid")
        else:
            self.add("bundle.verify", Status.FAIL, f"codesign --verify: {sig.verify_detail}")
        relaxed = [k for k in RELAXING_ENTITLEMENTS if sig.entitlements.get(k)]
        if relaxed:
            self.add("bundle.entitlements", Status.FAIL, f"relaxing entitlements on: {relaxed}")
        else:
            self.add("bundle.entitlements", Status.OK, "no relaxing entitlements")

    @staticmethod
    def app_path(capture_plist: dict[str, Any] | None) -> Path | None:
        if capture_plist is None:
            return None
        m = _BUNDLE_EXE.fullmatch(_launched(capture_plist))
        return Path(m[1]) if m else None

    def identity(self, app: Path) -> bool:
        info_path = app / "Contents" / "Info.plist"
        try:
            with info_path.open("rb") as f:
                info = plistlib.load(f)
        except Exception as exc:
            self.add("bundle.identity", Status.FAIL, f"{app}: no Info.plist ({type(exc).__name__})")
            return False
        bundle_id = info.get("CFBundleIdentifier")
        if bundle_id != BUNDLE_ID:
            self.add("bundle.identity", Status.FAIL, f"bundle id {bundle_id}, not {BUNDLE_ID}")
            return False
        if info.get("LSUIElement") is not True:
            self.add("bundle.identity", Status.FAIL, "LSUIElement is not true (no Dock icon)")
            return False
        version = info.get("CFBundleShortVersionString")
        if version != self.deps.version:
            self.add(
                "bundle.identity",
                Status.WARN,
                f"bundle {version}, seesaw CLI {self.deps.version}: rebuild and reinstall the app",
            )
            return True
        self.add("bundle.identity", Status.OK, f"{BUNDLE_ID} {version}, LSUIElement; {app}")
        return True

    def signature(self, sig: Signature) -> None:
        leaf = sig.authority[0] if sig.authority else None
        problems = []
        if sig.adhoc:
            problems.append("ad-hoc signed (a TCC grant would not survive a rebuild)")
        if sig.identifier != BUNDLE_ID:
            problems.append(f"identifier {sig.identifier}")
        if not (leaf or "").startswith("Developer ID Application"):
            problems.append(f"authority {leaf}, not Developer ID Application")
        if not sig.team_id:
            problems.append("no Team ID")
        if not sig.runtime:
            problems.append("hardened runtime off")
        facts = f"{leaf}; team {sig.team_id}; designated: {sig.requirement}"
        if problems:
            self.add("bundle.signature", Status.FAIL, "; ".join(problems) + f" ({facts})")
        else:
            self.add("bundle.signature", Status.OK, f"hardened runtime; {facts}")

    def signing_prereqs(self) -> None:
        if not self.deps.env.get(SIGN_IDENTITY_ENV):
            self.add(
                "signing.prereqs",
                Status.INFO,
                f"skipped: no {SIGN_IDENTITY_ENV} in the environment (a build-machine check)",
            )
            return
        try:
            p = self.deps.keychain.prereqs()
        except Exception as exc:
            self.add(
                "signing.prereqs", Status.WARN, f"keychain check failed ({type(exc).__name__})"
            )
            return
        problems = []
        if not p.g2_intermediate:
            problems.append("the Developer ID G2 intermediate is not in a keychain")
        if p.leaf_trust_override:
            problems.append(
                "a user trust setting overrides the Developer ID leaf (reset it to system "
                "defaults, or codesign fails with errSecInternalComponent)"
            )
        if problems:
            self.add("signing.prereqs", Status.WARN, "; ".join(problems))
        else:
            self.add("signing.prereqs", Status.OK, "G2 intermediate present; no leaf override")

    # --- credentials and NATS -----------------------------------------------------------------

    def credentials(self, user: User) -> str | None:
        name = f"credentials.{'gate' if user is GATE else 'capture'}"
        from_env = self.deps.env.get(user.auth_env, "")
        if from_env:
            self.add(name, Status.OK, f"{user.auth_env} from the environment")
            return from_env
        fnox = self.settings.fnox if self.settings is not None else None
        try:
            value = self.deps.secret(user.auth_env, fnox)
        except PasswordUnavailable as exc:
            self.add(name, Status.FAIL, f"{user.auth_env}: fnox get failed ({exc.cause})")
            return None
        except Exception as exc:
            self.add(name, Status.FAIL, f"{user.auth_env}: {type(exc).__name__}")
            return None
        self.add(name, Status.OK, f"{user.auth_env} from fnox get (as the LaunchAgent runs it)")
        return value

    @property
    def wait_s(self) -> float:
        if self.deps.wait_s is not None:
            return self.deps.wait_s
        capture_s = self.settings.nats.heartbeat_s if self.settings else GATE_HEARTBEAT_S
        # PR #53 review: the environment wins over the file (issue #48). A bad value: capture
        # itself would refuse to start, so the file's value is the best guess.
        with contextlib.suppress(ConfigError):
            capture_s = resolve_capture_heartbeat(self.deps.env, capture_s)
        return max(capture_s, GATE_HEARTBEAT_S) + HEARTBEAT_SLACK_S

    async def nats(self, passwords: dict[str, str | None]) -> None:
        await self.login_only(CAPTURE, passwords[CAPTURE.name])
        beats: dict[str, Any] | None = None
        pw = passwords[GATE.name]
        if pw is None:
            self.add("nats.gate", Status.FAIL, "skipped: no seesaw-gate password")
        else:
            try:
                bus = await self.deps.connect(GATE, pw)
            except Exception as exc:
                self.add("nats.gate", Status.FAIL, f"cannot log in ({type(exc).__name__})")
            else:
                self.add("nats.gate", Status.OK, "logged in as seesaw-gate")
                try:
                    beats = await self.read_bus(bus)
                finally:
                    await bus.close()
        if beats is None:
            if not any(c.name == "nats.topology" for c in self.checks):
                self.add("nats.topology", Status.FAIL, "skipped: no NATS connection")
            beats = {}
            self.add("heartbeat.gate", Status.FAIL, "skipped: no NATS connection")
            self.capture_heartbeat(None, reason="no NATS connection")
        else:
            self.gate_heartbeat(beats.get(HEALTH_GATE))
            self.capture_heartbeat(beats.get(HEALTH_CAPTURE), reason="")
        self.tcc(beats.get(HEALTH_CAPTURE))

    async def login_only(self, user: User, password: str | None) -> None:
        if password is None:
            self.add("nats.capture", Status.FAIL, "skipped: no seesaw-capture password")
            return
        try:
            bus = await self.deps.connect(user, password)
        except Exception as exc:
            self.add("nats.capture", Status.FAIL, f"cannot log in ({type(exc).__name__})")
            return
        await bus.close()
        self.add("nats.capture", Status.OK, "logged in as seesaw-capture (connect only)")

    async def read_bus(self, bus: Bus) -> dict[str, Any] | None:
        try:
            findings = await bus.topology()
        except Exception as exc:
            self.add("nats.topology", Status.FAIL, f"stream info failed ({type(exc).__name__})")
        else:
            missing = [f.name for f in findings if f.state == "missing"]
            drift = [f"{f.name} ({', '.join(f.fields)})" for f in findings if f.state == "drift"]
            if missing:
                self.add(
                    "nats.topology",
                    Status.FAIL,
                    f"missing: {', '.join(missing)} (run seesaw provision as seesaw-gate)",
                )
            elif drift:
                self.add(
                    "nats.topology",
                    Status.WARN,
                    f"drift: {'; '.join(drift)} (seesaw provision repairs it)",
                )
            else:
                self.add("nats.topology", Status.OK, f"{len(findings)} items as declared")
        try:
            return await bus.heartbeats((HEALTH_CAPTURE, HEALTH_GATE), self.wait_s)
        except Exception:
            return None

    def gate_heartbeat(self, doc: dict[str, Any] | None) -> None:
        if doc is None:
            self.add("heartbeat.gate", Status.FAIL, f"no gate heartbeat within {self.wait_s} s")
            return
        problems = self.beat_problems(doc, GATE_COUNTERS)
        if problems:
            self.add("heartbeat.gate", Status.WARN, "; ".join(problems))
        else:
            self.add("heartbeat.gate", Status.OK, f"running, version {doc.get('version')}")

    def capture_heartbeat(self, doc: dict[str, Any] | None, *, reason: str) -> None:
        if doc is None:
            why = reason or f"no capture heartbeat within {self.wait_s} s"
            if self.autostart or reason:
                self.add("heartbeat.capture", Status.FAIL, why)
            else:
                self.add(
                    "heartbeat.capture",
                    Status.WARN,
                    f"{why}: capture is not running (E1 pending); start it once with "
                    f"`launchctl kickstart gui/{self.uid}/{CAPTURE_LABEL}`",
                )
            return
        problems = self.beat_problems(doc, CAPTURE_COUNTERS)
        outbox = doc.get("outbox") or {}
        waiting = int(outbox.get("text", 0)) + int(outbox.get("visual", 0))
        if waiting:
            problems.append(f"outbox {waiting} (events waiting for NATS)")
        if problems:
            self.add("heartbeat.capture", Status.WARN, "; ".join(problems))
        else:
            self.add("heartbeat.capture", Status.OK, f"running, version {doc.get('version')}")

    @staticmethod
    def beat_problems(doc: dict[str, Any], counters: tuple[str, ...]) -> list[str]:
        problems = []
        if doc.get("status") != "running":
            problems.append(f"status {doc.get('status')}")
        seen = doc.get("counters") or {}
        problems += [f"{k} {seen[k]}" for k in counters if seen.get(k)]
        return problems

    # --- TCC (from the capture heartbeat only) -------------------------------------------------

    def tcc(self, doc: dict[str, Any] | None) -> None:
        unknown = Status.FAIL if self.autostart else Status.WARN
        why = "unknown: no capture heartbeat (TCC is read from capture, never this terminal)"
        missing = (doc or {}).get("permission_missing") or []
        if doc is None:
            self.add("tcc.accessibility", unknown, why)
        elif "accessibility" in missing:
            self.add(
                "tcc.accessibility",
                Status.FAIL,
                f"SeeSaw Capture lacks Accessibility: grant it in {AX_PANE}",
            )
        else:
            self.add("tcc.accessibility", Status.OK, "granted (capture heartbeat)")
        crops = doc.get("crops_enabled") if doc is not None else None
        if crops is None:
            crops = self.settings.crops.enabled if self.settings is not None else False
        if not crops:
            self.add("tcc.screen_recording", Status.INFO, "not needed: crops disabled")
        elif doc is None:
            self.add("tcc.screen_recording", unknown, why)
        elif "screen_recording" in missing:
            self.add(
                "tcc.screen_recording",
                Status.FAIL,
                "SeeSaw Capture lacks Screen Recording (System Settings > Privacy & Security)",
            )
        else:
            self.add("tcc.screen_recording", Status.OK, "granted (capture heartbeat)")

    # --- secure input --------------------------------------------------------------------------

    def secure_input(self) -> None:
        try:
            s = self.deps.secure_input.state()
        except Exception as exc:
            self.add("secure_input", Status.WARN, f"unknown ({type(exc).__name__})")
            return
        if s.on is None:
            self.add("secure_input", Status.WARN, "unknown (IsSecureEventInputEnabled unavailable)")
        elif s.on:
            holder = f"pid {s.pid} ({s.process or 'unknown'})" if s.pid else "an unknown process"
            self.add(
                "secure_input",
                Status.WARN,
                f"on, held by {holder}: capture drops every frame while it is on (e.g. Secure "
                "Keyboard Entry in this terminal)",
            )
        else:
            self.add("secure_input", Status.OK, "off")


def _launched(doc: Mapping[str, Any]) -> str:
    """The executable launchd starts: ``Program`` when set (pyxis), else ``ProgramArguments[0]``."""
    if program := doc.get("Program"):
        return str(program)
    args = doc.get("ProgramArguments") or []
    return str(args[0]) if args else ""


def _command(doc: Mapping[str, Any]) -> tuple[list[str], str]:
    """The command an agent runs, and a problem if it cannot be read. A pyxis launcher in
    ``Program`` always wins: it execs its app's ``CygnusLaunch`` arguments, whatever
    ``ProgramArguments`` says."""
    program = str(doc.get("Program") or "")
    m = _LAUNCHER.fullmatch(program)
    if m is None:
        if args := doc.get("ProgramArguments"):
            return [str(a) for a in args], ""
        return ([program] if program else []), ""
    if not Path(program).is_file():
        return [], f"{program} is missing, so launchd cannot start it (reinstall it with pyxis)"
    info = Path(m[1]) / "Contents" / "Info.plist"
    try:
        with info.open("rb") as f:
            launch = plistlib.load(f).get("CygnusLaunch") or {}
        args = launch.get("arguments") if isinstance(launch, dict) else None
    except Exception as exc:
        return [], f"{info}: unreadable ({type(exc).__name__}), so no CygnusLaunch arguments"
    if not isinstance(args, list) or not args:
        return [], f"{info}: no CygnusLaunch arguments (reinstall it with pyxis)"
    return [str(a) for a in args], ""
