"""The doctor's real probes: parsers over recorded tool output, and the bounded runner.

No test runs codesign, launchctl, security or fnox for real: the runner is replaced by a
table of canned outputs, and the timeout test runs ``sleep``.
"""

from __future__ import annotations

import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from seesaw.doctor import probes
from seesaw.doctor.probes import (
    Done,
    LocalSidecar,
    MacCodeSigning,
    MacKeychain,
    MacLaunchd,
    ProbeError,
    parse_launchctl,
    run,
)
from seesaw.sidecar.model import SidecarError

APP = Path("/Users/someone/Applications/SeeSaw Capture.app")

CODESIGN_DV = """Executable=/Users/someone/Applications/SeeSaw Capture.app/Contents/MacOS/x
Identifier=com.standsure.seesaw.capture
Format=app bundle with Mach-O thin (arm64)
CodeDirectory v=20500 size=1234 flags=0x10000(runtime) hashes=27+7 location=embedded
Hash type=sha256 size=32
Authority=Developer ID Application: Some One (TEAM123456)
Authority=Developer ID Certification Authority
Authority=Apple Root CA
Timestamp=10 Dec 2026 at 14:00:00
TeamIdentifier=TEAM123456
Runtime Version=14.0.0
Sealed Resources version=2 rules=13 files=2000
Internal requirements count=1 size=200
"""
ADHOC_DV = """Executable=/x
Identifier=capture
CodeDirectory v=20400 size=469 flags=0x2(adhoc) hashes=4+7 location=embedded
Signature=adhoc
TeamIdentifier=not set
"""
DR_OUT = (
    '# designated => identifier "com.standsure.seesaw.capture" and anchor apple generic '
    "and certificate leaf[subject.OU] = TEAM123456\n"
)
DR_LINE = DR_OUT.removeprefix("# designated => ").strip()
ENTITLEMENTS = b"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>com.apple.security.cs.allow-unsigned-executable-memory</key><false/>
<key>com.apple.security.cs.disable-library-validation</key><false/>
</dict></plist>
"""

LAUNCHCTL_RUNNING = """gui/501/com.standsure.seesaw.gate = {
\tactive count = 1
\tpath = /Users/someone/Library/LaunchAgents/com.standsure.seesaw.gate.plist
\ttype = LaunchAgent
\tstate = running

\tprogram = /opt/homebrew/bin/fnox
\targuments = {
\t\t/opt/homebrew/bin/fnox
\t}
\truns = 3
\tpid = 812
\tlast exit code = 1
\tendpoints = {
\t\tstate = active
\t}
}
"""
LAUNCHCTL_IDLE = """gui/501/com.standsure.seesaw.capture = {
\tstate = not running
\truns = 0
\tlast exit code = (never exited)
}
"""


class Table:
    """A fake ``run``: argv prefix -> Done."""

    def __init__(self, answers: dict[tuple[str, ...], Done]) -> None:
        self.answers = answers
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, argv: list[str], timeout_s: float) -> Done:
        assert timeout_s > 0
        self.calls.append(tuple(argv))
        for prefix, done in self.answers.items():
            if tuple(argv[: len(prefix)]) == prefix:
                return done
        raise AssertionError(f"unexpected {argv}")


def codesign_table(dv: str = CODESIGN_DV, verify: int = 0) -> Table:
    return Table(
        {
            ("codesign", "--verify"): Done(
                verify, "", "" if verify == 0 else "a sealed resource is missing\n"
            ),
            ("codesign", "-dv"): Done(0, "", dv),
            ("codesign", "-d", "-r-"): Done(0, DR_OUT, "Executable=/x\n"),
            ("codesign", "-d", "--entitlements"): Done(0, ENTITLEMENTS.decode(), ""),
        }
    )


def test_codesign_parses_a_developer_id_signature() -> None:
    table = codesign_table()
    sig = MacCodeSigning(run=table).inspect(APP)
    assert sig.identifier == "com.standsure.seesaw.capture"
    assert sig.authority[0] == "Developer ID Application: Some One (TEAM123456)"
    assert sig.team_id == "TEAM123456"
    assert sig.adhoc is False
    assert sig.runtime is True
    assert sig.requirement == DR_LINE
    assert sig.entitlements == {
        "com.apple.security.cs.allow-unsigned-executable-memory": False,
        "com.apple.security.cs.disable-library-validation": False,
    }
    assert sig.verified is True
    assert ("codesign", "--verify", "--deep", "--strict", str(APP)) in table.calls


def test_codesign_parses_an_adhoc_signature() -> None:
    sig = MacCodeSigning(run=codesign_table(ADHOC_DV)).inspect(APP)
    assert sig.adhoc is True
    assert sig.runtime is False
    assert sig.team_id is None
    assert sig.authority == ()


def test_a_failed_verify_keeps_the_reason() -> None:
    sig = MacCodeSigning(run=codesign_table(verify=1)).inspect(APP)
    assert sig.verified is False
    assert "sealed resource" in sig.verify_detail


def test_codesign_on_a_missing_bundle_raises() -> None:
    table = Table({("codesign",): Done(1, "", "No such file\n")})
    with pytest.raises(ProbeError):
        MacCodeSigning(run=table).inspect(APP)


def test_launchctl_print_is_parsed_top_level_only() -> None:
    s = parse_launchctl(LAUNCHCTL_RUNNING)
    assert (s.loaded, s.state, s.pid, s.runs, s.last_exit) == (True, "running", 812, 3, "1")
    idle = parse_launchctl(LAUNCHCTL_IDLE)
    assert (idle.state, idle.pid, idle.runs, idle.last_exit) == (
        "not running",
        None,
        0,
        "(never exited)",
    )


def test_launchctl_not_loaded() -> None:
    table = Table({("launchctl", "print"): Done(113, "", "Could not find service\n")})
    state = MacLaunchd(run=table, uid=501).state("com.standsure.seesaw.gate")
    assert state.loaded is False
    assert table.calls == [("launchctl", "print", "gui/501/com.standsure.seesaw.gate")]


@pytest.mark.parametrize(
    ("find", "trust", "g2", "override"),
    [
        (
            Done(
                0,
                'keychain: "x"\n    "subj"<blob>=0x... "Developer ID Certification AuthorityG2"\n',
                "",
            ),
            Done(1, "", "SecTrustSettingsCopyCertificates: No Trust Settings were found.\n"),
            True,
            False,
        ),
        (
            Done(44, "", "could not find\n"),
            Done(
                0,
                "Number of trusted certs = 1\n"
                "Cert 0: Developer ID Application: Some One (TEAM123456)\n"
                "   Number of trust settings : 1\n",
                "",
            ),
            False,
            True,
        ),
    ],
)
def test_keychain_prereqs(find: Done, trust: Done, g2: bool, override: bool) -> None:
    table = Table(
        {("security", "find-certificate"): find, ("security", "dump-trust-settings"): trust}
    )
    p = MacKeychain(run=table).prereqs()
    assert (p.g2_intermediate, p.leaf_trust_override) == (g2, override)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX")
def test_run_times_out() -> None:
    with pytest.raises(ProbeError, match="TimeoutExpired"):
        run(["sleep", "5"], 0.2)


def test_run_reports_a_missing_tool() -> None:
    with pytest.raises(ProbeError, match="FileNotFoundError"):
        run(["/nonexistent/tool"], 1.0)


def test_run_captures_text() -> None:
    done = run([sys.executable, "-c", "import sys; print('o'); print('e', file=sys.stderr)"], 10)
    assert (done.code, done.out, done.err) == (0, "o\n", "e\n")


def test_every_probe_has_a_timeout() -> None:
    assert 0 < probes.TIMEOUT_S <= 30


# --- the sidecar's model list, over real HTTP on loopback ------------------------------------


@contextmanager
def model_server(status: int, body: bytes) -> Iterator[tuple[str, list[str]]]:
    seen: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append(self.path)
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", seen
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_served_model_reads_the_alias_past_any_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    with model_server(200, b'{"data": [{"id": "a/b@123"}]}') as (url, seen):
        assert LocalSidecar(tmp_path).served_model(url + "/") == "a/b@123"
    assert seen == ["/v1/models"]


@pytest.mark.parametrize(
    ("status", "body", "why"),
    [
        (503, b"loading", "HTTP 503"),
        (200, b"<html>", "not a model list"),
        (200, b'{"data": []}', "not a model list"),
        (200, b'{"data": [{"id": 3}]}', "not a model list"),
    ],
)
def test_served_model_says_why_not(tmp_path: Path, status: int, body: bytes, why: str) -> None:
    with model_server(status, body) as (url, _), pytest.raises(SidecarError, match=why):
        LocalSidecar(tmp_path).served_model(url)


def test_served_model_with_nothing_listening(tmp_path: Path) -> None:
    with model_server(200, b"") as (url, _):
        pass
    with pytest.raises(SidecarError, match="ConnectionRefusedError"):
        LocalSidecar(tmp_path).served_model(url)


def test_locked_model_needs_an_installed_file(tmp_path: Path) -> None:
    with pytest.raises(SidecarError, match="no model installed"):
        LocalSidecar(tmp_path).locked_model()
