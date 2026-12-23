"""``seesaw doctor`` (AC7.1, K9b) over fakes: no NATS, no codesign, no launchctl, no TCC.

The doctor defines its ports (``seesaw.doctor.ports``); every probe here is a fake. Rules
under test: OK/WARN/FAIL/INFO per check, exit 1 on any FAIL and 0 on WARN only, TCC from the
capture heartbeat only (never the terminal's own grant), nothing published (the NATS port has
no publish at all), no secret in any output.
"""

from __future__ import annotations

import json
import plistlib
import secrets
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest

from seesaw import __version__
from seesaw.doctor import DoctorDeps, Status, run_doctor
from seesaw.doctor.ports import AgentState, SecureInputState, Signature, SigningPrereqs
from seesaw.fnox import PasswordUnavailable
from seesaw.nats.accounts import CAPTURE, GATE
from seesaw.nats.provision import Finding
from seesaw.nats.topology import HEALTH_CAPTURE, HEALTH_GATE
from seesaw.sidecar.model import SidecarError

GATE_PW = "gate-" + secrets.token_hex(8)
CAPTURE_PW = "cap-" + secrets.token_hex(8)
APP_NAME = "SeeSaw Capture"
DR = 'identifier "com.standsure.seesaw.capture" and anchor apple generic and certificate leaf'


def good_signature() -> Signature:
    return Signature(
        identifier="com.standsure.seesaw.capture",
        authority=("Developer ID Application: Someone (TEAM123456)", "Developer ID G2"),
        team_id="TEAM123456",
        adhoc=False,
        runtime=True,
        requirement=DR,
        entitlements={
            "com.apple.security.cs.allow-unsigned-executable-memory": False,
            "com.apple.security.cs.disable-library-validation": False,
        },
        verified=True,
        verify_detail="valid on disk",
    )


@dataclass
class FakeCodesign:
    sig: Signature = field(default_factory=good_signature)
    error: Exception | None = None
    seen: list[Path] = field(default_factory=list)

    def inspect(self, app: Path) -> Signature:
        self.seen.append(app)
        if self.error is not None:
            raise self.error
        return self.sig


RUNNING = AgentState(loaded=True, state="running", pid=42, runs=1, last_exit="(never exited)")


@dataclass
class FakeLaunchd:
    states: dict[str, AgentState] = field(default_factory=dict)

    def state(self, label: str) -> AgentState:
        return self.states.get(label, RUNNING)


@dataclass
class FakeKeychain:
    prereqs_: SigningPrereqs = field(
        default_factory=lambda: SigningPrereqs(g2_intermediate=True, leaf_trust_override=False)
    )
    asked: int = 0

    def prereqs(self) -> SigningPrereqs:
        self.asked += 1
        return self.prereqs_


@dataclass
class FakeSecureInput:
    value: SecureInputState = field(
        default_factory=lambda: SecureInputState(on=False, pid=None, process=None)
    )

    def state(self) -> SecureInputState:
        return self.value


MODEL = "ggml-org/Julia-1-GGUF@28ada03933a7"


@dataclass
class FakeSidecar:
    locked: str | Exception = MODEL
    served: str | Exception = MODEL
    asked: list[str] = field(default_factory=list)

    def locked_model(self) -> str:
        self.asked.append("file")
        if isinstance(self.locked, Exception):
            raise self.locked
        return self.locked

    def served_model(self, url: str) -> str:
        self.asked.append(url)
        if isinstance(self.served, Exception):
            raise self.served
        return self.served


def capture_beat(**over: Any) -> dict[str, Any]:
    doc = {
        "proc": "capture",
        "status": "running",
        "version": __version__,
        "permission_missing": [],
        "crops_enabled": False,
        "outbox": {"text": 0, "visual": 0},
        "counters": {"published": 3, "scrub_error": 0, "publish_error": 0},
    }
    doc.update(over)
    return doc


def gate_beat(**over: Any) -> dict[str, Any]:
    doc = {"proc": "gate", "status": "running", "counters": {"scrub_failure": 0}}
    doc.update(over)
    return doc


@dataclass
class FakeBus:
    """The doctor's NATS port. It has no publish: nothing can be sent through it."""

    beats: dict[str, dict[str, Any]]
    findings: list[Finding]
    log: list[tuple[str, Any]]

    async def heartbeats(self, subjects: tuple[str, ...], wait_s: float) -> dict[str, Any]:
        self.log.append(("heartbeats", (subjects, wait_s)))
        return {s: self.beats[s] for s in subjects if s in self.beats}

    async def topology(self) -> list[Finding]:
        self.log.append(("topology", None))
        return self.findings

    async def close(self) -> None:
        self.log.append(("close", None))


ALL_OK = [
    Finding("stream", "SEESAW_RAW", "ok"),
    Finding("stream", "SEESAW_MEMOS", "ok"),
    Finding("kv", "KV_ax_contexts", "ok"),
    Finding("object_store", "OBJ_SEESAW_CROPS", "ok"),
    Finding("consumer", "seesaw-gate", "ok"),
    Finding("consumer", "ypka", "ok"),
]


