"""``seesaw sidecar fetch``: download the pinned model file, check it, lock it.

Which model: ``SEESAW_SIDECAR_HF_REPO`` / ``_FILE``, else the installed lock's, else the
shipped default. The default's commit and sha256 are in the source. Any other model's are asked
from Hugging Face once, before the download, and then kept by the lock file, so a re-install
never moves the weights.
"""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from seesaw.sidecar import model
from seesaw.sidecar.model import (
    FILE_ENV,
    REPO_ENV,
    Lock,
    SidecarError,
    check_source,
    load_lock,
    matches,
    save_lock,
)

HUB = "https://huggingface.co"
TIMEOUT_S = 30.0
"""Per socket operation, not for the whole download."""
_CHUNK = 1024 * 1024
_API_MAX = 8 * 1024 * 1024


class Readable(Protocol):
    def read(self, n: int, /) -> bytes: ...


class Hub(Protocol):
    def resolve(self, repo: str, file: str) -> Lock:
        """The file at the repo's latest commit, with the hash the hub has for it."""
        ...

    def open(self, lock: Lock) -> AbstractContextManager[Readable]: ...


@dataclass(frozen=True, slots=True)
class Fetched:
    lock: Lock
    downloaded: bool


def fetch(models: Path, env: Mapping[str, str], hub: Hub) -> Fetched:
    """Nothing changes unless the whole file arrived with the right hash: the file is renamed
    into place first, the lock second. An earlier model's file is left where it is."""
    current = load_lock(models)
    try:
        lock = _wanted(env, current, hub)
        models.mkdir(mode=0o700, parents=True, exist_ok=True)
        models.chmod(0o700)
        have = matches(models, lock)
        if not have:
            _download(models, lock, hub)
        if lock != current:
            save_lock(models, lock)
    except (
        OSError,
        http.client.HTTPException,
    ) as exc:  # URLError and every socket error are OSErrors
        reason = getattr(exc, "reason", None)
        detail = f": {type(reason).__name__}" if isinstance(reason, Exception) else ""
        code = f" {exc.code}" if isinstance(exc, urllib.error.HTTPError) else ""
        raise SidecarError(f"fetch failed ({type(exc).__name__}{code}{detail})") from None
    return Fetched(lock, downloaded=not have)


def _wanted(env: Mapping[str, str], current: Lock | None, hub: Hub) -> Lock:
    default = model.DEFAULT
    repo, file = env.get(REPO_ENV, ""), env.get(FILE_ENV, "")
    if repo or file:
        repo = repo or default.repo
        if not file:
            if repo != default.repo:
                raise SidecarError(f"set {FILE_ENV} too: the .gguf file in {REPO_ENV}")
            file = default.file
    else:
        source = current or default
        repo, file = source.repo, source.file
    check_source(repo, file)
    for known in (default, current):  # the default first: its pin moves with the source
        if known is not None and (known.repo, known.file) == (repo, file):
            return known
    return hub.resolve(repo, file)


def _download(models: Path, lock: Lock, hub: Hub) -> None:
    part = models / f"{lock.local_name}.part"
    digest, size = hashlib.sha256(), 0
    try:
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as out, hub.open(lock) as stream:
            while size <= lock.size and (chunk := stream.read(_CHUNK)):
                out.write(chunk)
                digest.update(chunk)
                size += len(chunk)
        if size != lock.size:
            raise SidecarError(f"the download's size is not the expected {lock.size} bytes")
        if digest.hexdigest() != lock.sha256:
            raise SidecarError("the download's sha256 is not the expected one")
        part.replace(models / lock.local_name)
    finally:
        part.unlink(missing_ok=True)


# --- Hugging Face over HTTPS -------------------------------------------------------------------


class HttpsOnly(urllib.request.HTTPRedirectHandler):
    """The hub redirects downloads to its CDN; no hop may leave https."""

    def redirect_request(
        self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> urllib.request.Request | None:
        if urllib.parse.urlsplit(newurl).scheme != "https":
            raise urllib.error.URLError("redirected away from https")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


@contextlib.contextmanager
def _open_https(url: str) -> Iterator[Readable]:
    opener = urllib.request.build_opener(HttpsOnly())
    with opener.open(url, timeout=TIMEOUT_S) as resp:
        yield resp


class HfHub:
    def __init__(
        self, open_url: Callable[[str], AbstractContextManager[Readable]] = _open_https
    ) -> None:
        self._open_url = open_url

    def resolve(self, repo: str, file: str) -> Lock:
        with self._open_url(f"{HUB}/api/models/{repo}/revision/main?blobs=true") as resp:
            raw = resp.read(_API_MAX)
        try:
            doc = json.loads(raw)
            blobs = {s["rfilename"]: s.get("lfs") for s in doc["siblings"]}
            lfs = blobs[file]
            return Lock(repo, file, doc["sha"], lfs["sha256"], lfs["size"])
        except (ValueError, KeyError, TypeError, AttributeError):
            raise SidecarError(f"Hugging Face lists no {file} with a sha256 in {repo}") from None

    def open(self, lock: Lock) -> AbstractContextManager[Readable]:
        return self._open_url(f"{HUB}/{lock.repo}/resolve/{lock.commit}/{lock.file}")
