"""``seesaw doctor`` on the command line: the exit code is the report's, ``--json`` and
``--wait`` reach it, and the real probes are wired (``run_doctor`` itself is faked: nothing
here runs codesign, launchctl, fnox or NATS)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import seesaw.doctor as doctor_pkg
from seesaw import cli
from seesaw.doctor import Check, DoctorDeps, Report, Status
from seesaw.doctor.probes import (
    LocalSidecar,
    MacCodeSigning,
    MacKeychain,
    MacLaunchd,
    MacSecureInput,
)


class Seen(list[DoctorDeps]):
    status: dict[str, Status]


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Seen:
    monkeypatch.setenv("HOME", str(tmp_path))
    got = Seen()
    got.status = {"value": Status.OK}

    def fake(deps: DoctorDeps) -> Report:
        got.append(deps)
        return Report((Check("x", got.status["value"], "detail"),))

    monkeypatch.setattr(doctor_pkg, "run_doctor", fake)
    return got


@pytest.mark.parametrize(
    ("status", "code"), [(Status.OK, 0), (Status.WARN, 0), (Status.INFO, 0), (Status.FAIL, 1)]
)
def test_exit_code_follows_the_report(seen: Any, status: Status, code: int) -> None:
    seen.status["value"] = status
    assert cli.main(["doctor"]) == code


def test_json_and_wait(seen: Any, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["doctor", "--json", "--wait", "3"]) == 0
    assert json.loads(capsys.readouterr().out)["checks"][0]["name"] == "x"
    assert seen[0].wait_s == 3.0


def test_the_real_probes_are_wired(seen: Any, tmp_path: Path) -> None:
    cli.main(["doctor"])
    deps = seen[0]
    assert deps.home == tmp_path
    assert isinstance(deps.codesign, MacCodeSigning)
    assert isinstance(deps.launchd, MacLaunchd)
    assert isinstance(deps.keychain, MacKeychain)
    assert isinstance(deps.secure_input, MacSecureInput)
    support = tmp_path / "Library" / "Application Support" / "SeeSaw"
    assert deps.sidecar == LocalSidecar(support / "models")
    assert deps.wait_s is None


# --- --url is loopback only (NFR-S1; the same rule as ``seesaw capture --url``) ----------


@pytest.fixture
def no_contact(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record any attempt to fetch a password or build a connector."""
    import seesaw.doctor.bus as bus
    from seesaw import fnox

    touched: list[str] = []

    def fake_fnox_get(name: str, **_: object) -> str:
        touched.append(f"fnox:{name}")
        return "x"

    def fake_connector(url: str):  # type: ignore[no-untyped-def]
        touched.append(f"connect:{url}")

        async def connect(*_: object) -> None:
            raise AssertionError("no connection may be attempted")

        return connect

    monkeypatch.setattr(fnox, "fnox_get", fake_fnox_get)
    monkeypatch.setattr(bus, "connector", fake_connector)
    return touched


@pytest.mark.parametrize(
    "url",
    [
        "nats://10.0.0.5:4222",
        "nats://localhost:4222",
        "nats://user:pw@127.0.0.1:4222",
        "http://127.0.0.1",
    ],
)
def test_a_non_loopback_url_is_refused_before_any_contact(
    seen: Any, no_contact: list[str], capsys: pytest.CaptureFixture[str], url: str
) -> None:
    assert cli.main(["doctor", "--url", url]) == cli.EXIT_CONFIG
    assert no_contact == []
    assert seen == []  # run_doctor never ran
    err = capsys.readouterr().err
    assert err.startswith("seesaw doctor: --url ")
    assert "pw" not in err


@pytest.mark.parametrize("url", ["nats://127.0.0.1:4222", "nats://[::1]:4222"])
def test_a_loopback_url_is_accepted(seen: Any, no_contact: list[str], url: str) -> None:
    assert cli.main(["doctor", "--url", url]) == 0
    assert no_contact == [f"connect:{url}"]


# --- issue #48: --url, then SEESAW_NATS_URL, then capture.toml --------------------------------


def test_the_environment_url_is_used_without_an_argument(
    seen: Any, no_contact: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))  # no capture.toml: the file layer is empty
    monkeypatch.setenv("SEESAW_NATS_URL", "nats://127.0.0.1:4555")
    assert cli.main(["doctor"]) == 0
    assert no_contact == ["connect:nats://127.0.0.1:4555"]
    assert cli.main(["doctor", "--url", "nats://127.0.0.1:4666"]) == 0
    assert no_contact[-1] == "connect:nats://127.0.0.1:4666"


def test_a_bad_environment_url_is_refused_and_named(
    seen: Any,
    no_contact: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("SEESAW_NATS_URL", "nats://10.9.8.7:4222")
    assert cli.main(["doctor"]) == cli.EXIT_CONFIG
    assert no_contact == []
    err = capsys.readouterr().err
    assert err.startswith("seesaw doctor: SEESAW_NATS_URL ")
    assert "10.9.8.7" not in err