@dataclass
class FakeConnector:
    beats: dict[str, dict[str, Any]] = field(
        default_factory=lambda: {HEALTH_CAPTURE: capture_beat(), HEALTH_GATE: gate_beat()}
    )
    findings: list[Finding] = field(default_factory=lambda: list(ALL_OK))
    refuse: set[str] = field(default_factory=set)
    log: list[tuple[str, Any]] = field(default_factory=list)

    async def __call__(self, user: Any, password: str) -> FakeBus:
        self.log.append(("connect", (user.name, password)))
        if user.name in self.refuse:
            raise OSError("refused")
        return FakeBus(self.beats, self.findings, self.log)


@dataclass
class Rig:
    home: Path
    codesign: FakeCodesign = field(default_factory=FakeCodesign)
    launchd: FakeLaunchd = field(default_factory=FakeLaunchd)
    keychain: FakeKeychain = field(default_factory=FakeKeychain)
    secure_input: FakeSecureInput = field(default_factory=FakeSecureInput)
    sidecar: FakeSidecar = field(default_factory=FakeSidecar)
    connector: FakeConnector = field(default_factory=FakeConnector)
    env: dict[str, str] = field(default_factory=dict)
    fetched: list[tuple[str, str | None]] = field(default_factory=list)
    unavailable: set[str] = field(default_factory=set)
    scrubber_error: Exception | None = None

    @property
    def agents(self) -> Path:
        return self.home / "Library" / "LaunchAgents"

    @property
    def app(self) -> Path:
        return self.home / "Applications" / f"{APP_NAME}.app"

    @property
    def config(self) -> Path:
        return self.home / "Library" / "Application Support" / "SeeSaw" / "capture.toml"

    def secret(self, name: str, fnox: str | None) -> str:
        self.fetched.append((name, fnox))
        if name in self.unavailable:
            raise PasswordUnavailable("FnoxFailed")
        return {GATE.auth_env: GATE_PW, CAPTURE.auth_env: CAPTURE_PW}[name]

    def scrubber(self) -> object:
        if self.scrubber_error is not None:
            raise self.scrubber_error
        return object()

    def deps(self, **over: Any) -> DoctorDeps:
        d = DoctorDeps(
            home=self.home,
            env=self.env,
            codesign=self.codesign,
            launchd=self.launchd,
            keychain=self.keychain,
            secure_input=self.secure_input,
            sidecar=self.sidecar,
            connect=self.connector,
            secret=self.secret,
            scrubber=self.scrubber,
            wait_s=0.5,
        )
        return replace(d, **over)

    def run(self, **over: Any) -> Any:
        return run_doctor(self.deps(**over))

    def write_plist(self, label: str, doc: dict[str, Any]) -> None:
        self.agents.mkdir(parents=True, exist_ok=True)
        (self.agents / f"{label}.plist").write_bytes(plistlib.dumps(doc))

    def install(self, *, autostart: bool = False, capture_program: str | None = None) -> None:
        exe = self.app / "Contents" / "MacOS" / APP_NAME
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_text("")
        info = {
            "CFBundleIdentifier": "com.standsure.seesaw.capture",
            "CFBundleShortVersionString": __version__,
            "LSUIElement": True,
        }
        (self.app / "Contents" / "Info.plist").write_bytes(plistlib.dumps(info))
        capture: dict[str, Any] = {
            "Label": "com.standsure.seesaw.capture",
            "ProgramArguments": [capture_program or str(exe)],
        }
        if autostart:
            capture |= {"RunAtLoad": True, "KeepAlive": {"Crashed": True}}
        self.write_plist("com.standsure.seesaw.capture", capture)
        gate = {
            "Label": "com.standsure.seesaw.gate",
            "ProgramArguments": ["/opt/homebrew/bin/fnox", "exec", "--", "/x/seesaw", "gate"],
            "RunAtLoad": True,
        }
        self.write_plist("com.standsure.seesaw.gate", gate)
        self.config.parent.mkdir(parents=True, exist_ok=True)
        self.config.write_text("[crops]\nenabled = false\n")
        self.config.chmod(0o600)


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    r = Rig(home=tmp_path / "home")
    r.install()
    return r


def by_name(report: Any) -> dict[str, Any]:
    return {c.name: c for c in report.checks}


def everything(report: Any) -> str:
    return report.render_text() + report.render_json()


# --- the green path ------------------------------------------------------------------------------


def test_a_healthy_machine_with_autostart_on_is_all_green(rig: Rig) -> None:
    rig.install(autostart=True)
    report = rig.run()
    bad = [
        (c.name, c.status, c.detail)
        for c in report.checks
        if c.status in (Status.WARN, Status.FAIL)
    ]
    assert bad == []
    assert report.exit_code == 0
    names = by_name(report)
    for expected in (
        "config.file",
        "config.scrubber",
        "launchd.gate",
        "launchd.capture",
        "launchd.e1",
        "bundle.identity",
        "bundle.signature",
        "bundle.verify",
        "bundle.entitlements",
        "credentials.gate",
        "credentials.capture",
        "nats.gate",
        "nats.capture",
        "nats.topology",
        "heartbeat.gate",
        "heartbeat.capture",
        "tcc.accessibility",
        "tcc.screen_recording",
        "secure_input",
    ):
        assert expected in names, expected
    assert names["tcc.screen_recording"].status is Status.INFO  # crops disabled
    assert DR in names["bundle.signature"].detail
    assert "Developer ID Application" in names["bundle.signature"].detail


