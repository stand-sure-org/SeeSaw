"""Which model file the sidecar serves: the shipped pin, the lock file, and the hash check."""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import asdict, dataclass, fields
from pathlib import Path, PurePosixPath

from seesaw.settings import support_dir

LOCK_NAME = "sidecar.lock.json"
REPO_ENV = "SEESAW_SIDECAR_HF_REPO"
FILE_ENV = "SEESAW_SIDECAR_HF_FILE"

_PART = r"[A-Za-z0-9_][A-Za-z0-9_.-]*"
_REPO = re.compile(rf"{_PART}/{_PART}")  # no comma: ``--alias`` takes a comma-separated list
_FILE = re.compile(rf"(?:{_PART}/)*{_PART}\.gguf")
_COMMIT = re.compile(r"[0-9a-f]{40}")
_SHA256 = re.compile(r"[0-9a-f]{64}")


class SidecarError(Exception):
    """The model cannot be fetched, checked or served; the message says why."""


@dataclass(frozen=True, slots=True)
class Lock:
    """One exact file. Checked on construction, so a lock file or a hub reply cannot put
    anything but plain names into a path, a URL or an argument."""

    repo: str
    file: str
    commit: str
    sha256: str
    size: int

    def __post_init__(self) -> None:
        check_source(self.repo, self.file)
        for name, rule in (("commit", _COMMIT), ("sha256", _SHA256)):
            value = getattr(self, name)
            if not isinstance(value, str) or not rule.fullmatch(value):
                raise SidecarError(f"not a valid {name}")
        if type(self.size) is not int or self.size <= 0:
            raise SidecarError("not a valid size")

    @property
    def alias(self) -> str:
        """What the server calls itself in every reply, so a swap shows up in the data."""
        return f"{self.repo}@{self.commit[:12]}"

    @property
    def local_name(self) -> str:
        return f"{PurePosixPath(self.file).stem}-{self.commit[:12]}.gguf"


def check_source(repo: object, file: object) -> None:
    if not isinstance(repo, str) or not _REPO.fullmatch(repo):
        raise SidecarError(f"the model repo ({REPO_ENV}) must be <owner>/<name>")
    if not isinstance(file, str) or not _FILE.fullmatch(file):
        raise SidecarError(f"the model file ({FILE_ENV}) must be a .gguf path in the repo")


DEFAULT = Lock(
    repo="ggml-org/Julia-1-GGUF",
    file="Julia-1-Q8_0.gguf",
    commit="28ada03933a77bd332c197dc86fc2cb24e43b8f9",
    sha256="ff6cbbe856f1810a8b171528ea908d3b43b5742e73f0698689467559078f347d",
    size=168_166_400,
)
"""Moves only with a change to this source (and a re-install)."""


def models_dir() -> Path:
    return support_dir() / "models"


def load_lock(models: Path) -> Lock | None:
    """The installed lock, None if there is none. A damaged one is an error: treating it as
    missing would quietly put the default back over the owner's choice."""
    path = models / LOCK_NAME
    try:
        doc = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise SidecarError(_damaged(path, type(exc).__name__)) from None
    if not isinstance(doc, dict) or doc.keys() != {f.name for f in fields(Lock)}:
        raise SidecarError(_damaged(path, "wrong keys"))
    try:
        return Lock(**doc)
    except SidecarError as exc:
        raise SidecarError(_damaged(path, str(exc))) from None


def _damaged(path: Path, why: str) -> str:
    return f"unusable lock file {path} ({why}); delete it and install again"


def save_lock(models: Path, lock: Lock) -> None:
    tmp = models / f"{LOCK_NAME}.part"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(asdict(lock), f, indent=2)
        f.write("\n")
    tmp.replace(models / LOCK_NAME)


def matches(models: Path, lock: Lock) -> bool:
    """Is the local file there, and exactly the locked one? (About 0.3 s for 168 MB.)"""
    try:
        with (models / lock.local_name).open("rb") as f:
            return hashlib.file_digest(f, "sha256").hexdigest() == lock.sha256
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise SidecarError(f"cannot read the model file ({type(exc).__name__})") from None


def verify(models: Path) -> Lock:
    """The lock, once the file on disk matches it; else ``SidecarError``."""
    lock = load_lock(models)
    if lock is None:
        raise SidecarError(f"no model installed in {models}")
    if not matches(models, lock):
        raise SidecarError(
            f"{models / lock.local_name} is missing or does not match its locked sha256"
        )
    return lock
