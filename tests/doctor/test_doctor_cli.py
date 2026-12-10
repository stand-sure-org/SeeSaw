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
from seesaw.doctor.probes import MacCodeSigning, MacKeychain, MacLaunchd, MacSecureInput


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
    assert deps.wait_s is None
