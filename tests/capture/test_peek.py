"""K6: ``seesaw peek``, one capture of the frontmost app, printed and never published.

The pipeline is the real one (registry, reader over the recording fake API, scrubber, URL
sanitiser) with fake deps for the macOS edges. The by-construction test runs the CLI in a
fresh interpreter under an audit hook: no socket, no file opened for writing, and no
``nats`` import, whatever the frontmost app.
"""

from __future__ import annotations

import io
import json
import os
import random
import subprocess
import sys
import textwrap
from pathlib import Path

from fake_ax_api import FakeAxApi, textedit_like
from planted import github_pat

from seesaw.capture.axreader import AxFrames
from seesaw.capture.peek import UNTRUSTED, PeekDeps, peek
from seesaw.capture.ports import AppInfo

PID = 4242
TEXTEDIT = AppInfo(pid=PID, bundle_id="com.apple.TextEdit", name="TextEdit")
KEYCHAIN = AppInfo(pid=PID, bundle_id="com.apple.keychainaccess", name="Keychain Access")
TESTS = Path(__file__).resolve().parent


def deps(
    api: FakeAxApi,
    app: AppInfo | None = TEXTEDIT,
    *,
    trusted: bool = True,
    secure_input: bool = False,
) -> tuple[PeekDeps, list[float]]:
    waited: list[float] = []
    return (
        PeekDeps(
            frames=AxFrames(api, clock=api.clock),
            frontmost=lambda: app,
            trusted=lambda: trusted,
            secure_input=lambda: secure_input,
            wait=waited.append,
        ),
        waited,
    )


def run(d: PeekDeps, delay_s: float = 3.0) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = peek(d, delay_s=delay_s, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def test_peek_prints_the_scrubbed_event_after_the_delay() -> None:
    secret = github_pat(random.Random(3))  # noqa: S311 - test data
    api, _, _ = textedit_like(PID, text=f"token = {secret}\nhello")
    d, waited = deps(api)
    code, out, _ = run(d, 3.0)
    assert code == 0
    assert waited == [3.0]
    assert "never publishes" in out
    body = json.loads(out.split("\n", 1)[1])
    assert body["app"]["bundle_id"] == "com.apple.TextEdit"
    assert body["window"]["title"] == "notes.txt"
    assert secret not in out
    assert "REDACTED" in body["text"]["value"]
    assert body["privacy"]["redactions"]


def test_untrusted_exits_non_zero_with_steps_and_reads_nothing() -> None:
    api, _, _ = textedit_like(PID)
    d, waited = deps(api, trusted=False)
    code, out, err = run(d)
    assert code == 3
    assert err.strip() == UNTRUSTED
    assert "Accessibility" in err
    assert out == ""
    assert api.calls == []
    assert waited == []


def test_a_denylisted_frontmost_app_is_dropped_without_an_ax_call() -> None:
    api, _, _ = textedit_like(PID)
    d, _ = deps(api, KEYCHAIN)
    code, out, _ = run(d)
    assert code == 4
    assert json.loads(out)["dropped"] == ["denylist"]
    assert api.calls == []


def test_a_secure_focus_is_dropped_and_its_value_never_read() -> None:
    api, _, field_ = textedit_like(PID, secure=True)
    d, _ = deps(api)
    code, out, _ = run(d)
    assert code == 4
    assert json.loads(out)["dropped"] == ["secure_field"]
    assert "AXValue" not in api.reads_of(field_)
    assert "hunter2" not in out


def test_secure_input_drops_before_any_ax_call() -> None:
    api, _, _ = textedit_like(PID)
    d, _ = deps(api, secure_input=True)
    code, out, _ = run(d)
    assert code == 4
    assert json.loads(out)["dropped"] == ["secure_input"]
    assert api.calls == []


def test_a_hung_frontmost_app_is_dropped_as_ax_timeout() -> None:
    api, _, _ = textedit_like(PID)
    api.apps[PID].hung = True
    d, _ = deps(api)
    code, out, _ = run(d)
    assert code == 4
    assert json.loads(out)["dropped"] == ["ax_timeout"]


def test_no_frontmost_app() -> None:
    api, _, _ = textedit_like(PID)
    d, _ = deps(api, None)
    code, _, err = run(d)
    assert code == 1
    assert "no frontmost" in err


AUDIT = textwrap.dedent(
    """
    import os, sys
    seen = []
    WRITE = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
    BAD = {"socket.__new__", "socket.connect", "socket.bind", "socket.getaddrinfo",
           "os.mkdir", "os.rename", "os.remove", "os.unlink", "os.rmdir", "os.truncate",
           "shutil.copyfile", "shutil.move", "subprocess.Popen", "os.system"}

    def hook(event, args):
        if event == "open":
            path, mode, flags = args
            if (mode and any(c in str(mode) for c in "wax+")) or (flags or 0) & WRITE:
                seen.append(("open-for-write", str(path)))
        elif event in BAD:
            seen.append((event,))

    sys.addaudithook(hook)

    import fake_ax_api
    import seesaw.capture.peek as peek
    from seesaw.capture.axreader import AxFrames
    from seesaw.capture.ports import AppInfo

    api, _, _ = fake_ax_api.textedit_like(4242)
    app = AppInfo(pid=4242, bundle_id="com.apple.TextEdit", name="TextEdit")
    peek._live_deps = lambda: peek.PeekDeps(
        frames=AxFrames(api, clock=api.clock), frontmost=lambda: app,
        trusted=lambda: True, secure_input=lambda: False, wait=lambda s: None)

    import seesaw.cli as cli
    code = getattr(cli, "ma" + "in")(["peek", "--delay", "0"])
    sys.stdout.flush()
    print("AUDIT", code, repr(seen), "nats" in sys.modules,
          any(m.startswith("seesaw.nats") for m in sys.modules), file=sys.stderr)
    """
)


def test_peek_cannot_publish_or_write_by_construction() -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(TESTS), env.get("PYTHONPATH", "")])
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(  # noqa: S603 - this interpreter, fixed script
        [sys.executable, "-B", "-c", AUDIT],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )
    audit = [line for line in proc.stderr.splitlines() if line.startswith("AUDIT ")]
    assert audit, proc.stderr
    assert audit[-1] == "AUDIT 0 [] False False", proc.stderr
    assert '"bundle_id": "com.apple.TextEdit"' in proc.stdout


