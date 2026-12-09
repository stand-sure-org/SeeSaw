"""A throw-away window with a focused password field (K7 live check; dev only; macOS).

    uv run python scripts/secure_field_window.py [--seconds 120] [--no-activate]

Opens one window titled ``SeeSaw K7 probe`` holding an ``NSSecureTextField`` (AX subrole
``AXSecureTextField``) that is the window's first responder, with a synthetic value made at
run time (never a real secret). It prints ``ready <pid>`` on stdout once the window is up,
then runs until it is terminated, or quits by itself after ``--seconds`` so a leftover never
lingers. The ``ax_live`` password-field test and ``scripts/k7_guards.py password`` launch it;
SeeSaw must see the field as secure and never request its value.

While this window is key in the active app, AppKit turns secure event input on, so the
secure-input guard is up too. By default it asks to be activated; macOS may refuse an app
started from a terminal (cooperative activation), in which case click the window.
"""

from __future__ import annotations

import argparse
import secrets
import sys

TITLE = "SeeSaw K7 probe"


def run(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(prog="secure_field_window")
    parser.add_argument("--seconds", type=float, default=120.0)
    parser.add_argument("--no-activate", action="store_true")
    args = parser.parse_args(argv)
    if sys.platform != "darwin":
        sys.exit("secure_field_window: macOS only")

    import AppKit
    import Foundation

    app = AppKit.NSApplication.sharedApplication()
    app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyRegular)
    style = AppKit.NSWindowStyleMaskTitled | AppKit.NSWindowStyleMaskClosable
    window = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        Foundation.NSMakeRect(200, 200, 360, 120), style, AppKit.NSBackingStoreBuffered, False
    )
    window.setTitle_(TITLE)
    field = AppKit.NSSecureTextField.alloc().initWithFrame_(Foundation.NSMakeRect(20, 40, 320, 24))
    field.setStringValue_("k7-probe-" + secrets.token_hex(6))  # synthetic, made at run time
    window.contentView().addSubview_(field)
    window.makeKeyAndOrderFront_(None)
    window.makeFirstResponder_(field)
    if not args.no_activate:
        app.activateIgnoringOtherApps_(True)

    def stop() -> None:
        app.terminate_(None)

    Foundation.NSTimer.scheduledTimerWithTimeInterval_repeats_block_(
        max(1.0, args.seconds), False, lambda _timer: stop()
    )
    print(f"ready {Foundation.NSProcessInfo.processInfo().processIdentifier()}", flush=True)
    app.run()


if __name__ == "__main__":
    run(sys.argv[1:])