def test_e1_pending_is_a_warning_not_a_failure(rig: Rig) -> None:
    report = rig.run()
    e1 = by_name(report)["launchd.e1"]
    assert e1.status is Status.WARN
    assert "E1 pending" in e1.detail
    assert report.exit_code == 0


@pytest.mark.parametrize(
    "keep_alive",
    [True, {"SuccessfulExit": False}, {"Crashed": True, "SuccessfulExit": False}, None],
)
def test_autostart_must_restart_only_after_a_crash(rig: Rig, keep_alive: Any) -> None:
    """Owner decision 3: any other KeepAlive restarts a bad config in a loop."""
    path = rig.agents / "com.standsure.seesaw.capture.plist"
    doc = plistlib.loads(path.read_bytes()) | {"RunAtLoad": True}
    if keep_alive is not None:
        doc["KeepAlive"] = keep_alive
    path.write_bytes(plistlib.dumps(doc))
    report = rig.run()
    assert by_name(report)["launchd.e1"].status is Status.FAIL
    assert report.exit_code == 1


# --- exit code -----------------------------------------------------------------------------------


def test_any_fail_makes_the_exit_code_1(rig: Rig) -> None:
    rig.codesign.sig = replace(good_signature(), adhoc=True, authority=(), team_id=None)
    report = rig.run()
    assert by_name(report)["bundle.signature"].status is Status.FAIL
    assert report.exit_code == 1


def test_warn_only_exits_0(rig: Rig) -> None:
    rig.secure_input.value = SecureInputState(on=True, pid=99, process="Terminal")
    report = rig.run()
    assert by_name(report)["secure_input"].status is Status.WARN
    assert report.exit_code == 0


# --- never publish, never leak -------------------------------------------------------------------


def test_the_bus_port_cannot_publish() -> None:
    from seesaw.doctor import ports

    assert not hasattr(ports.Bus, "publish")
    assert "publish" not in dir(FakeBus)


def test_the_real_bus_adapter_has_no_publish_either() -> None:
    from seesaw.doctor.bus import NatsBus

    assert not any("publish" in name or name == "request" for name in dir(NatsBus))


def test_no_secret_in_any_output(rig: Rig) -> None:
    rig.connector.refuse = {GATE.name}
    report = rig.run()
    out = everything(report)
    assert GATE_PW not in out
    assert CAPTURE_PW not in out


def test_logins_use_each_users_own_password(rig: Rig) -> None:
    rig.run()
    logins = [args for name, args in rig.connector.log if name == "connect"]
    assert (GATE.name, GATE_PW) in logins
    assert (CAPTURE.name, CAPTURE_PW) in logins


def test_the_capture_login_only_connects_and_closes(rig: Rig) -> None:
    """Capture's credentials are checked by a login: no heartbeat wait, no info request."""
    rig.run()
    log = rig.connector.log
    i = log.index(("connect", (CAPTURE.name, CAPTURE_PW)))
    assert log[i + 1] == ("close", None)


# --- config and credentials ----------------------------------------------------------------------


def test_a_group_readable_config_fails(rig: Rig) -> None:
    rig.config.chmod(0o644)
    check = by_name(rig.run())["config.file"]
    assert check.status is Status.FAIL
    assert "mode 600" in check.detail


def test_a_missing_config_warns(rig: Rig) -> None:
    rig.config.unlink()
    check = by_name(rig.run())["config.file"]
    assert check.status is Status.WARN
    assert "init-config" in check.detail


def test_a_broken_scrubber_fails(rig: Rig) -> None:
    rig.scrubber_error = ValueError("bad rule")
    check = by_name(rig.run())["config.scrubber"]
    assert check.status is Status.FAIL
    assert check.detail == "the gitleaks rules do not load (ValueError)"


def test_credentials_from_env_win_and_fnox_runs_with_the_configured_path(rig: Rig) -> None:
    rig.config.write_text('[secrets]\nfnox = "/opt/x/fnox"\n')
    rig.env[GATE.auth_env] = GATE_PW
    rig.run()
    assert rig.fetched == [(CAPTURE.auth_env, "/opt/x/fnox")]


def test_unavailable_credentials_fail_and_skip_that_login(rig: Rig) -> None:
    rig.unavailable = {CAPTURE.auth_env}
    names = by_name(rig.run())
    assert names["credentials.capture"].status is Status.FAIL
    assert "FnoxFailed" in names["credentials.capture"].detail
    assert names["nats.capture"].status is Status.FAIL
    assert all(args[0] != CAPTURE.name for n, args in rig.connector.log if n == "connect")


# --- NATS ----------------------------------------------------------------------------------------