def test_peek_module_builds_no_publisher() -> None:
    """A second, static guard: peek never names a publisher, NATS or the flush path."""
    src = (TESTS.parents[1] / "src/seesaw/capture/peek.py").read_text()
    code = "\n".join(line for line in src.splitlines() if not line.lstrip().startswith("#"))
    body = code.split('"""', 2)[2]  # skip the module docstring, which explains all this
    for word in ("nats", "RawPublisher", ".flush(", "AsyncBridge", "LoopThread", "open("):
        assert word not in body, word


# --- NSWorkspace -> AppInfo (K6 pyobjc_runloop, no PyObjC needed) ---------------------------


class _Running:
    def __init__(self, pid: int, bundle: str | None, name: str | None, policy: int) -> None:
        self._v = (pid, bundle, name, policy)

    def processIdentifier(self) -> int:
        return self._v[0]

    def bundleIdentifier(self) -> str | None:
        return self._v[1]

    def localizedName(self) -> str | None:
        return self._v[2]

    def activationPolicy(self) -> int:
        return self._v[3]


def test_app_info_maps_regular_apps_only() -> None:
    from seesaw.capture.pyobjc_runloop import app_info

    assert app_info(_Running(7, "com.apple.TextEdit", "TextEdit", 0)) == AppInfo(
        7, "com.apple.TextEdit", "TextEdit"
    )
    assert app_info(_Running(8, "com.example.menubar", "Menu", 1)) is None  # accessory
    assert app_info(_Running(9, None, None, 0)) == AppInfo(9, "", "")  # fails closed later
    assert app_info(None) is None


def test_api_disabled_behind_a_stale_true_hint_exits_3() -> None:
    """The owner's probe: AXIsProcessTrusted() stays True after a revoke while every AX call
    answers -25211. Peek must say "not trusted", not report a drop."""
    api, _, _ = textedit_like(PID)
    api.apps[PID].errors = {"*": -25211}
    d, _ = deps(api)
    code, out, err = run(d)
    assert code == 3
    assert err.strip() == UNTRUSTED
    assert out == ""
