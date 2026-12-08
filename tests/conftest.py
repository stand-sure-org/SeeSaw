"""Live Accessibility tests (``@pytest.mark.ax_live``) are opt-in (K5).

They launch and read real apps (TextEdit), so they never run by default or in CI. Run them
on a Mac whose terminal holds the Accessibility grant:

    uv run pytest --ax-live -m ax_live

Without the grant they are skipped with the steps to take. Nothing here asks for the grant:
``AXIsProcessTrusted()`` only reads it (the prompting variant is never called).
"""

from __future__ import annotations

import sys

import pytest

LIVE_HOWTO = (
    "grant Accessibility to this terminal app (System Settings > Privacy & Security > "
    "Accessibility; on macOS 27 'Device Control and Data Access'), then run "
    "`uv run pytest --ax-live -m ax_live`"
)


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--ax-live",
        action="store_true",
        default=False,
        help="run the live Accessibility tests (macOS, needs the Accessibility grant)",
    )


def _live_skip_reason(config: pytest.Config) -> str | None:
    if not config.getoption("--ax-live"):
        return "live AX test: run with --ax-live (" + LIVE_HOWTO + ")"
    if sys.platform != "darwin":
        return "live AX test: macOS only"
    from seesaw.capture.pyobjc_ax import is_trusted

    if not is_trusted():
        return "live AX test: this process is not trusted for Accessibility; " + LIVE_HOWTO
    return None


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    live = [item for item in items if item.get_closest_marker("ax_live")]
    if not live:
        return
    reason = _live_skip_reason(config)
    if reason is None:
        return
    for item in live:
        item.add_marker(pytest.mark.skip(reason=reason))