def test_an_unreachable_server_fails_the_nats_checks(rig: Rig) -> None:
    rig.connector.refuse = {GATE.name, CAPTURE.name}
    names = by_name(rig.run())
    for n in ("nats.gate", "nats.capture", "nats.topology", "heartbeat.gate"):
        assert names[n].status is Status.FAIL, n
    assert "OSError" in names["nats.gate"].detail


@pytest.mark.parametrize(
    ("finding", "status"),
    [
        (Finding("kv", "KV_ax_contexts", "missing"), Status.FAIL),
        (Finding("consumer", "seesaw-gate", "missing"), Status.FAIL),
        (Finding("stream", "SEESAW_RAW", "drift", ("max_age",)), Status.WARN),
    ],
)
def test_topology_findings(rig: Rig, finding: Finding, status: Status) -> None:
    rig.connector.findings = [f for f in ALL_OK if f.name != finding.name] + [finding]
    check = by_name(rig.run())["nats.topology"]
    assert check.status is status
    assert finding.name in check.detail


def test_heartbeats_are_awaited_together_within_the_wait(rig: Rig) -> None:
    rig.run(wait_s=7.5)
    ((subjects, wait_s),) = [a for n, a in rig.connector.log if n == "heartbeats"]
    assert set(subjects) == {HEALTH_CAPTURE, HEALTH_GATE}
    assert wait_s == 7.5


def test_the_default_wait_is_one_heartbeat_interval_plus_slack(rig: Rig) -> None:
    rig.config.write_text("[nats]\nheartbeat_s = 45.0\n")
    rig.run(wait_s=None)
    ((_, wait_s),) = [a for n, a in rig.connector.log if n == "heartbeats"]
    assert 45.0 < wait_s <= 55.0


def test_no_gate_heartbeat_fails(rig: Rig) -> None:
    del rig.connector.beats[HEALTH_GATE]
    assert by_name(rig.run())["heartbeat.gate"].status is Status.FAIL


@pytest.mark.parametrize(
    ("beat", "status", "word"),
    [
        (capture_beat(counters={"scrub_error": 2, "publish_error": 0}), Status.WARN, "scrub_error"),
        (capture_beat(counters={"publish_error": 1}), Status.WARN, "publish_error"),
        (capture_beat(outbox={"text": 5, "visual": 0}), Status.WARN, "outbox"),
        (capture_beat(status="stopping"), Status.WARN, "stopping"),
    ],
)
def test_capture_heartbeat_problems_surface(
    rig: Rig, beat: dict[str, Any], status: Status, word: str
) -> None:
    rig.connector.beats[HEALTH_CAPTURE] = beat
    check = by_name(rig.run())["heartbeat.capture"]
    assert check.status is status
    assert word in check.detail


def test_gate_scrub_failures_surface(rig: Rig) -> None:
    rig.connector.beats[HEALTH_GATE] = gate_beat(counters={"scrub_failure": 4})
    check = by_name(rig.run())["heartbeat.gate"]
    assert check.status is Status.WARN
    assert "scrub_failure" in check.detail


# --- TCC: only from the capture heartbeat --------------------------------------------------------


def test_accessibility_comes_from_the_capture_heartbeat(rig: Rig) -> None:
    rig.connector.beats[HEALTH_CAPTURE] = capture_beat(permission_missing=["accessibility"])
    check = by_name(rig.run())["tcc.accessibility"]
    assert check.status is Status.FAIL
    assert "Device Control and Data Access" in check.detail
    assert "Accessibility" in check.detail


def test_without_a_capture_heartbeat_tcc_is_unknown_warn_while_e1_pending(rig: Rig) -> None:
    del rig.connector.beats[HEALTH_CAPTURE]
    names = by_name(rig.run())
    assert names["heartbeat.capture"].status is Status.WARN
    assert "kickstart" in names["heartbeat.capture"].detail
    assert names["tcc.accessibility"].status is Status.WARN
    assert "unknown" in names["tcc.accessibility"].detail


def test_without_a_capture_heartbeat_after_e1_it_fails(rig: Rig) -> None:
    rig.install(autostart=True)
    del rig.connector.beats[HEALTH_CAPTURE]
    names = by_name(rig.run())
    assert names["heartbeat.capture"].status is Status.FAIL
    assert names["tcc.accessibility"].status is Status.FAIL


def test_screen_recording_matters_only_with_crops_enabled(rig: Rig) -> None:
    rig.connector.beats[HEALTH_CAPTURE] = capture_beat(
        crops_enabled=True, permission_missing=["screen_recording"]
    )
    assert by_name(rig.run())["tcc.screen_recording"].status is Status.FAIL
    rig.connector.beats[HEALTH_CAPTURE] = capture_beat(crops_enabled=True)
    assert by_name(rig.run())["tcc.screen_recording"].status is Status.OK


def test_the_doctor_never_asks_the_terminals_own_tcc(monkeypatch: pytest.MonkeyPatch) -> None:
    import seesaw.doctor.checks as checks

    source = Path(checks.__file__).read_text()
    assert "AXIsProcessTrusted" not in source
    assert "CGPreflightScreenCaptureAccess" not in source


