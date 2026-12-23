"""The sidecar's pinned model (julia-eval DESIGN 9.3.1): fetch, lock, verify, run. No network
and no server: the hub is a fake, ``execve`` is a recorder, every directory is temporary."""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Any

import pytest

from seesaw import cli
from seesaw.gate.config import DEFAULT_SECOND_OPINION_URL
from seesaw.sidecar import model as model_mod
from seesaw.sidecar.fetch import HfHub, HttpsOnly, fetch
from seesaw.sidecar.model import DEFAULT, Lock, SidecarError, load_lock, save_lock, verify
from seesaw.sidecar.serve import child_env, command, run

BYTES = b"GGUF weights"
COMMIT = "a" * 40


def lock_for(data: bytes = BYTES, **over: Any) -> Lock:
    fields: dict[str, Any] = {
        "repo": "someone/Other-GGUF",
        "file": "Other-Q8_0.gguf",
        "commit": COMMIT,
        "sha256": hashlib.sha256(data).hexdigest(),
        "size": len(data),
    }
    return Lock(**(fields | over))


class FakeHub:
    def __init__(self, data: bytes = BYTES, lock: Lock | None = None) -> None:
        self.data = data
        self.lock = lock or lock_for()
        self.resolved: list[tuple[str, str]] = []
        self.opened: list[Lock] = []

    def resolve(self, repo: str, file: str) -> Lock:
        self.resolved.append((repo, file))
        return self.lock

    @contextmanager
    def open(self, lock: Lock) -> Iterator[io.BytesIO]:
        self.opened.append(lock)
        yield io.BytesIO(self.data)


OTHER = {
    "SEESAW_SIDECAR_HF_REPO": "someone/Other-GGUF",
    "SEESAW_SIDECAR_HF_FILE": "Other-Q8_0.gguf",
}


@pytest.fixture
def models(tmp_path: Path) -> Path:
    return tmp_path / "models"


@pytest.fixture
def pinned(monkeypatch: pytest.MonkeyPatch) -> Lock:
    """The shipped default, with a tiny file standing in for the 168 MB one."""
    lock = lock_for(repo=DEFAULT.repo, file=DEFAULT.file, commit=DEFAULT.commit)
    monkeypatch.setattr(model_mod, "DEFAULT", lock)
    return lock


# --- the pin -------------------------------------------------------------------------------


def test_the_shipped_default_is_pinned_in_the_source() -> None:
    pinned = Lock(
        repo="ggml-org/Julia-1-GGUF",
        file="Julia-1-Q8_0.gguf",
        commit="28ada03933a77bd332c197dc86fc2cb24e43b8f9",
        sha256="ff6cbbe856f1810a8b171528ea908d3b43b5742e73f0698689467559078f347d",
        size=168_166_400,
    )
    assert pinned == DEFAULT
    assert DEFAULT.alias == "ggml-org/Julia-1-GGUF@28ada03933a7"
    assert DEFAULT.local_name == "Julia-1-Q8_0-28ada03933a7.gguf"


@pytest.mark.parametrize(
    "over",
    [
        {"repo": "no-slash"},
        {"repo": "a/b/c"},
        {"repo": "a/b,evil"},  # --alias takes a comma-separated list
        {"repo": "../b"},
        {"file": "../../x.gguf"},
        {"file": "/etc/x.gguf"},
        {"file": "x.bin"},
        {"file": "a//x.gguf"},
        {"commit": "main"},
        {"sha256": "F" * 64},
        {"size": 0},
        {"size": True},
        {"size": "12"},
    ],
)
def test_a_lock_holds_only_plain_values(over: dict[str, Any]) -> None:
    with pytest.raises(SidecarError):
        lock_for(**over)


def test_a_file_in_a_folder_is_stored_flat() -> None:
    assert lock_for(file="q8/M.gguf").local_name == "M-aaaaaaaaaaaa.gguf"


# --- the lock file ---------------------------------------------------------------------------


def test_lock_round_trip_and_mode(models: Path) -> None:
    models.mkdir()
    assert load_lock(models) is None
    save_lock(models, lock_for())
    assert load_lock(models) == lock_for()
    assert (models / "sidecar.lock.json").stat().st_mode & 0o777 == 0o600
    assert [p.name for p in models.iterdir()] == ["sidecar.lock.json"]


@pytest.mark.parametrize("text", ["", "[]", "{}", '{"repo": 1}', "\xff"])
def test_a_damaged_lock_is_an_error_not_a_missing_one(models: Path, text: str) -> None:
    models.mkdir()
    (models / "sidecar.lock.json").write_bytes(text.encode("latin-1"))
    with pytest.raises(SidecarError, match="lock"):
        load_lock(models)


