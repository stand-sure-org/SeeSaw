"""Record what TCC thinks of this process as one JSON line, then exit.

Output: ~/Library/Logs/SeeSaw/capture-spike.jsonl (one object per launch).

    open -n "SeeSaw Capture Spike.app"                 # check only
    open -n "SeeSaw Capture Spike.app" --args --prompt # also trigger the TCC prompts

`ax_read` makes a real AX call (focused application of the system-wide element); a
trusted process gets 0 (kAXErrorSuccess), an untrusted one -25211 (kAXErrorAPIDisabled).
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

SPIKE_BUILD = 2  # bumped to force a new CDHash for check (a)
LOG = Path.home() / "Library" / "Logs" / "SeeSaw" / "capture-spike.jsonl"


def _probe(prompt: bool) -> dict:
    import ApplicationServices as AS
    import Quartz
    from AppKit import NSWorkspace
    from Foundation import NSBundle

    if prompt:
        AS.AXIsProcessTrustedWithOptions({AS.kAXTrustedCheckOptionPrompt: True})
        Quartz.CGRequestScreenCaptureAccess()

    system_wide = AS.AXUIElementCreateSystemWide()
    AS.AXUIElementSetMessagingTimeout(system_wide, 0.1)
    err, _focused = AS.AXUIElementCopyAttributeValue(
        system_wide, AS.kAXFocusedApplicationAttribute, None
    )

    # Second read on the frontmost app's own element: separates a system-wide
    # element quirk from a real TCC denial (-25211 = API disabled).
    front = NSWorkspace.sharedWorkspace().frontmostApplication()
    app_el = AS.AXUIElementCreateApplication(front.processIdentifier())
    AS.AXUIElementSetMessagingTimeout(app_el, 0.1)
    app_err, _win = AS.AXUIElementCopyAttributeValue(app_el, AS.kAXFocusedWindowAttribute, None)

    bundle = NSBundle.mainBundle()
    return {
        "bundle_path": str(bundle.bundlePath()),
        "bundle_id": str(bundle.bundleIdentifier()),
        "executable": sys.executable,
        "ax_trusted": bool(AS.AXIsProcessTrusted()),
        "ax_read": int(err),
        "ax_read_app": int(app_err),
        "front_app": str(front.bundleIdentifier()),
        "spike_build": SPIKE_BUILD,
        "screen_capture": bool(Quartz.CGPreflightScreenCaptureAccess()),
    }


def run(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    record: dict = {
        "ts_ms": int(time.time() * 1000),
        "pid": os.getpid(),
        "ppid": os.getppid(),
        "launchd_label": os.environ.get("XPC_SERVICE_NAME"),
        "prompt": "--prompt" in argv,
    }
    try:
        record.update(_probe(record["prompt"]))
    except Exception as exc:  # spike: record the failure instead of crashing silently
        record["error"] = f"{type(exc).__name__}: {exc}"
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, separators=(",", ":")) + "\n")
    print(json.dumps(record))
    return 0 if "error" not in record else 1