# --- secure input --------------------------------------------------------------------------------


def test_secure_input_on_names_the_holder(rig: Rig) -> None:
    rig.secure_input.value = SecureInputState(on=True, pid=4242, process="Ghostty")
    check = by_name(rig.run())["secure_input"]
    assert check.status is Status.WARN
    assert "4242" in check.detail
    assert "Ghostty" in check.detail


def test_secure_input_unknown_warns(rig: Rig) -> None:
    rig.secure_input.value = SecureInputState(on=None, pid=None, process=None)
    assert by_name(rig.run())["secure_input"].status is Status.WARN


# --- LaunchAgents --------------------------------------------------------------------------------


def test_a_missing_plist_fails(rig: Rig) -> None:
    (rig.agents / "com.standsure.seesaw.gate.plist").unlink()
    check = by_name(rig.run())["launchd.gate"]
    assert check.status is Status.FAIL
    assert "seesaw-agents.sh install" in check.detail


def test_a_capture_program_that_is_not_the_bundle_fails(rig: Rig) -> None:
    rig.install(capture_program="/opt/homebrew/bin/fnox")
    names = by_name(rig.run())
    assert names["launchd.capture"].status is Status.FAIL
    assert "bundle executable" in names["launchd.capture"].detail


def test_an_unloaded_gate_fails(rig: Rig) -> None:
    rig.launchd.states["com.standsure.seesaw.gate"] = AgentState(False, None, None, None, None)
    check = by_name(rig.run())["launchd.gate"]
    assert check.status is Status.FAIL
    assert "not loaded" in check.detail


def test_a_loaded_capture_that_is_not_running_warns_while_e1_pending(rig: Rig) -> None:
    rig.launchd.states["com.standsure.seesaw.capture"] = AgentState(
        True, "not running", None, 0, "(never exited)"
    )
    check = by_name(rig.run())["launchd.capture"]
    assert check.status is Status.WARN
    assert "kickstart" in check.detail


def test_a_crashing_agent_warns(rig: Rig) -> None:
    rig.launchd.states["com.standsure.seesaw.gate"] = AgentState(True, "running", 7, 12, "1")
    check = by_name(rig.run())["launchd.gate"]
    assert check.status is Status.WARN
    assert "last exit code 1" in check.detail
    assert "12 runs" in check.detail


# --- the bundle ----------------------------------------------------------------------------------


def test_the_bundle_is_found_through_the_capture_plist(rig: Rig) -> None:
    rig.run()
    assert rig.codesign.seen == [rig.app]


def test_a_missing_bundle_fails_and_skips_codesign(rig: Rig) -> None:
    (rig.app / "Contents" / "Info.plist").unlink()
    names = by_name(rig.run())
    assert names["bundle.identity"].status is Status.FAIL
    assert rig.codesign.seen == []


def test_a_wrong_bundle_id_or_no_lsuielement_fails(rig: Rig) -> None:
    info = rig.app / "Contents" / "Info.plist"
    doc = plistlib.loads(info.read_bytes())
    info.write_bytes(plistlib.dumps(doc | {"LSUIElement": False}))
    assert by_name(rig.run())["bundle.identity"].status is Status.FAIL
    info.write_bytes(plistlib.dumps(doc | {"CFBundleIdentifier": "com.example.other"}))
    assert by_name(rig.run())["bundle.identity"].status is Status.FAIL


def test_a_version_mismatch_warns(rig: Rig) -> None:
    info = rig.app / "Contents" / "Info.plist"
    doc = plistlib.loads(info.read_bytes())
    info.write_bytes(plistlib.dumps(doc | {"CFBundleShortVersionString": "0.0.9"}))
    check = by_name(rig.run())["bundle.identity"]
    assert check.status is Status.WARN
    assert "0.0.9" in check.detail


@pytest.mark.parametrize(
    "change",
    [
        {"adhoc": True},
        {"runtime": False},
        {"authority": ("Apple Development: Someone (X)",)},
        {"team_id": None},
        {"identifier": "com.standsure.seesaw.capture-spike"},
    ],
)
def test_signature_failures(rig: Rig, change: dict[str, Any]) -> None:
    rig.codesign.sig = replace(good_signature(), **change)
    assert by_name(rig.run())["bundle.signature"].status is Status.FAIL


def test_a_failed_deep_verify_fails(rig: Rig) -> None:
    rig.codesign.sig = replace(good_signature(), verified=False, verify_detail="nested code")
    check = by_name(rig.run())["bundle.verify"]
    assert check.status is Status.FAIL
    assert "nested code" in check.detail


@pytest.mark.parametrize(
    "key",
    [
        "com.apple.security.cs.allow-unsigned-executable-memory",
        "com.apple.security.cs.disable-library-validation",
    ],
)
def test_a_relaxing_entitlement_fails(rig: Rig, key: str) -> None:
    rig.codesign.sig = replace(good_signature(), entitlements={key: True})
    check = by_name(rig.run())["bundle.entitlements"]
    assert check.status is Status.FAIL
    assert key in check.detail