def test_a_lock_with_an_unknown_key_is_refused(models: Path) -> None:
    models.mkdir()
    save_lock(models, lock_for())
    path = models / "sidecar.lock.json"
    path.write_text(json.dumps(json.loads(path.read_text()) | {"path": "/tmp/evil"}))  # noqa: S108
    with pytest.raises(SidecarError, match="lock"):
        load_lock(models)


# --- fetch -----------------------------------------------------------------------------------


def test_the_default_is_downloaded_at_its_pin_without_asking_the_hub(
    models: Path, pinned: Lock
) -> None:
    hub = FakeHub()
    got = fetch(models, {}, hub)
    assert got.lock == pinned
    assert got.downloaded is True
    assert hub.resolved == []
    assert hub.opened == [pinned]
    assert (models / pinned.local_name).read_bytes() == BYTES
    assert (models / pinned.local_name).stat().st_mode & 0o777 == 0o600
    assert models.stat().st_mode & 0o777 == 0o700
    assert load_lock(models) == pinned
    assert verify(models) == pinned


def test_an_existing_directory_is_made_private(models: Path, pinned: Lock) -> None:
    models.mkdir(mode=0o755)
    fetch(models, {}, FakeHub())
    assert models.stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize("error", [ConnectionResetError, http.client.IncompleteRead])
def test_a_download_that_breaks_midway_is_a_sidecar_error(
    models: Path, pinned: Lock, error: type[Exception]
) -> None:
    class Broken:
        def read(self, n: int, /) -> bytes:
            raise error(b"part")

    class Hub(FakeHub):
        @contextmanager
        def open(self, lock: Lock) -> Iterator[Any]:
            yield Broken()

    with pytest.raises(SidecarError, match=error.__name__):
        fetch(models, {}, Hub())
    assert list(models.iterdir()) == []


def test_a_second_fetch_does_nothing(models: Path, pinned: Lock) -> None:
    fetch(models, {}, FakeHub())
    hub = FakeHub()
    assert fetch(models, {}, hub).downloaded is False
    assert hub.opened == []
    assert hub.resolved == []


def test_a_changed_file_is_downloaded_again(models: Path, pinned: Lock) -> None:
    fetch(models, {}, FakeHub())
    (models / pinned.local_name).write_bytes(BYTES.replace(b"w", b"W"))
    assert fetch(models, {}, FakeHub()).downloaded is True
    assert verify(models) == pinned


@pytest.mark.parametrize(
    "data", [BYTES[:-1], BYTES + b"x", BYTES.replace(b"w", b"W"), b""], ids=len
)
def test_a_bad_download_changes_nothing(models: Path, pinned: Lock, data: bytes) -> None:
    models.mkdir()
    old = lock_for(b"old")
    (models / old.local_name).write_bytes(b"old")
    save_lock(models, old)
    with pytest.raises(SidecarError, match=r"sha256|size"):
        fetch(
            models,
            {"SEESAW_SIDECAR_HF_REPO": pinned.repo},
            FakeHub(data),
        )
    assert verify(models) == old
    assert sorted(p.name for p in models.iterdir()) == sorted([old.local_name, "sidecar.lock.json"])


def test_an_endless_download_is_cut_off_at_the_size(models: Path, pinned: Lock) -> None:
    class Endless(io.RawIOBase):
        served = 0

        def read(self, n: int = -1) -> bytes:
            assert n > 0
            self.served += n
            assert self.served < 64 * 1024 * 1024, "kept reading"
            return b"x" * n

    stream = Endless()

    class Hub(FakeHub):
        @contextmanager
        def open(self, lock: Lock) -> Iterator[Any]:
            yield stream

    with pytest.raises(SidecarError, match="size"):
        fetch(models, {}, Hub())


def test_a_dropped_connection_is_a_sidecar_error_and_leaves_no_file(
    models: Path, pinned: Lock
) -> None:
    class Hub(FakeHub):
        @contextmanager
        def open(self, lock: Lock) -> Iterator[Any]:
            raise ConnectionResetError("secret detail")
            yield

    with pytest.raises(SidecarError, match="ConnectionResetError"):
        fetch(models, {}, Hub())
    assert list(models.iterdir()) == []


