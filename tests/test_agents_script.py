"""``scripts/seesaw-agents.sh`` (K9b), run for real but only ever against a temporary HOME,
with launchctl, uv, ditto and codesign replaced by recording stubs on PATH. Nothing here can
load an agent: the stubs are the only launchctl the script can find, and each test asserts
the stub saw exactly the calls it expected.
"""

from __future__ import annotations

import os
import plistlib
import shlex
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from seesaw.capture.config import read_settings

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "seesaw-agents.sh"
GATE = "com.standsure.seesaw.gate"
CAPTURE = "com.standsure.seesaw.capture"
SIDECAR = "com.standsure.seesaw.sidecar"
APP = "SeeSaw Capture"

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="bash script")

STUB = """#!/bin/sh
printf '%s' "$(basename "$0")" >> "$STUB_LOG"
for a in "$@"; do printf ' %s' "$a" >> "$STUB_LOG"; done
printf '\\n' >> "$STUB_LOG"
"""

LAUNCHCTL = (
    STUB
    + """
# Like launchd: the loaded set lives in $FAKE_STATE/loaded; bootout removes a label, but it
# still prints as loaded for $FAKE_LINGER more prints (launchd tears a job down after bootout
# returns), and bootstrap of a label that still prints as loaded fails with 5, as on macOS.
S="$FAKE_STATE"
lingers() {
  n=$(/bin/cat "$S/linger.$1" 2>/dev/null || echo 0)
  [ "$n" -gt 0 ]
}
loaded() {
  /usr/bin/grep -qx "$1" "$S/loaded" && return 0
  if lingers "$1"; then
    echo $(( $(/bin/cat "$S/linger.$1") - 1 )) > "$S/linger.$1"
    return 0
  fi
  return 1
}
case "$1" in
print)
  l="${2##*/}"
  if loaded "$l"; then echo "state = running"; exit 0; fi
  echo "Could not find service" >&2
  exit 113 ;;
bootout)
  l="${2##*/}"
  /usr/bin/grep -vx "$l" "$S/loaded" > "$S/next" || true
  /bin/cat "$S/next" > "$S/loaded"
  echo "${FAKE_LINGER:-0}" > "$S/linger.$l"
  exit "${FAKE_BOOTOUT_EXIT:-0}" ;;
bootstrap)
  l=$(/usr/bin/basename "$3" .plist)
  if /usr/bin/grep -qx "$l" "$S/loaded" || lingers "$l"; then
    echo "Bootstrap failed: 5: Input/output error" >&2
    exit 5
  fi
  echo "$l" >> "$S/loaded" ;;
esac
"""
)

UV = (
    STUB
    + """
if [ "$1" = python ] && [ "$2" = dir ]; then
  [ "${FAKE_UV_PYTHON_DIR_FAIL:-}" = 1 ] && exit 1
  echo "$FAKE_UV_PYTHON_DIR"; exit 0
fi
if [ "$1" = export ]; then
  while [ $# -gt 0 ]; do [ "$1" = -o ] && printf 'x==1 --hash=sha256:00\\n' > "$2"; shift; done
fi
"""
)

DITTO = STUB + 'cp -R "$1" "$2"\n'
# mv -- SRC DST: logged, then really moved; FAKE_MV_FAIL=SRC makes that one rename fail.
MV = (
    STUB
    + '[ "$2" = "${FAKE_MV_FAIL:-}" ] && exit 1\n'
    # FAKE_MV_KILL=SRC: SIGTERM the script mid-swap and "succeed" without moving anything.
    + 'if [ "$2" = "${FAKE_MV_KILL:-}" ]; then kill -TERM "$PPID"; exit 0; fi\n'
    + 'exec /bin/mv "$@"\n'
)
CODESIGN = STUB + 'exit "${FAKE_CODESIGN_EXIT:-0}"\n'
# plutil -convert xml1 -o - -- FILE, as on macOS (CI has no plutil): binary or XML in, XML out.
PLUTIL = (
    f"#!{sys.executable}\n"
    "import plistlib, sys\n"
    "with open(sys.argv[-1], 'rb') as f:\n"
    "    sys.stdout.buffer.write(plistlib.dumps(plistlib.load(f)))\n"
)