def test_a_codesign_probe_error_fails_with_the_type_only(rig: Rig) -> None:
    rig.codesign.error = TimeoutError("codesign hung")
    check = by_name(rig.run())["bundle.signature"]
    assert check.status is Status.FAIL
    assert "TimeoutError" in check.detail


# --- signing prerequisites (S1) ------------------------------------------------------------------


def test_signing_prereqs_are_skipped_without_an_identity(rig: Rig) -> None:
    check = by_name(rig.run())["signing.prereqs"]
    assert check.status is Status.INFO
    assert rig.keychain.asked == 0


@pytest.mark.parametrize(
    ("prereqs", "word"),
    [
        (SigningPrereqs(g2_intermediate=False, leaf_trust_override=False), "G2"),
        (SigningPrereqs(g2_intermediate=True, leaf_trust_override=True), "trust"),
    ],
)
def test_signing_prereq_problems_warn(rig: Rig, prereqs: SigningPrereqs, word: str) -> None:
    rig.env["SEESAW_SIGN_IDENTITY"] = "A" * 40
    rig.keychain.prereqs_ = prereqs
    check = by_name(rig.run())["signing.prereqs"]
    assert check.status is Status.WARN
    assert word in check.detail
    assert "A" * 40 not in everything(rig.run())


# --- output --------------------------------------------------------------------------------------


def test_text_output_is_a_checklist(rig: Rig) -> None:
    text = rig.run().render_text()
    lines = text.splitlines()
    assert any(ln.startswith("OK ") and "bundle.signature" in ln for ln in lines)
    assert any(ln.startswith("WARN") and "launchd.e1" in ln for ln in lines)
    assert lines[-1].startswith("seesaw doctor:")


def test_json_output(rig: Rig) -> None:
    doc = json.loads(rig.run().render_json())
    assert doc["ok"] is True
    assert {"name", "status", "detail"} <= set(doc["checks"][0])
    assert {c["status"] for c in doc["checks"]} <= {"OK", "WARN", "FAIL", "INFO"}


# --- issue #44: generic-web overrides skip the private-window check -------------------------------


def test_an_override_to_generic_web_warns_and_names_the_bundle(rig: Rig) -> None:
    rig.config.write_text(
        "[adapters.overrides]\n"
        '"com.example.WebShell" = "generic-web"\n'
        '"com.example.Notes" = "generic"\n'
    )
    check = by_name(rig.run())["config.generic_web"]
    assert check.status is Status.WARN
    assert "com.example.WebShell" in check.detail
    assert "com.example.Notes" not in check.detail
    assert "private" in check.detail


def test_no_generic_web_override_means_no_generic_web_line(rig: Rig) -> None:
    assert "config.generic_web" not in by_name(rig.run())


def test_the_default_wait_follows_the_capture_heartbeat_from_the_environment(rig: Rig) -> None:
    """PR #53 review: ``SEESAW_CAPTURE_HEARTBEAT_S`` wins over the file (issue #48), so the
    wait must follow it, or a longer interval reads as a missing heartbeat."""
    rig.config.write_text("[nats]\nheartbeat_s = 45.0\n")
    rig.env["SEESAW_CAPTURE_HEARTBEAT_S"] = "120"
    rig.run(wait_s=None)
    ((_, wait_s),) = [a for n, a in rig.connector.log if n == "heartbeats"]
    assert 120.0 < wait_s <= 130.0


@pytest.mark.parametrize("raw", ["fast", "99999"])
def test_a_bad_capture_heartbeat_in_the_environment_fails_and_is_named(rig: Rig, raw: str) -> None:
    """PR #53 re-review: capture would refuse to start (exit 2), so say which setting."""
    rig.env["SEESAW_CAPTURE_HEARTBEAT_S"] = raw
    check = by_name(rig.run())["config.env"]
    assert check.status is Status.FAIL
    assert check.detail.startswith("SEESAW_CAPTURE_HEARTBEAT_S")
    assert "capture would exit 2" in check.detail
    assert raw not in check.detail  # the value is never echoed


def test_a_good_environment_adds_no_env_line(rig: Rig) -> None:
    assert "config.env" not in by_name(rig.run())


def test_a_bad_environment_heartbeat_is_named_even_without_a_config_file(rig: Rig) -> None:
    """PR #53 re-review: capture runs on defaults without the file, and still exits 2."""
    rig.config.unlink()
    rig.env["SEESAW_CAPTURE_HEARTBEAT_S"] = "fast"
    check = by_name(rig.run())["config.env"]
    assert check.status is Status.FAIL
    assert "fast" not in check.detail


# --- the second opinion (julia-eval DESIGN 9.3.1) ----------------------------------------------

SIDECAR = "com.standsure.seesaw.sidecar"
SIDECAR_CHECKS = ("launchd.sidecar", "sidecar.model", "sidecar.server")