def test_another_model_is_resolved_once_then_kept_by_the_lock(models: Path, pinned: Lock) -> None:
    hub = FakeHub()
    assert fetch(models, OTHER, hub).lock == lock_for()
    assert hub.resolved == [("someone/Other-GGUF", "Other-Q8_0.gguf")]
    moved = FakeHub(b"newer", lock_for(b"newer", commit="b" * 40))
    for env in (OTHER, {}):  # {}: a plain re-install must not swap the model back
        assert fetch(models, env, moved).lock == lock_for()
    assert moved.resolved == []
    assert moved.opened == []


def test_an_installed_default_follows_the_source_pin(models: Path, pinned: Lock) -> None:
    models.mkdir()
    save_lock(models, lock_for(b"v0", repo=pinned.repo, file=pinned.file, commit="0" * 40))
    assert fetch(models, {}, FakeHub()).lock == pinned


def test_swapping_back_to_the_default_names_its_repo(models: Path, pinned: Lock) -> None:
    fetch(models, OTHER, FakeHub())
    hub = FakeHub()
    assert fetch(models, {"SEESAW_SIDECAR_HF_REPO": pinned.repo}, hub).lock == pinned
    assert hub.resolved == []
    assert load_lock(models) == pinned


def test_another_file_of_the_default_repo(models: Path, pinned: Lock) -> None:
    hub = FakeHub(lock=lock_for(repo=pinned.repo, file="Julia-1-BF16.gguf"))
    fetch(models, {"SEESAW_SIDECAR_HF_FILE": "Julia-1-BF16.gguf"}, hub)
    assert hub.resolved == [(pinned.repo, "Julia-1-BF16.gguf")]


def test_another_repo_needs_its_file_named(models: Path) -> None:
    hub = FakeHub()
    with pytest.raises(SidecarError, match="SEESAW_SIDECAR_HF_FILE"):
        fetch(models, {"SEESAW_SIDECAR_HF_REPO": "someone/Other-GGUF"}, hub)
    assert hub.resolved == []


def test_a_bad_setting_is_refused_before_any_request(models: Path) -> None:
    hub = FakeHub()
    with pytest.raises(SidecarError):
        fetch(models, OTHER | {"SEESAW_SIDECAR_HF_REPO": "../../evil"}, hub)
    assert hub.resolved == []


# --- the hub over HTTP -------------------------------------------------------------------------


def replies(body: bytes, seen: list[str]) -> Callable[[str], AbstractContextManager[io.BytesIO]]:
    @contextmanager
    def open_url(url: str) -> Iterator[io.BytesIO]:
        seen.append(url)
        yield io.BytesIO(body)

    return open_url


def api(**entry: Any) -> bytes:
    good = {"rfilename": "Other-Q8_0.gguf", "lfs": {"sha256": lock_for().sha256, "size": 12}}
    return json.dumps(
        {"sha": COMMIT, "siblings": [{"rfilename": "README.md"}, good | entry]}
    ).encode()


def test_resolve_takes_commit_and_hash_from_the_hub() -> None:
    seen: list[str] = []
    hub = HfHub(replies(api(), seen))
    assert hub.resolve("someone/Other-GGUF", "Other-Q8_0.gguf") == lock_for()
    assert seen == ["https://huggingface.co/api/models/someone/Other-GGUF/revision/main?blobs=true"]


@pytest.mark.parametrize(
    "body",
    [b"", b"[]", b"{}", api(rfilename="x.gguf"), api(lfs=None), api(lfs={"sha256": 1, "size": 1})],
)
def test_resolve_refuses_a_reply_without_a_hash(body: bytes) -> None:
    with pytest.raises(SidecarError):
        HfHub(replies(body, [])).resolve("someone/Other-GGUF", "Other-Q8_0.gguf")


def test_download_names_the_commit_not_a_branch() -> None:
    seen: list[str] = []
    with HfHub(replies(BYTES, seen)).open(lock_for(file="q8/M.gguf")) as stream:
        assert stream.read() == BYTES
    assert seen == [f"https://huggingface.co/someone/Other-GGUF/resolve/{COMMIT}/q8/M.gguf"]


def test_a_redirect_must_stay_on_https() -> None:
    req = urllib.request.Request("https://huggingface.co/x")
    follow = HttpsOnly().redirect_request
    assert follow(req, None, 302, "Found", {}, "https://cdn.example/x") is not None  # type: ignore[arg-type]
    with pytest.raises(urllib.error.URLError, match="https"):
        follow(req, None, 302, "Found", {}, "http://cdn.example/x")  # type: ignore[arg-type]


# --- verify and run ----------------------------------------------------------------------------


