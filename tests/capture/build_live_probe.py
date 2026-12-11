"""Run ``build_live`` in a fresh interpreter with stand-in PyObjC modules (K9a slice C).

Used by ``test_build_live.py`` through ``subprocess``: a fresh interpreter is the only way to
show that a module was *not* imported, since the test process imports ``pyobjc_crops``
elsewhere. Every PyObjC module is served by a meta-path finder that records the import order;
with ``"sck": false`` the crop frameworks (``ScreenCaptureKit``, ``Quartz``) refuse to import,
so any attempt both fails and is recorded. Runs on any OS (nothing real is loaded).

argv[1] is a JSON object: ``{"crops": bool, "sck": bool, "store": bool, "own_loop": bool}``.
Prints one JSON object with what the wiring did.
"""

from __future__ import annotations

import importlib.abc
import importlib.machinery
import json
import sys
from typing import Any
from unittest.mock import MagicMock

ORDER: list[str] = []
STUBBED = ("objc", "ApplicationServices", "Foundation", "AppKit", "CoreFoundation")
CROP_FRAMEWORKS = ("ScreenCaptureKit", "Quartz")


class _Stubs(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def __init__(self, allow_crop_frameworks: bool) -> None:
        self._allow = allow_crop_frameworks

    def find_spec(self, name: str, path: Any, target: Any = None) -> Any:
        if name in STUBBED or name in CROP_FRAMEWORKS:
            if name in CROP_FRAMEWORKS and not self._allow:
                ORDER.append(f"refused:{name}")
                raise ImportError(f"{name} must not be imported")
            return importlib.machinery.ModuleSpec(name, self)
        return None

    def create_module(self, spec: Any) -> Any:
        ORDER.append(spec.name)
        mod = MagicMock(name=spec.name)
        if spec.name == "AppKit":
            app = MagicMock(name="NSApp")
            mod.NSApplication.sharedApplication.side_effect = lambda: (
                ORDER.append("NSApplication.sharedApplication"),
                app,
            )[1]
        return mod

    def exec_module(self, module: Any) -> None:
        return None


class _Publisher:
    async def publish(self, subject: str, data: bytes, msg_id: str) -> None:
        return None


class _Store:
    async def put(self, name: str, data: bytes) -> None:
        return None


def main() -> None:
    opts = json.loads(sys.argv[1])
    sys.meta_path.insert(0, _Stubs(allow_crop_frameworks=opts["sck"]))

    from seesaw.capture.adapters.registry import default_registry
    from seesaw.capture.crops import CropConfig
    from seesaw.capture.pyobjc_runloop import build_live
    from seesaw.capture.runtime import LoopThread
    from seesaw.capture.service import CaptureConfig
    from seesaw.privacy.denylist import Denylist

    class _Scrubber:
        version = "probe"

    scrubber = _Scrubber()
    registry = default_registry()
    denylist = Denylist.default().with_extra(["com.example.Probe"])
    store = _Store()
    loop_thread = LoopThread() if opts["own_loop"] is False else None
    if loop_thread is not None:
        loop_thread.start()
    out: dict[str, Any] = {}
    try:
        live = build_live(
            lambda loop: _Publisher(),
            secure_input=lambda: False,
            secure_field=lambda reader, pid: False,
            config=CaptureConfig(crops=CropConfig(enabled=opts["crops"])),
            denylist=denylist,
            scrubber=scrubber,  # type: ignore[arg-type]
            adapters=registry,
            store=(lambda loop: store) if opts["store"] else None,
            loop_thread=loop_thread,
        )
    except Exception as exc:
        out["error"] = type(exc).__name__
        out["order"] = ORDER
        print(json.dumps(out))
        return
    svc: Any = live.service
    crops: Any = live.crops
    out.update(
        order=ORDER,
        crops_module_imported="seesaw.capture.pyobjc_crops" in sys.modules,
        has_crops=crops is not None,
        has_crop_worker=live.crop_worker is not None,
        scrubber_passed=svc._scrubber is scrubber,
        registry_passed=svc._adapters is registry,
        denylist_passed=svc.denylist is denylist,
        loop_passed=loop_thread is None or live.loop_thread is loop_thread,
        bridge_crops=live.bridge._crops is crops,
        bridge_store=live.bridge._store is (store if crops is not None else None),
        has_window_of=svc._window_of is not None,
    )
    if crops is not None:
        newer = denylist.with_extra(["com.example.Later"])
        svc.set_denylist(newer)
        out.update(
            sink_is_crops=svc._crops == crops.request,
            crops_registry=crops._adapters is registry,
            crops_denylist_live=crops._denylist() is newer,
            crops_enabled=crops.enabled,
            window_of_is_crop_locator=svc._window_of == crops.locate_while_enabled,
            crop_worker_notifies_bridge=live.crop_worker._on_ready == live.bridge.notify,
        )
    if loop_thread is not None:
        import asyncio

        calls: list[str] = []

        async def drain() -> None:
            calls.append("drain")

        live.bridge.notify = lambda: calls.append("notify")  # type: ignore[method-assign]
        live.bridge.drain = drain  # type: ignore[method-assign]
        live.worker.submit = lambda fn, delay_s=0.0: calls.append("submit")  # type: ignore[method-assign]
        live.notify()
        live.submit(lambda: None)
        asyncio.run_coroutine_threadsafe(live.drain(), loop_thread.loop).result(5)
        out["delegated"] = calls
        live.close()
        out["loop_alive_after_close"] = loop_thread.loop.is_running()
        loop_thread.stop()
    print(json.dumps(out))


if __name__ == "__main__":
    main()
