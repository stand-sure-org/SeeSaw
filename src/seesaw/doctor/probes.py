"""The doctor's real probes on macOS: ``codesign``, ``launchctl print``, ``security``,
``ps``, the sidecar's model list and the secure-input state. Read-only. Every subprocess goes
through ``run``: an argv list (no shell), stdin closed, a timeout; a failure to run is a
``ProbeError`` naming only the exception type.
"""

from __future__ import annotations

import json
import plistlib
import re
import subprocess
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from seesaw.doctor.ports import AgentState, SecureInputState, Signature, SigningPrereqs
from seesaw.gate.julia import check_url
from seesaw.sidecar.model import SidecarError, verify

TIMEOUT_S = 15.0
"""Per subprocess; ``codesign --verify --deep`` walks ~110 Mach-O files."""
_DETAIL_CHARS = 200
_REPLY_MAX = 64 * 1024


class ProbeError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class Done:
    code: int
    out: str
    err: str


Runner = Callable[[list[str], float], Done]


def run(argv: list[str], timeout_s: float) -> Done:
    try:
        p = subprocess.run(  # noqa: S603 - fixed tools, argv list, no shell
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise ProbeError("TimeoutExpired") from None
    except OSError as exc:
        raise ProbeError(type(exc).__name__) from None
    return Done(p.returncode, p.stdout, p.stderr)


# --- codesign ------------------------------------------------------------------------------------


def _fields(text: str) -> list[tuple[str, str]]:
    return [(k, v) for k, sep, v in (ln.partition("=") for ln in text.splitlines()) if sep and k]


@dataclass(frozen=True, slots=True)
class MacCodeSigning:
    run: Runner = run

    def inspect(self, app: Path) -> Signature:
        path = str(app)
        dv = self.run(["codesign", "-dv", "--verbose=4", path], TIMEOUT_S)
        if dv.code != 0:
            raise ProbeError("CodesignFailed")
        info = _fields(dv.err + dv.out)  # codesign -d writes to stderr
        one = dict(info)
        flags = one.get("CodeDirectory v", "")
        team = one.get("TeamIdentifier")
        dr = self.run(["codesign", "-d", "-r-", path], TIMEOUT_S)
        m = re.search(r"designated => (.+)", dr.out + dr.err)
        ent = self.run(["codesign", "-d", "--entitlements", "-", "--xml", path], TIMEOUT_S)
        try:
            entitlements = plistlib.loads(ent.out.encode()) if ent.out.strip() else {}
        except Exception:
            entitlements = {}
        verify = self.run(["codesign", "--verify", "--deep", "--strict", path], TIMEOUT_S)
        lines = (verify.err or verify.out).strip().splitlines()
        return Signature(
            identifier=one.get("Identifier"),
            authority=tuple(v for k, v in info if k == "Authority"),
            team_id=None if team in (None, "not set") else team,
            adhoc=one.get("Signature") == "adhoc" or "(adhoc)" in flags,
            runtime="runtime" in flags,
            requirement=m[1].strip() if m else None,
            entitlements=entitlements if isinstance(entitlements, dict) else {},
            verified=verify.code == 0,
            verify_detail=(lines[-1] if lines else "valid")[:_DETAIL_CHARS],
        )


# --- launchctl -----------------------------------------------------------------------------------


def parse_launchctl(text: str) -> AgentState:
    """The service's own (one-tab) keys; nested blocks (endpoints, ...) are ignored."""
    top: dict[str, str] = {}
    for ln in text.splitlines():
        m = re.fullmatch(r"\t([a-z][a-z ]*?) = (.*)", ln)
        if m and m[1] not in top:
            top[m[1]] = m[2].strip()

    def number(key: str) -> int | None:
        v = top.get(key, "")
        return int(v) if v.lstrip("-").isdigit() else None

    return AgentState(
        loaded=True,
        state=top.get("state"),
        pid=number("pid"),
        runs=number("runs"),
        last_exit=top.get("last exit code"),
    )


@dataclass(frozen=True, slots=True)
class MacLaunchd:
    uid: int
    run: Runner = run

    def state(self, label: str) -> AgentState:
        done = self.run(["launchctl", "print", f"gui/{self.uid}/{label}"], TIMEOUT_S)
        if done.code != 0:
            return AgentState(False, None, None, None, None)
        return parse_launchctl(done.out)


# --- keychain (S1 signing prerequisites) ---------------------------------------------------------


@dataclass(frozen=True, slots=True)
class MacKeychain:
    run: Runner = run

    def prereqs(self) -> SigningPrereqs:
        find = self.run(
            ["security", "find-certificate", "-a", "-c", "Developer ID Certification Authority"],
            TIMEOUT_S,
        )
        trust = self.run(["security", "dump-trust-settings"], TIMEOUT_S)  # the user domain
        override = re.search(r"^Cert \d+: Developer ID Application", trust.out, re.MULTILINE)
        return SigningPrereqs(
            g2_intermediate=find.code == 0 and "G2" in find.out,
            leaf_trust_override=override is not None,
        )


# --- the sidecar (julia-eval DESIGN 9.3.1) ----------------------------------------------------


@dataclass(frozen=True, slots=True)
class LocalSidecar:
    models: Path
    timeout_s: float = 5.0

    def locked_model(self) -> str:
        return verify(self.models).alias

    def served_model(self, url: str) -> str:
        check_url(url)
        # No proxy, as for the gate's own client: a system proxy would answer for 127.0.0.1.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(url.rstrip("/") + "/v1/models", timeout=self.timeout_s) as resp:
                alias = json.loads(resp.read(_REPLY_MAX))["data"][0]["id"]
        except urllib.error.HTTPError as exc:
            exc.close()
            raise SidecarError(f"HTTP {exc.code}") from None
        except OSError as exc:
            raise SidecarError(type(getattr(exc, "reason", exc)).__name__) from None
        except (ValueError, KeyError, IndexError, TypeError):
            raise SidecarError("not a model list") from None
        if not isinstance(alias, str) or not alias.isprintable():
            raise SidecarError("not a model list")
        return alias[:_DETAIL_CHARS]


# --- secure input --------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class MacSecureInput:
    run: Runner = run

    def state(self) -> SecureInputState:
        from seesaw.capture.guards import CarbonSecureInput, secure_input_holder

        probe = CarbonSecureInput()
        if not probe.available:
            return SecureInputState(None, None, None)
        if not probe():
            return SecureInputState(False, None, None)
        pid = secure_input_holder()
        name = None
        if pid is not None:
            try:
                ps = self.run(["ps", "-p", str(pid), "-o", "comm="], TIMEOUT_S)
                name = Path(ps.out.strip()).name or None if ps.code == 0 else None
            except ProbeError:
                name = None
        return SecureInputState(True, pid, name)