@pytest.fixture
def ready(models: Path, pinned: Lock) -> Path:
    fetch(models, {}, FakeHub())
    return models


@pytest.fixture
def llama(tmp_path: Path) -> Path:
    path = tmp_path / "llama-server"
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    return path


class Exec:
    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str], dict[str, str]]] = []

    def __call__(self, path: str, argv: list[str], env: dict[str, str]) -> None:
        self.calls.append((path, argv, env))


def test_run_execs_the_verified_file(ready: Path, pinned: Lock, llama: Path) -> None:
    ex = Exec()
    run(ready, str(llama), {"HOME": "/h"}, ex)
    ((path, argv, env),) = ex.calls
    assert path == argv[0] == str(llama)
    assert argv == command(str(llama), ready, pinned)
    assert env == {"HOME": "/h"}


def test_the_command_serves_where_the_gate_asks_and_nothing_else(tmp_path: Path) -> None:
    argv = command("/x/llama-server", tmp_path, DEFAULT)
    opts = dict(zip(argv[1::2], argv[2::2], strict=False))
    assert opts["-m"] == str(tmp_path / DEFAULT.local_name)
    assert opts["--alias"] == DEFAULT.alias
    assert f"http://{opts['--host']}:{opts['--port']}" == DEFAULT_SECOND_OPINION_URL
    # An encoder reads a sequence in one micro-batch: it must hold the model's whole context
    # (8,192), or a long input fails "too large to process" (seen 2026-12-23).
    assert (opts["-b"], opts["-ub"]) == ("8192", "8192")
    # Privacy: no /slots (it shows requests), no page on another origin, nothing fetched, and
    # the log level that quotes no request (level 2 quotes a malformed one).
    assert opts["--cors-origins"] == "localhost"
    assert opts["-lv"] == "1"
    assert {"--no-slots", "--no-ui", "--offline"} <= set(argv)


def test_inherited_settings_cannot_change_the_server() -> None:
    env = {
        "HOME": "/h",
        "PATH": "/usr/bin",
        "LLAMA_ARG_CONNECT": "1",
        "HF_TOKEN": "t",
        "TMPDIR": "/t",
    }
    assert child_env(env) == {"HOME": "/h", "PATH": "/usr/bin", "TMPDIR": "/t"}


@pytest.mark.parametrize("damage", ["changed", "missing", "no lock"])
def test_a_file_that_is_not_the_locked_one_is_never_served(
    ready: Path, pinned: Lock, llama: Path, damage: str
) -> None:
    path = ready / pinned.local_name
    if damage == "changed":
        path.write_bytes(BYTES.replace(b"w", b"W"))
    elif damage == "missing":
        path.unlink()
    else:
        (ready / "sidecar.lock.json").unlink()
    ex = Exec()
    with pytest.raises(SidecarError):
        run(ready, str(llama), {}, ex)
    assert ex.calls == []


@pytest.mark.parametrize("bad", ["missing", "not executable", "relative"])
def test_a_missing_llama_server_is_named(
    ready: Path, llama: Path, bad: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = str(llama)
    if bad == "missing":
        llama.unlink()
    elif bad == "not executable":
        llama.chmod(0o644)
    else:
        monkeypatch.chdir(llama.parent)  # there, but only from here
        path = "llama-server"
    ex = Exec()
    with pytest.raises(SidecarError, match="llama-server"):
        run(ready, path, {}, ex)
    assert ex.calls == []


# --- the command line ----------------------------------------------------------------------------


def test_cli_run_exits_non_zero_without_a_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], llama: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    assert cli.main(["sidecar", "run", "--llama-server", str(llama)]) == cli.EXIT_START
    assert "seesaw sidecar: " in capsys.readouterr().err


def test_cli_fetch_uses_the_support_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    pinned: Lock,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in OTHER:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("seesaw.sidecar.fetch.HfHub", FakeHub)
    assert cli.main(["sidecar", "fetch"]) == 0
    models = tmp_path / "Library" / "Application Support" / "SeeSaw" / "models"
    assert verify(models) == pinned
    assert pinned.alias in capsys.readouterr().out


def test_cli_fetch_reports_a_bad_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SEESAW_SIDECAR_HF_REPO", "nonsense")
    monkeypatch.setenv("SEESAW_SIDECAR_HF_FILE", "x.gguf")
    assert cli.main(["sidecar", "fetch"]) == cli.EXIT_START
    assert "SEESAW_SIDECAR_HF_REPO" in capsys.readouterr().err