def shadow(rig: Rig, **env: str) -> Path:
    """Installed with the sidecar; returns its llama-server."""
    rig.install(autostart=True)
    path = rig.agents / "com.standsure.seesaw.gate.plist"
    doc = plistlib.loads(path.read_bytes())
    doc["EnvironmentVariables"] = {"SEESAW_GATE_SECOND_OPINION": "shadow"} | env
    path.write_bytes(plistlib.dumps(doc))
    llama = rig.home / "llama-server"
    llama.write_text("")
    llama.chmod(0o755)
    args = ["/x/seesaw", "sidecar", "run", "--llama-server", str(llama)]
    rig.write_plist(SIDECAR, {"Label": SIDECAR, "ProgramArguments": args})
    return llama


def test_second_opinion_off_checks_no_sidecar(rig: Rig) -> None:
    names = by_name(rig.run())
    assert names["second_opinion.mode"].status is Status.INFO
    assert not set(SIDECAR_CHECKS) & set(names)
    assert rig.sidecar.asked == []


def test_second_opinion_off_with_a_sidecar_left_over_is_a_warning(rig: Rig) -> None:
    shadow(rig)
    rig.install(autostart=True)  # the gate plist without a mode
    report = rig.run()
    assert by_name(report)["second_opinion.mode"].status is Status.WARN
    assert report.exit_code == 0


def test_shadow_with_a_healthy_sidecar_is_green(rig: Rig) -> None:
    shadow(rig)
    report = rig.run()
    names = by_name(report)
    for name in ("second_opinion.mode", *SIDECAR_CHECKS):
        assert names[name].status is Status.OK, names[name]
    assert MODEL in names["sidecar.model"].detail
    assert report.exit_code == 0
    assert rig.sidecar.asked == ["file", "http://127.0.0.1:8731"]


def test_the_server_is_asked_where_the_gate_asks(rig: Rig) -> None:
    shadow(rig, SEESAW_GATE_SECOND_OPINION_URL="http://127.0.0.1:9999")
    rig.run()
    assert rig.sidecar.asked[-1] == "http://127.0.0.1:9999"


def test_a_mode_the_gate_would_refuse(rig: Rig) -> None:
    shadow(rig, SEESAW_GATE_SECOND_OPINION="sometimes")
    report = rig.run()
    check = by_name(report)["second_opinion.mode"]
    assert check.status is Status.FAIL
    assert "sometimes" not in check.detail
    assert report.exit_code == 1


def test_a_model_file_with_the_wrong_hash_is_red(rig: Rig) -> None:
    shadow(rig)
    rig.sidecar.locked = SidecarError("x.gguf does not match its locked sha256")
    rig.sidecar.served = SidecarError("ConnectionRefusedError")
    rig.launchd.states[SIDECAR] = AgentState(True, "not running", None, 1, "1")
    report = rig.run()
    names = by_name(report)
    assert [names[n].status for n in SIDECAR_CHECKS] == [Status.FAIL] * 3
    assert "sha256" in names["sidecar.model"].detail
    assert "last exit code 1" in names["launchd.sidecar"].detail
    assert report.exit_code == 1


def test_a_server_still_on_the_old_model_is_red(rig: Rig) -> None:
    shadow(rig)
    rig.sidecar.served = "someone/Old@000000000000"
    check = by_name(rig.run())["sidecar.server"]
    assert check.status is Status.FAIL
    assert "someone/Old" in check.detail
    assert "--load" in check.detail


def test_shadow_without_an_installed_sidecar_is_red(rig: Rig) -> None:
    shadow(rig)
    (rig.agents / f"{SIDECAR}.plist").unlink()
    check = by_name(rig.run())["launchd.sidecar"]
    assert check.status is Status.FAIL
    assert "missing" in check.detail


def test_a_sidecar_that_is_not_loaded_is_red(rig: Rig) -> None:
    shadow(rig)
    rig.launchd.states[SIDECAR] = AgentState(False, None, None, None, None)
    check = by_name(rig.run())["launchd.sidecar"]
    assert check.status is Status.FAIL
    assert "not loaded" in check.detail


def test_a_missing_llama_server_is_the_named_reason(rig: Rig) -> None:
    shadow(rig).unlink()
    check = by_name(rig.run())["launchd.sidecar"]
    assert check.status is Status.FAIL
    assert "brew install llama.cpp" in check.detail


def test_a_sidecar_plist_that_skips_the_hash_check_is_red(rig: Rig) -> None:
    llama = shadow(rig)
    args = [str(llama), "-m", "x.gguf", "--port", str(llama)]
    rig.write_plist(SIDECAR, {"ProgramArguments": args})
    assert by_name(rig.run())["launchd.sidecar"].status is Status.FAIL


def test_an_unexpected_probe_error_shows_its_type_only(rig: Rig) -> None:
    shadow(rig)
    rig.sidecar.locked = RuntimeError("secret detail")
    rig.sidecar.served = RuntimeError("secret detail")
    report = rig.run()
    assert "secret detail" not in everything(report)
    assert by_name(report)["sidecar.model"].status is Status.FAIL
    assert by_name(report)["sidecar.server"].status is Status.FAIL


# --- agents wrapped by pyxis (packaging/pyxis) ---------------------------------------------------


