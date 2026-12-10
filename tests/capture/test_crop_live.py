"""K8 live crop (owner): one real ScreenCaptureKit crop of a private TextEdit window.

Opt-in twice, because it records the screen: ``--ax-live`` (Accessibility) and
``SEESAW_LIVE_CROP=1``. It is also skipped when the terminal does not hold Screen Recording
(the preflight never prompts). Run it from the terminal that holds both grants:

    SEESAW_LIVE_CROP=1 uv run pytest --ax-live -m ax_live -k crop -s

It runs ``scripts/k8_crop.py``'s check: no crop with the default config, then exactly one
crop of at most 1 MiB and 1600 px with ``enabled=True``. The JPEG goes to a temporary
directory, never to NATS.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
from pathlib import Path
from types import ModuleType

import pytest

pytestmark = pytest.mark.ax_live

ROOT = Path(__file__).resolve().parents[2]


def _script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("k8_crop", ROOT / "scripts" / "k8_crop.py")
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # its dataclasses look their module up
    spec.loader.exec_module(mod)
    return mod


def test_live_textedit_crop_within_limits_and_none_by_default(tmp_path: Path) -> None:
    if os.environ.get("SEESAW_LIVE_CROP") != "1":
        pytest.skip("owner step: set SEESAW_LIVE_CROP=1 (takes one real screen crop)")
    from seesaw.capture.pyobjc_crops import screen_recording_granted

    if not screen_recording_granted():
        pytest.skip(_script().NO_SCREEN_RECORDING)
    import ax_live

    k8 = _script()
    with tempfile.TemporaryDirectory() as d:
        doc = Path(d) / "SeeSaw K8 crop probe.txt"
        doc.write_text("")
        with ax_live.textedit(doc) as pid:
            assert k8.bring_to_front(pid), "TextEdit's window was not shown in time"
            default = k8.crop_once(pid, tmp_path, enabled=False)
            live = k8.crop_once(pid, tmp_path, enabled=True)
    k8.report(default)
    k8.report(live)
    assert k8.verdict(default, live) == []
    assert default.capture_calls == 0
    assert sys.platform == "darwin"