@dataclass
class Rig:
    home: Path
    log: Path
    env: dict[str, str]

    def run(
        self,
        *args: str,
        loaded: str = "",
        codesign: int = 0,
        mv_fail: str = "",
        mv_kill: str = "",
        linger: int = 0,
    ) -> subprocess.CompletedProcess:
        state = self.home.parent / "launchd"
        state.mkdir(exist_ok=True)
        for old in state.iterdir():
            old.unlink()
        (state / "loaded").write_text("".join(f"{x}\n" for x in loaded.split()))
        env = self.env | {
            "FAKE_STATE": str(state),
            "FAKE_LINGER": str(linger),
            "FAKE_CODESIGN_EXIT": str(codesign),
            "FAKE_MV_FAIL": mv_fail,
            "FAKE_MV_KILL": mv_kill,
        }
        return subprocess.run(  # noqa: S603 - our own script, fixed arguments
            ["/bin/bash", str(SCRIPT), *args],  # macOS: bash 3.2, as the owner runs it
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def calls(self, tool: str = "") -> list[list[str]]:
        if not self.log.exists():
            return []
        rows = [ln.split(" ") for ln in self.log.read_text().splitlines()]
        return [r for r in rows if not tool or r[0] == tool]

    def lines(self, *tools: str) -> list[str]:
        """Raw stub-log lines (paths here have spaces) of the given tools, in order;
        launchctl's read-only ``print`` left out."""
        if not self.log.exists():
            return []
        rows = self.log.read_text().splitlines()
        return [
            r for r in rows if r.split(" ", 1)[0] in tools and not r.startswith("launchctl print")
        ]

    def launchctl_changes(self) -> list[list[str]]:
        return [r for r in self.calls("launchctl") if r[1] != "print"]

    @property
    def agents(self) -> Path:
        return self.home / "Library" / "LaunchAgents"

    @property
    def support(self) -> Path:
        return self.home / "Library" / "Application Support" / "SeeSaw"

    def plist(self, label: str) -> dict:
        return plistlib.loads((self.agents / f"{label}.plist").read_bytes())

    @property
    def app(self) -> Path:
        return self.home / "Applications" / f"{APP}.app"

    def fake_app(self, where: Path) -> Path:
        app = where / f"{APP}.app"
        exe = app / "Contents" / "MacOS" / APP
        exe.parent.mkdir(parents=True)
        exe.write_text("#!/bin/sh\n")
        exe.chmod(0o755)
        return app


def _stub(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text(body)
    path.chmod(0o755)


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    home = tmp_path / "home"
    home.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (
        ("launchctl", LAUNCHCTL),
        ("uv", UV),
        ("ditto", DITTO),
        ("codesign", CODESIGN),
        ("mv", MV),
        ("plutil", PLUTIL),
    ):
        _stub(bin_dir, name, body)
    # The venv's seesaw (uv is a stub, so it builds nothing): the real CLI, this interpreter;
    # only ``sidecar`` is faked and logged, since fetching the model is a 168 MB download.
    seesaw = home / "Library" / "Application Support" / "SeeSaw" / "venv" / "bin" / "seesaw"
    seesaw.parent.mkdir(parents=True)
    seesaw.write_text(
        '#!/bin/sh\nif [ "$1" = sidecar ]; then echo "seesaw $*" >> "$STUB_LOG"; '
        'exit "${FAKE_FETCH_EXIT:-0}"; fi\n'
        f'exec {shlex.quote(sys.executable)} -m seesaw.cli "$@"\n'
    )
    seesaw.chmod(0o755)
    fnox = bin_dir / "fnox"
    _stub(bin_dir, "fnox", "#!/bin/sh\nexit 1\n")
    _stub(bin_dir, "llama-server", "#!/bin/sh\nexit 1\n")
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    env = {
        "HOME": str(home),
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "TMPDIR": str(tmp),
        "STUB_LOG": str(tmp_path / "stub.log"),
        "PYTHONPATH": str(ROOT / "src"),
        "FAKE_UV_PYTHON_DIR": str(tmp_path / "uv-python"),
    }
    r = Rig(home=home, log=tmp_path / "stub.log", env=env)
    r.env["FNOX_ARG"] = str(fnox)
    r.env["LLAMA_ARG"] = str(bin_dir / "llama-server")
    return r


def _install(rig: Rig, *extra: str, **kw: object) -> subprocess.CompletedProcess:
    tools = ("--fnox", rig.env["FNOX_ARG"], "--llama-server", rig.env["LLAMA_ARG"])
    return rig.run("install", *tools, *extra, **kw)  # type: ignore[arg-type]


def _tree(root: Path) -> set[str]:
    return {str(p.relative_to(root)) for p in root.rglob("*")}


# --- dry run -------------------------------------------------------------------------------


def test_dry_run_changes_nothing_and_loads_nothing(rig: Rig) -> None:
    before = _tree(rig.home)
    done = _install(rig, "--dry-run", "--load", "--app", str(rig.fake_app(rig.home.parent)))
    assert done.returncode == 0, done.stderr
    assert _tree(rig.home) == before
    assert rig.launchctl_changes() == []
    assert rig.calls("ditto") == []
    out = done.stdout
    assert "would run: launchctl bootstrap" in out
    assert "would run: ditto" in out
    assert "init-config" in out
    assert "sidecar fetch" in out
    assert rig.calls("seesaw") == []
    assert not (rig.support / "capture.toml").exists()


def test_dry_run_without_load_does_not_plan_a_bootstrap(rig: Rig) -> None:
    done = _install(rig, "--dry-run")
    assert done.returncode == 0, done.stderr
    assert "bootstrap" not in done.stdout
    assert "bootout" not in done.stdout
    assert rig.launchctl_changes() == []


# --- install -------------------------------------------------------------------------------


def test_install_writes_files_but_loads_nothing_without_load(rig: Rig) -> None:
    rig.fake_app(rig.home / "Applications")
    done = _install(rig)
    assert done.returncode == 0, done.stderr
    assert rig.launchctl_changes() == []
    gate, capture = rig.plist(GATE), rig.plist(CAPTURE)
    assert gate["ProgramArguments"] == [
        rig.env["FNOX_ARG"],
        "exec",
        "--",
        str(rig.support / "venv" / "bin" / "seesaw"),
        "gate",
    ]
    assert capture["ProgramArguments"] == [str(rig.app / "Contents" / "MacOS" / APP)]
    assert "RunAtLoad" not in capture
    assert "KeepAlive" not in capture
    assert gate["RunAtLoad"] is True
    log_dir = rig.home / "Library" / "Logs" / "SeeSaw"
    assert capture["EnvironmentVariables"]["SEESAW_LOG_FILE"] == f"{log_dir}/capture.log"
    for d in (rig.support, log_dir):
        assert d.stat().st_mode & 0o777 == 0o700
    config = rig.support / "capture.toml"
    assert config.stat().st_mode & 0o777 == 0o600
    assert read_settings(config).crops.enabled is False
    assert "E1 pending" in done.stdout
    assert "kickstart" in done.stdout


def test_the_gate_venv_is_built_from_the_lock_with_hashes(rig: Rig) -> None:
    rig.fake_app(rig.home / "Applications")
    assert _install(rig).returncode == 0
    uv = [" ".join(c[1:]) for c in rig.calls("uv")]
    assert any(c.startswith("export --frozen --no-dev --no-emit-project") for c in uv)
    assert any("pip install" in c and "--require-hashes" in c for c in uv)
    assert any("--no-deps --reinstall-package seesaw" in c for c in uv)


# --- the gate venv's interpreter --------------------------------------------------------------


def _venv_base(rig: Rig, home: str) -> None:
    cfg = rig.support / "venv" / "pyvenv.cfg"
    cfg.write_text(f"home = {home}\nimplementation = CPython\nversion_info = 3.13.13\n")


def _venv_calls(rig: Rig) -> list[str]:
    return [" ".join(c[1:]) for c in rig.calls("uv") if c[1] == "venv"]


def _managed_home(rig: Rig) -> str:
    return f"{rig.env['FAKE_UV_PYTHON_DIR']}/cpython-3.13-macos-aarch64-none/bin"


def test_the_gate_venv_uses_a_uv_managed_python(rig: Rig) -> None:
    # A Homebrew/conda interpreter can be upgraded or removed under the venv; uv's managed
    # 3.13 is linked by minor version, so patch upgrades keep the venv working.
    rig.fake_app(rig.home / "Applications")
    assert _install(rig).returncode == 0
    venv = str(rig.support / "venv")
    assert _venv_calls(rig) == [f"venv --allow-existing --managed-python --python 3.13 {venv}"]


def test_a_venv_already_on_a_managed_python_is_kept(rig: Rig) -> None:
    rig.fake_app(rig.home / "Applications")
    _venv_base(rig, _managed_home(rig))
    assert _install(rig, loaded=GATE).returncode == 0
    assert all("--clear" not in c for c in _venv_calls(rig))
    assert rig.launchctl_changes() == []


def test_a_venv_on_another_python_is_recreated(rig: Rig) -> None:
    rig.fake_app(rig.home / "Applications")
    _venv_base(rig, "/opt/homebrew/Caskroom/miniforge/base/bin")
    done = _install(rig)
    assert done.returncode == 0, done.stderr
    venv = str(rig.support / "venv")
    assert _venv_calls(rig) == [f"venv --clear --managed-python --python 3.13 {venv}"]


def test_recreating_under_a_loaded_gate_stops_it_first_with_load(rig: Rig) -> None:
    # Recreating deletes site-packages under the running gate: boot it out first, once;
    # step 6 bootstraps it again.
    rig.fake_app(rig.home / "Applications")
    _venv_base(rig, "/opt/homebrew/Caskroom/miniforge/base/bin")
    done = _install(rig, "--load", loaded=GATE)
    assert done.returncode == 0, done.stderr
    lines = rig.lines("uv", "launchctl")
    uid = os.getuid()
    stop = next(i for i, ln in enumerate(lines) if ln == f"launchctl bootout gui/{uid}/{GATE}")
    clear = next(i for i, ln in enumerate(lines) if ln.startswith("uv venv --clear"))
    assert stop < clear
    changes = rig.launchctl_changes()
    assert changes.count(["launchctl", "bootout", f"gui/{uid}/{GATE}"]) == 1
    assert ["launchctl", "bootstrap", f"gui/{uid}", str(rig.agents / f"{GATE}.plist")] in changes


@pytest.mark.parametrize("how", ["fails", "prints nothing"])
def test_when_uv_cannot_name_its_python_dir_install_stops_before_changing_anything(
    rig: Rig, how: str
) -> None:
    # Otherwise managed="" and "$managed"/* matches every absolute home: a miniforge venv
    # would be kept silently and the --load refusal skipped.
    rig.fake_app(rig.home / "Applications")
    _venv_base(rig, "/opt/homebrew/Caskroom/miniforge/base/bin")
    if how == "fails":
        rig.env["FAKE_UV_PYTHON_DIR_FAIL"] = "1"
    else:
        rig.env["FAKE_UV_PYTHON_DIR"] = ""
    before = _tree(rig.home)
    done = _install(rig, "--load", loaded=GATE)
    assert done.returncode != 0
    assert "uv python dir" in done.stderr
    assert _tree(rig.home) == before
    assert rig.launchctl_changes() == []
    assert _venv_calls(rig) == []


@pytest.mark.parametrize("dry_run", [False, True])
def test_recreating_under_a_loaded_gate_without_load_refuses_first(rig: Rig, dry_run: bool) -> None:
    rig.fake_app(rig.home / "Applications")
    _venv_base(rig, "/opt/homebrew/Caskroom/miniforge/base/bin")
    before = _tree(rig.home)
    done = _install(rig, *(["--dry-run"] if dry_run else []), loaded=GATE)
    assert done.returncode == 2
    assert "gate" in done.stderr
    assert "--load" in done.stderr
    assert _tree(rig.home) == before
    assert rig.launchctl_changes() == []
    assert _venv_calls(rig) == []
    assert [c for c in rig.calls("uv") if c[1] == "pip"] == []


def test_install_with_load_boots_out_what_is_loaded_then_bootstraps_all(rig: Rig) -> None:
    rig.fake_app(rig.home / "Applications")
    done = _install(rig, "--load", loaded=GATE)
    assert done.returncode == 0, done.stderr
    uid = str(os.getuid())
    assert rig.launchctl_changes() == [
        ["launchctl", "bootstrap", f"gui/{uid}", str(rig.agents / f"{SIDECAR}.plist")],
        ["launchctl", "bootout", f"gui/{uid}/{GATE}"],
        ["launchctl", "bootstrap", f"gui/{uid}", str(rig.agents / f"{GATE}.plist")],
        ["launchctl", "bootstrap", f"gui/{uid}", str(rig.agents / f"{CAPTURE}.plist")],
    ]


def test_autostart_is_an_explicit_opt_in(rig: Rig) -> None:
    rig.fake_app(rig.home / "Applications")
    assert _install(rig, "--enable-capture-autostart").returncode == 0
    capture = rig.plist(CAPTURE)
    assert capture["RunAtLoad"] is True
    assert capture["KeepAlive"] == {"Crashed": True}
    assert _install(rig).returncode == 0  # and running install again without it turns it off
    assert "RunAtLoad" not in rig.plist(CAPTURE)


def test_install_is_idempotent_and_never_overwrites_capture_toml(rig: Rig) -> None:
    rig.fake_app(rig.home / "Applications")
    assert _install(rig).returncode == 0
    config = rig.support / "capture.toml"
    config.write_text('[denylist]\nextra = ["com.example.Mine"]\n')
    first = (rig.agents / f"{CAPTURE}.plist").read_bytes()
    again = _install(rig)
    assert again.returncode == 0, again.stderr
    assert "exists" in again.stdout
    assert read_settings(config).denylist_extra == ("com.example.Mine",)
    assert (rig.agents / f"{CAPTURE}.plist").read_bytes() == first


def test_app_is_verified_then_copied_replacing_the_old_one(rig: Rig) -> None:
    src = rig.fake_app(rig.home.parent / "build")
    (src / "Contents" / "v2").write_text("new")
    old = rig.fake_app(rig.home / "Applications")
    (old / "Contents" / "stale").write_text("old")
    done = _install(rig, "--app", str(src))
    assert done.returncode == 0, done.stderr
    assert rig.calls("codesign")[0][1:4] == ["--verify", "--deep", "--strict"]
    assert (rig.app / "Contents" / "v2").read_text() == "new"
    assert not (rig.app / "Contents" / "stale").exists()
    assert not Path(str(rig.app) + ".new").exists()


def test_an_app_that_fails_verification_is_not_installed(rig: Rig) -> None:
    src = rig.fake_app(rig.home.parent / "build")
    done = _install(rig, "--app", str(src), codesign=1)
    assert done.returncode == 1
    assert "codesign" in done.stderr
    assert not rig.app.exists()
    assert rig.launchctl_changes() == []


def test_install_without_any_app_says_how_to_build_one(rig: Rig) -> None:
    done = _install(rig, "--load")
    assert done.returncode == 1
    assert "build-capture-app.sh" in done.stderr
    assert rig.launchctl_changes() == []


@pytest.mark.parametrize("bad", ["--nope", "--app"])
def test_bad_options_fail(rig: Rig, bad: str) -> None:
    assert rig.run("install", bad).returncode != 0


# --- uninstall and status ---------------------------------------------------------------


def test_uninstall_boots_out_and_removes_the_plists_only(rig: Rig) -> None:
    rig.fake_app(rig.home / "Applications")
    assert _install(rig).returncode == 0
    done = rig.run("uninstall", loaded=f"{GATE} {CAPTURE} {SIDECAR}")
    assert done.returncode == 0, done.stderr
    uid = str(os.getuid())
    assert rig.launchctl_changes() == [
        ["launchctl", "bootout", f"gui/{uid}/{CAPTURE}"],
        ["launchctl", "bootout", f"gui/{uid}/{GATE}"],
        ["launchctl", "bootout", f"gui/{uid}/{SIDECAR}"],
    ]
    assert not (rig.agents / f"{SIDECAR}.plist").exists()
    assert not (rig.agents / f"{GATE}.plist").exists()
    assert not (rig.agents / f"{CAPTURE}.plist").exists()
    assert rig.app.exists()
    assert (rig.support / "capture.toml").exists()


def test_uninstall_dry_run_changes_nothing(rig: Rig) -> None:
    rig.fake_app(rig.home / "Applications")
    assert _install(rig).returncode == 0
    done = rig.run("uninstall", "--dry-run", loaded=GATE)
    assert done.returncode == 0
    assert rig.launchctl_changes() == []
    assert (rig.agents / f"{GATE}.plist").exists()
    assert "would run: launchctl bootout" in done.stdout


def test_status_only_reads(rig: Rig) -> None:
    done = rig.run("status", loaded=GATE)
    assert done.returncode == 0, done.stderr
    assert "state = running" in done.stdout
    assert f"== {SIDECAR}" in done.stdout
    assert "not loaded" in done.stdout
    assert rig.launchctl_changes() == []


# --- replacing the app while capture runs (review: stop first, swap by rename) ------------


def _swap_rig(rig: Rig) -> tuple[Path, str, str, str]:
    src = rig.fake_app(rig.home.parent / "build")
    (src / "Contents" / "v2").write_text("new")
    old = rig.fake_app(rig.home / "Applications")
    (old / "Contents" / "v1").write_text("old")
    dest = str(rig.app)
    return src, dest, f"{dest}.new", f"{dest}.old"


def test_a_loaded_capture_is_stopped_after_the_copy_is_verified_and_before_the_swap(
    rig: Rig,
) -> None:
    src, dest, new, old = _swap_rig(rig)
    done = _install(rig, "--app", str(src), "--load", loaded=CAPTURE)
    assert done.returncode == 0, done.stderr
    uid = os.getuid()
    agents = rig.agents
    assert rig.lines("ditto", "codesign", "launchctl", "mv") == [
        f"codesign --verify --deep --strict {src}",
        f"ditto {src} {new}",
        f"codesign --verify --deep --strict {new}",
        f"launchctl bootout gui/{uid}/{CAPTURE}",
        f"mv -- {dest} {old}",
        f"mv -- {new} {dest}",
        f"launchctl bootstrap gui/{uid} {agents}/{SIDECAR}.plist",
        f"launchctl bootstrap gui/{uid} {agents}/{GATE}.plist",
        f"launchctl bootstrap gui/{uid} {agents}/{CAPTURE}.plist",
    ]
    assert (rig.app / "Contents" / "v2").read_text() == "new"
    assert not (rig.app / "Contents" / "v1").exists()
    assert not Path(new).exists()
    assert not Path(old).exists()


def test_the_dry_run_shows_the_same_order(rig: Rig) -> None:
    src, dest, new, old = _swap_rig(rig)
    done = _install(rig, "--dry-run", "--app", str(src), "--load", loaded=CAPTURE)
    assert done.returncode == 0, done.stderr
    tools = ("ditto", "codesign", "launchctl", "mv", "rm")
    planned = [
        argv
        for ln in done.stdout.splitlines()
        if ln.startswith("would run: ")
        and (argv := shlex.split(ln.removeprefix("would run: ")))[0] in tools
    ]
    domain = f"gui/{os.getuid()}"
    assert planned == [
        ["ditto", str(src), new],
        ["codesign", "--verify", "--deep", "--strict", new],
        ["launchctl", "bootout", f"{domain}/{CAPTURE}"],
        ["mv", "--", dest, old],
        ["mv", "--", new, dest],
        ["rm", "-rf", "--", old],
        ["launchctl", "bootstrap", domain, str(rig.agents / f"{SIDECAR}.plist")],
        ["launchctl", "bootstrap", domain, str(rig.agents / f"{GATE}.plist")],
        ["launchctl", "bootstrap", domain, str(rig.agents / f"{CAPTURE}.plist")],
    ]
    assert rig.launchctl_changes() == []
    assert (rig.app / "Contents" / "v1").exists()


@pytest.mark.parametrize("dry_run", [False, True])
def test_without_load_a_loaded_capture_refuses_before_changing_anything(
    rig: Rig, dry_run: bool
) -> None:
    # Replacing the app must stop capture (it imports lazily from its bundle); without
    # --load nothing would start it again, so install refuses rather than leave it stopped.
    # "Loaded", not "running": bootout unloads an idle capture too (E1 pending).
    src, *_ = _swap_rig(rig)
    before = _tree(rig.home)
    rig.log.unlink(missing_ok=True)
    done = _install(rig, *(["--dry-run"] if dry_run else []), "--app", str(src), loaded=CAPTURE)
    assert done.returncode == 2
    assert "capture is loaded" in done.stderr
    assert "--load" in done.stderr
    assert _tree(rig.home) == before
    assert rig.launchctl_changes() == []
    for tool in ("uv", "ditto", "mv", "codesign"):
        assert rig.calls(tool) == [], tool


def test_without_app_a_loaded_capture_is_left_alone(rig: Rig) -> None:
    rig.fake_app(rig.home / "Applications")
    done = _install(rig, loaded=CAPTURE)
    assert done.returncode == 0, done.stderr
    assert rig.launchctl_changes() == []


def test_an_unloaded_capture_is_not_booted_out(rig: Rig) -> None:
    src, *_ = _swap_rig(rig)
    assert _install(rig, "--app", str(src)).returncode == 0
    assert rig.launchctl_changes() == []


def test_a_copy_that_fails_verification_leaves_capture_and_the_old_app_alone(rig: Rig) -> None:
    src, _, new, _ = _swap_rig(rig)
    done = _install(rig, "--app", str(src), "--load", loaded=CAPTURE, codesign=1)
    assert done.returncode == 1
    assert rig.launchctl_changes() == []
    assert (rig.app / "Contents" / "v1").exists()
    assert not Path(new).exists()


def test_a_failed_swap_puts_the_old_app_back(rig: Rig) -> None:
    src, _, new, old = _swap_rig(rig)
    done = _install(rig, "--app", str(src), "--load", loaded=CAPTURE, mv_fail=new)
    assert done.returncode != 0
    assert (rig.app / "Contents" / "v1").read_text() == "old"
    assert not Path(old).exists()
    assert not any(c[1] == "bootstrap" for c in rig.launchctl_changes())


def test_an_interrupted_swap_is_recovered_by_the_next_install(rig: Rig) -> None:
    _, dest, _, old = _swap_rig(rig)
    Path(dest).rename(old)  # killed between the two renames
    done = _install(rig)
    assert done.returncode == 0, done.stderr
    assert (rig.app / "Contents" / "v1").read_text() == "old"
    assert not Path(old).exists()


def test_a_signal_between_the_renames_puts_the_old_app_back(rig: Rig) -> None:
    src, _, new, old = _swap_rig(rig)
    done = _install(rig, "--app", str(src), "--load", loaded=CAPTURE, mv_kill=new)
    assert done.returncode == 143
    assert (rig.app / "Contents" / "v1").read_text() == "old"
    assert not Path(old).exists()
    assert not any(c[1] == "bootstrap" for c in rig.launchctl_changes())


# --- the second opinion's sidecar (julia-eval DESIGN 9.3.1) ----------------------------------


def _mode(rig: Rig) -> str | None:
    return rig.plist(GATE)["EnvironmentVariables"].get("SEESAW_GATE_SECOND_OPINION")


def test_the_sidecar_is_installed_by_default_and_the_gate_shadows(rig: Rig) -> None:
    rig.fake_app(rig.home / "Applications")
    done = _install(rig)
    assert done.returncode == 0, done.stderr
    assert rig.lines("seesaw") == ["seesaw sidecar fetch"]
    assert rig.plist(SIDECAR)["ProgramArguments"] == [
        str(rig.support / "venv" / "bin" / "seesaw"),
        "sidecar",
        "run",
        "--llama-server",
        rig.env["LLAMA_ARG"],
    ]
    assert _mode(rig) == "shadow"


def test_no_second_opinion_installs_no_sidecar(rig: Rig) -> None:
    rig.fake_app(rig.home / "Applications")
    done = _install(rig, "--no-second-opinion", "--load")
    assert done.returncode == 0, done.stderr
    assert rig.calls("seesaw") == []
    assert not (rig.agents / f"{SIDECAR}.plist").exists()
    assert _mode(rig) is None
    assert not any(SIDECAR in " ".join(c) for c in rig.launchctl_changes())


def test_no_second_opinion_removes_an_earlier_sidecar_once_the_gate_stopped_asking(
    rig: Rig,
) -> None:
    rig.fake_app(rig.home / "Applications")
    assert _install(rig).returncode == 0
    done = _install(rig, "--no-second-opinion", "--load", loaded=f"{GATE} {SIDECAR}")
    assert done.returncode == 0, done.stderr
    domain = f"gui/{os.getuid()}"
    assert rig.lines("launchctl") == [
        f"launchctl bootout {domain}/{GATE}",
        f"launchctl bootstrap {domain} {rig.agents}/{GATE}.plist",
        f"launchctl bootout {domain}/{SIDECAR}",
        f"launchctl bootstrap {domain} {rig.agents}/{CAPTURE}.plist",
    ]
    assert not (rig.agents / f"{SIDECAR}.plist").exists()
    assert _mode(rig) is None


def test_no_second_opinion_without_load_refuses_while_the_sidecar_is_loaded(rig: Rig) -> None:
    rig.fake_app(rig.home / "Applications")
    before = _tree(rig.home)
    done = _install(rig, "--no-second-opinion", loaded=SIDECAR)
    assert done.returncode == 2
    assert "--load" in done.stderr
    assert _tree(rig.home) == before
    assert rig.launchctl_changes() == []
    assert rig.calls("uv") == []


def test_a_failed_first_fetch_installs_the_rest_with_the_second_opinion_off(rig: Rig) -> None:
    # After install_venv may have stopped the gate: stopping here would leave it down.
    rig.fake_app(rig.home / "Applications")
    rig.env["FAKE_FETCH_EXIT"] = "1"
    done = _install(rig, "--load", loaded=GATE)
    assert done.returncode == 1
    assert "second opinion is off" in done.stderr
    assert not (rig.agents / f"{SIDECAR}.plist").exists()
    assert _mode(rig) is None
    bootstrapped = [c[-1] for c in rig.launchctl_changes() if c[1] == "bootstrap"]
    assert bootstrapped == [str(rig.agents / f"{a}.plist") for a in (GATE, CAPTURE)]


def test_a_failed_later_fetch_keeps_the_installed_sidecar(rig: Rig) -> None:
    rig.fake_app(rig.home / "Applications")
    assert _install(rig).returncode == 0
    rig.env["FAKE_FETCH_EXIT"] = "1"
    done = _install(rig)
    assert done.returncode == 1
    assert "keeps the model" in done.stderr
    assert (rig.agents / f"{SIDECAR}.plist").exists()
    assert _mode(rig) == "shadow"


def test_without_llama_server_a_first_install_leaves_the_second_opinion_off(rig: Rig) -> None:
    # Like a failed fetch: otherwise the gate would shadow a port nobody listens on.
    rig.fake_app(rig.home / "Applications")
    done = _install(rig, "--load", "--llama-server", "/nowhere/llama-server")
    assert done.returncode == 1
    assert "brew install llama.cpp" in done.stderr
    assert "second opinion is off" in done.stderr
    assert rig.calls("seesaw") == []  # no 168 MB for a model nothing can serve
    assert not (rig.agents / f"{SIDECAR}.plist").exists()
    assert _mode(rig) is None
    bootstrapped = [c[-1] for c in rig.launchctl_changes() if c[1] == "bootstrap"]
    assert bootstrapped == [str(rig.agents / f"{a}.plist") for a in (GATE, CAPTURE)]


def test_without_llama_server_an_installed_sidecar_is_kept_with_a_warning(rig: Rig) -> None:
    rig.fake_app(rig.home / "Applications")
    assert _install(rig).returncode == 0
    done = _install(rig, "--llama-server", "/nowhere/llama-server")
    assert done.returncode == 0, done.stderr
    assert "brew install llama.cpp" in done.stderr
    assert _mode(rig) == "shadow"


def test_opting_out_needs_no_llama_server(rig: Rig) -> None:
    rig.fake_app(rig.home / "Applications")
    done = _install(rig, "--llama-server", "/nowhere/llama-server", "--no-second-opinion")
    assert done.returncode == 0, done.stderr
    assert "llama" not in done.stderr


def test_llama_server_must_be_an_absolute_path(rig: Rig) -> None:
    rig.fake_app(rig.home / "Applications")
    done = _install(rig, "--llama-server", "llama-server")
    assert done.returncode == 1
    assert "absolute" in done.stderr


@pytest.mark.parametrize("venv_home", [None, "/opt/homebrew/Caskroom/miniforge/base/bin"])
def test_a_booted_out_agent_is_gone_before_it_is_bootstrapped_again(
    rig: Rig, venv_home: str | None
) -> None:
    # launchd removes a job after bootout returns; bootstrapping it before then fails with 5
    # (seen on the owner's Mac 2026-12-18: the gate, then the sidecar, left unloaded).
    rig.fake_app(rig.home / "Applications")
    if venv_home:
        _venv_base(rig, venv_home)  # recreating the venv stops the gate early
    done = _install(rig, "--load", loaded=f"{GATE} {CAPTURE} {SIDECAR}", linger=3)
    assert done.returncode == 0, done.stderr
    uid = os.getuid()
    for label in (SIDECAR, GATE, CAPTURE):
        assert ["launchctl", "bootout", f"gui/{uid}/{label}"] in rig.launchctl_changes()
        bootstrap = ["launchctl", "bootstrap", f"gui/{uid}", str(rig.agents / f"{label}.plist")]
        assert bootstrap in rig.launchctl_changes()
    assert set((rig.home.parent / "launchd" / "loaded").read_text().split()) == {
        GATE,
        CAPTURE,
        SIDECAR,
    }


def test_an_agent_that_never_goes_away_stops_the_install_with_its_name(rig: Rig) -> None:
    rig.fake_app(rig.home / "Applications")
    rig.env["SEESAW_AGENTS_UNLOAD_TRIES"] = "3"
    done = _install(rig, "--load", loaded=SIDECAR, linger=10_000)
    assert done.returncode == 1
    assert f"{SIDECAR} is still loaded" in done.stderr


@pytest.mark.parametrize("code", ["36", "3"])  # in progress; already gone
def test_a_failing_bootout_is_judged_by_whether_the_job_goes(rig: Rig, code: str) -> None:
    rig.fake_app(rig.home / "Applications")
    rig.env["FAKE_BOOTOUT_EXIT"] = code
    done = _install(rig, "--load", loaded=SIDECAR, linger=2)
    assert done.returncode == 0, done.stderr
    assert f"bootout {SIDECAR} exited {code}" in done.stderr
    assert SIDECAR in (rig.home.parent / "launchd" / "loaded").read_text().split()
    rig.env["SEESAW_AGENTS_UNLOAD_TRIES"] = "3"
    stuck = _install(rig, "--load", loaded=SIDECAR, linger=10_000)
    assert stuck.returncode == 1
    assert f"{SIDECAR} is still loaded" in stuck.stderr


def test_the_doctor_command_it_prints_can_be_pasted(rig: Rig) -> None:
    # The path holds "Application Support": unquoted, a pasted line runs ".../Application".
    rig.fake_app(rig.home / "Applications")
    done = _install(rig)
    assert done.returncode == 0, done.stderr
    seesaw = str(rig.support / "venv" / "bin" / "seesaw").replace(" ", "\\ ")
    assert f"Then: {seesaw} doctor" in done.stdout


def test_every_command_it_prints_survives_a_pasted_path(rig: Rig) -> None:
    # The venv path holds a space; bash must read each printed command's path as one word.
    rig.fake_app(rig.home / "Applications")
    done = _install(rig)
    assert done.returncode == 0, done.stderr
    out = done.stdout
    printed = [
        out.split(marker, 1)[1].splitlines()[0]
        for marker in ("Load with: ", "After E1 passes: ", "Then: ")
    ]
    seesaw = str(rig.support / "venv" / "bin" / "seesaw")
    for line, first in zip(printed, (str(SCRIPT), str(SCRIPT), seesaw), strict=True):
        word = subprocess.run(  # noqa: S603 - bash only splits the line; nothing runs
            ["/bin/bash", "-c", 'eval "set -- $1"; printf %s "$1"', "_", line],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert word == first


# --- plists owned by pyxis (packaging/pyxis) ---------------------------------------------------


def _pyxis(rig: Rig, *labels: str) -> dict[str, bytes]:
    """Rewrite installed plists as `pyxis install` does; their bytes, to check nothing writes."""
    out = {}
    for label in labels:
        doc = rig.plist(label)
        doc["Program"] = doc.pop("ProgramArguments")[0]
        doc["AssociatedBundleIdentifiers"] = [label]
        path = rig.agents / f"{label}.plist"
        path.write_bytes(plistlib.dumps(doc))
        out[label] = path.read_bytes()
    return out


def test_a_plist_pyxis_owns_is_not_rewritten_but_load_still_restarts_it(rig: Rig) -> None:
    rig.fake_app(rig.home / "Applications")
    assert _install(rig).returncode == 0
    owned = _pyxis(rig, GATE, CAPTURE)
    done = _install(rig, "--load", loaded=f"{GATE} {CAPTURE} {SIDECAR}")
    assert done.returncode == 0, done.stderr
    assert {label: (rig.agents / f"{label}.plist").read_bytes() for label in owned} == owned
    assert "AssociatedBundleIdentifiers" not in rig.plist(SIDECAR)  # not pyxis's: rendered
    domain = f"gui/{os.getuid()}"
    assert rig.lines("launchctl") == [
        f"launchctl bootout {domain}/{SIDECAR}",
        f"launchctl bootstrap {domain} {rig.agents}/{SIDECAR}.plist",
        f"launchctl bootout {domain}/{GATE}",
        f"launchctl bootstrap {domain} {rig.agents}/{GATE}.plist",
        f"launchctl bootout {domain}/{CAPTURE}",
        f"launchctl bootstrap {domain} {rig.agents}/{CAPTURE}.plist",
    ]
    assert "packaging/pyxis/seesaw-gate.pyxis.toml" in done.stdout
    assert "packaging/pyxis/seesaw-capture.pyxis.toml" in done.stdout


@pytest.mark.parametrize(
    ("args", "label"),
    [(("uninstall",), CAPTURE), (("install", "--no-second-opinion", "--load"), SIDECAR)],
)
def test_removing_an_agent_pyxis_owns_refuses_before_changing_anything(
    rig: Rig, args: tuple[str, ...], label: str
) -> None:
    rig.fake_app(rig.home / "Applications")
    assert _install(rig).returncode == 0
    _pyxis(rig, label)
    rig.log.unlink()
    before = _tree(rig.home)
    tools = ("--fnox", rig.env["FNOX_ARG"]) if args[0] == "install" else ()
    done = rig.run(*args, *tools, loaded=f"{GATE} {CAPTURE} {SIDECAR}")
    assert done.returncode == 2
    assert "pyxis uninstall" in done.stderr
    assert label in done.stderr
    assert _tree(rig.home) == before
    assert rig.launchctl_changes() == []


@pytest.mark.parametrize(
    ("first", "owned", "again", "named"),
    [
        ((), GATE, ("--no-second-opinion", "--load"), "SEESAW_GATE_SECOND_OPINION"),
        (("--enable-capture-autostart",), CAPTURE, (), "run_at_load"),
        ((), CAPTURE, ("--enable-capture-autostart",), "run_at_load"),
        ((), GATE, ("--fnox", "/opt/other/fnox"), "--fnox"),
        (("--no-second-opinion",), GATE, (), "SEESAW_GATE_SECOND_OPINION"),
    ],
)
def test_an_option_that_would_change_a_plist_pyxis_owns_refuses(
    rig: Rig, first: tuple[str, ...], owned: str, again: tuple[str, ...], named: str
) -> None:
    """PR #82 review: never ignore an option silently; it belongs in the manifest."""
    rig.fake_app(rig.home / "Applications")
    assert _install(rig, *first).returncode == 0
    _pyxis(rig, owned)
    rig.log.unlink()
    before = _tree(rig.home)
    done = _install(rig, *again)
    assert done.returncode == 2, done.stdout
    assert named in done.stderr
    assert f"seesaw-{owned.rsplit('.', 1)[1]}.pyxis.toml" in done.stderr
    assert _tree(rig.home) == before
    assert rig.launchctl_changes() == []


def _launcher(rig: Rig, label: str, *, binary: bool) -> Path:
    """Owned as pyxis wrap mode installs it: Program is a launcher whose app holds the
    arguments; the Info.plist binary or XML. Returns that Info.plist."""
    doc = rig.plist(label)
    app = rig.home / "Applications" / "Cygnus" / f"{label}.app"
    launcher = app / "Contents" / "MacOS" / "cygnus-launcher"
    launcher.parent.mkdir(parents=True, exist_ok=True)
    launcher.write_text("")
    info = app / "Contents" / "Info.plist"
    fmt = plistlib.FMT_BINARY if binary else plistlib.FMT_XML
    launch = {
        "CFBundleIdentifier": label,
        "CygnusLaunch": {"arguments": doc.pop("ProgramArguments")},
    }
    info.write_bytes(plistlib.dumps(launch, fmt=fmt))
    doc |= {"Program": str(launcher), "AssociatedBundleIdentifiers": [label]}
    (rig.agents / f"{label}.plist").write_bytes(plistlib.dumps(doc))
    return info


@pytest.mark.parametrize("binary", [False, True])
def test_a_launcher_app_holds_the_arguments_install_compares(rig: Rig, binary: bool) -> None:
    """PR #82 review: the launcher's Info.plist is read through plutil, binary or XML."""
    rig.fake_app(rig.home / "Applications")
    assert _install(rig).returncode == 0
    _launcher(rig, GATE, binary=binary)
    _launcher(rig, SIDECAR, binary=binary)
    assert _install(rig).returncode == 0
    done = _install(rig, "--fnox", "/opt/other/fnox")
    assert done.returncode == 2
    assert "--fnox /opt/other/fnox" in done.stderr


def test_a_launcher_app_without_its_info_plist_says_so(rig: Rig) -> None:
    rig.fake_app(rig.home / "Applications")
    assert _install(rig).returncode == 0
    _launcher(rig, GATE, binary=False).unlink()
    done = _install(rig)
    assert done.returncode != 0
    assert "launcher app has no Info.plist" in done.stderr


def test_an_owned_plist_without_program_is_compared_not_a_silent_exit(rig: Rig) -> None:
    """PR #82 review: AssociatedBundleIdentifiers with ProgramArguments only (hand-edited)."""
    rig.fake_app(rig.home / "Applications")
    assert _install(rig).returncode == 0
    doc = rig.plist(GATE) | {"AssociatedBundleIdentifiers": [GATE]}
    (rig.agents / f"{GATE}.plist").write_bytes(plistlib.dumps(doc))
    done = _install(rig)
    assert done.returncode == 0, done.stderr
    assert "AssociatedBundleIdentifiers" in rig.plist(GATE)  # left as it was
