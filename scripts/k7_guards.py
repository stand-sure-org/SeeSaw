"""K7 manual check (dev only; macOS): the secure-input and secure-field guards suppress
capture, shown with the live counters. Nothing is published and no captured content is
printed: each second one frame goes through the real pipeline (``peek``'s no-publish
service, real reader, real guards), and only the guard states, the drop reasons and the
counters are shown.

    uv run python scripts/k7_guards.py password [--seconds 20]
        Opens ``scripts/secure_field_window.py`` (a window titled "SeeSaw K7 probe" whose
        focused element is a password field with a synthetic value) and captures THAT app
        once a second. Click into the field if the window did not come to the front. Every
        frame with the field focused must be dropped: ``secure_input`` while the field is
        key in the active app (AppKit turns secure event input on), else ``secure_field``.

    uv run python scripts/k7_guards.py secure-input [--seconds 30]
        Captures the FRONTMOST app once a second. Turn on Terminal > Secure Keyboard Entry
        and bring Terminal to the front while it runs: those frames must drop as
        ``secure_input``. Switch back to see capture resume.

Exit status: 0 if no frame was captured while a guard should have been up (secure input
on, or the focus seen as secure) and at least one such frame was tested; 1 if one leaked,
or if no guard was ever up (inconclusive: e.g. the field never took focus); 2 if not on
macOS or not trusted for Accessibility. A frame of the probe captured before its field
takes focus is not a leak (it holds no secret) and is shown as captured.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROBE_BUNDLE = "dev.seesaw.k7-probe"
"""A bundle id for the probe window (a bare Python process has none; an empty one is
denylisted, which would prove nothing)."""
SHOWN = ("secure_input", "secure_field", "guard_error", "ax_timeout", "ax_budget", "ax_error")


def watch(
    seconds: float,
    target: Callable[[], object],
    *,
    expect_suppressed: Callable[[bool, bool], bool],
) -> int:
    """One frame a second for ``target()`` (an ``AppInfo`` or None). Prints the guard state
    and the drop reasons; returns the number of frames captured while
    ``expect_suppressed(secure_input_on, focus_secure)`` said they must not be. Returns -1
    (inconclusive) if no tick ever had a guard condition to test."""
    from seesaw.capture.guards import CarbonSecureInput, focus_is_secure, secure_input_holder
    from seesaw.capture.peek import PeekDeps, capture_service
    from seesaw.capture.pyobjc_ax import ax_frames, is_trusted
    from seesaw.capture.pyobjc_runloop import CFRunLoopRun

    if not is_trusted():
        print("k7_guards: grant Accessibility to this terminal app first", file=sys.stderr)
        sys.exit(2)
    runloop = CFRunLoopRun()
    frames = ax_frames()
    secure_input = CarbonSecureInput()
    deps = PeekDeps(
        frames=frames,
        frontmost=lambda: None,
        trusted=is_trusted,
        secure_input=secure_input,
        wait=runloop.spin,
    )
    service = capture_service(deps)
    launched: set[int] = set()
    leaks = 0
    tested = 0
    end = time.monotonic() + seconds
    tick = 0
    while time.monotonic() < end:
        runloop.spin(1.0)  # keeps NSWorkspace current
        tick += 1
        app = target()
        if app is None:
            print(f"t={tick:3}s no app")
            continue
        pid, bundle = app.pid, app.bundle_id  # type: ignore[attr-defined]
        if pid not in launched:
            service.on_launch(app)  # type: ignore[arg-type]
            launched.add(pid)
        try:
            on = secure_input()
        except Exception as exc:
            on = True
            print(f"  IsSecureEventInputEnabled failed ({type(exc).__name__}): counts as on")
        holder = secure_input_holder() if on else None
        field = focus_is_secure(frames().reader(), pid)
        before = service.counters()
        service.signal(pid, "activate")
        time.sleep(0.005)  # past the 1 ms debounce
        service.step()
        captured = len(service.take_outbox())  # dropped unread: nothing is printed or sent
        delta = service.counters() - before
        outcome = "captured (not published)" if captured else _reasons(delta)
        must = expect_suppressed(on, field)
        tested += must
        if captured and must:
            leaks += 1
            outcome += "  <-- LEAK: a guard should have been up"
        print(
            f"t={tick:3}s {bundle[:48]:48} pid={pid:<6} secure_input={'on ' if on else 'off'}"
            f" holder={holder} focus_secure={field}  -> {outcome}"
        )
    counters = service.counters()
    print("counters:", {k: counters[k] for k in SHOWN} | {"queued": counters["queued"]})
    if leaks:
        print(f"FAIL: {leaks} leaked")
        return leaks
    if not tested:
        print("INCONCLUSIVE: no guard was ever up (no secure focus, no secure input)")
        return -1
    print(f"PASS: suppressed all {tested} frames that had a guard up")
    return 0


def _reasons(delta: Counter[str]) -> str:
    reasons = sorted(k for k, v in delta.items() if v > 0 and k not in ("debounced", "queued"))
    return "dropped: " + (", ".join(reasons) or "nothing due")


def password(seconds: float) -> int:
    from seesaw.capture.ports import AppInfo

    proc = subprocess.Popen(  # noqa: S603 - this interpreter and a repo script
        [sys.executable, str(ROOT / "scripts" / "secure_field_window.py"), "--seconds",
         str(seconds + 10)],
        stdout=subprocess.PIPE,
        text=True,
    )  # fmt: skip
    try:
        line = proc.stdout.readline() if proc.stdout is not None else ""
        if not line.startswith("ready "):
            print("k7_guards: the probe window did not start", file=sys.stderr)
            return 1
        app = AppInfo(int(line.split()[1]), PROBE_BUNDLE, "SeeSaw K7 probe")
        print("probe window up: click into its password field if it is not in front")
        return watch(seconds, lambda: app, expect_suppressed=lambda on, field: on or field)
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def secure_input_mode(seconds: float) -> int:
    from seesaw.capture.pyobjc_runloop import frontmost_app

    print("turn on Terminal > Secure Keyboard Entry, then bring Terminal to the front")
    return watch(seconds, frontmost_app, expect_suppressed=lambda on, field: on)


def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="k7_guards")
    sub = parser.add_subparsers(dest="mode", required=True)
    p = sub.add_parser("password")
    p.add_argument("--seconds", type=float, default=20.0)
    s = sub.add_parser("secure-input")
    s.add_argument("--seconds", type=float, default=30.0)
    args = parser.parse_args(argv)
    if sys.platform != "darwin":
        print("k7_guards: macOS only", file=sys.stderr)
        return 2
    leaks = password(args.seconds) if args.mode == "password" else secure_input_mode(args.seconds)
    return 1 if leaks else 0  # -1 (inconclusive) also exits 1


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