def pyxis(rig: Rig, label: str, *, wrap: bool = True) -> None:
    """Rewrite an installed plist as `pyxis install` does: ``Program`` instead of
    ``ProgramArguments``; with ``wrap``, a launcher .app holds the arguments."""
    path = rig.agents / f"{label}.plist"
    doc = plistlib.loads(path.read_bytes())
    args = doc.pop("ProgramArguments")
    if wrap:
        app = rig.home / "Applications" / "Cygnus" / f"{label}.app"
        launcher = app / "Contents" / "MacOS" / "cygnus-launcher"
        launcher.parent.mkdir(parents=True, exist_ok=True)
        launcher.write_text("")
        info = {"CFBundleIdentifier": label, "CygnusLaunch": {"arguments": args}}
        (app / "Contents" / "Info.plist").write_bytes(plistlib.dumps(info))
        doc["Program"] = str(launcher)
    else:
        doc["Program"] = args[0]
    doc["AssociatedBundleIdentifiers"] = [label]
    path.write_bytes(plistlib.dumps(doc))


def test_a_machine_wrapped_by_pyxis_is_all_green(rig: Rig) -> None:
    shadow(rig)
    pyxis(rig, "com.standsure.seesaw.gate")
    pyxis(rig, SIDECAR)
    pyxis(rig, "com.standsure.seesaw.capture", wrap=False)
    report = rig.run()
    bad = [(c.name, c.status, c.detail) for c in report.checks if c.status is not Status.OK]
    assert [b for b in bad if b[1] in (Status.WARN, Status.FAIL)] == []
    assert by_name(report)["bundle.identity"].status is Status.OK


def test_a_wrapper_without_its_app_is_red(rig: Rig) -> None:
    pyxis(rig, "com.standsure.seesaw.gate")
    app = rig.home / "Applications" / "Cygnus" / "com.standsure.seesaw.gate.app"
    (app / "Contents" / "Info.plist").unlink()
    check = by_name(rig.run())["launchd.gate"]
    assert check.status is Status.FAIL
    assert "CygnusLaunch" in check.detail


def test_capture_wrapped_instead_of_named_is_red(rig: Rig) -> None:
    """TCC follows the bundle: capture must be pyxis bundle mode, never a launcher."""
    pyxis(rig, "com.standsure.seesaw.capture")
    check = by_name(rig.run())["launchd.capture"]
    assert check.status is Status.FAIL
    assert "bundle executable" in check.detail


@pytest.mark.parametrize(
    "info",
    [
        plistlib.dumps({"CygnusLaunch": "not a table"}),
        plistlib.dumps({"CygnusLaunch": {"arguments": []}}),
        plistlib.dumps({"CygnusLaunch": {"arguments": "seesaw gate"}}),
        b"not a plist",
    ],
)
def test_a_launcher_without_usable_arguments_is_red(rig: Rig, info: bytes) -> None:
    pyxis(rig, "com.standsure.seesaw.gate")
    app = rig.home / "Applications" / "Cygnus" / "com.standsure.seesaw.gate.app"
    (app / "Contents" / "Info.plist").write_bytes(info)
    check = by_name(rig.run())["launchd.gate"]
    assert check.status is Status.FAIL
    assert "CygnusLaunch" in check.detail


def test_a_launcher_in_program_wins_over_program_arguments_for_capture(rig: Rig) -> None:
    """PR #82 review: launchd runs Program; the bundle in ProgramArguments is not what runs."""
    path = rig.agents / "com.standsure.seesaw.capture.plist"
    doc = plistlib.loads(path.read_bytes())
    pyxis(rig, "com.standsure.seesaw.capture")
    wrapped = plistlib.loads(path.read_bytes())
    path.write_bytes(plistlib.dumps(wrapped | {"ProgramArguments": doc["ProgramArguments"]}))
    check = by_name(rig.run())["launchd.capture"]
    assert check.status is Status.FAIL
    assert "bundle executable" in check.detail


def test_a_launcher_in_program_is_read_even_with_program_arguments(rig: Rig) -> None:
    path = rig.agents / "com.standsure.seesaw.gate.plist"
    args = plistlib.loads(path.read_bytes())["ProgramArguments"]
    pyxis(rig, "com.standsure.seesaw.gate")
    app = rig.home / "Applications" / "Cygnus" / "com.standsure.seesaw.gate.app"
    (app / "Contents" / "Info.plist").write_bytes(plistlib.dumps({}))
    wrapped = plistlib.loads(path.read_bytes())
    path.write_bytes(plistlib.dumps(wrapped | {"ProgramArguments": args}))
    check = by_name(rig.run())["launchd.gate"]
    assert check.status is Status.FAIL
    assert "CygnusLaunch" in check.detail


def test_a_launcher_whose_executable_is_gone_is_red(rig: Rig) -> None:
    """PR #82 review nit: the Info.plist alone does not make an app launchd can start."""
    pyxis(rig, "com.standsure.seesaw.gate")
    app = rig.home / "Applications" / "Cygnus" / "com.standsure.seesaw.gate.app"
    (app / "Contents" / "MacOS" / "cygnus-launcher").unlink()
    check = by_name(rig.run())["launchd.gate"]
    assert check.status is Status.FAIL
    assert "cygnus-launcher" in check.detail
