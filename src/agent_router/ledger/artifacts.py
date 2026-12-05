"""What runs produce, kept by the digest of its content.

An artifact is written once, under the name its digest gives it, and never
changed: whoever reads it by that name reads what was digested. The directory
is the router's alone, inside its state directory, and no child is shown it
(ADR 0006): a run's artifacts reach another dispatch only as what the router
hands on, never as a path.

Which run an artifact is of, and which revisions it is about, is the ledger's
record (``store.Artifact``), not the file's: one content can be two runs'.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import secrets
from pathlib import Path

#: The directory of the artifacts inside the state directory.
DIRECTORY = "artifacts"
#: The largest artifact the router keeps.
MAX_BYTES = 16 * 1024 * 1024

_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")


class ArtifactError(Exception):
    """An artifact cannot be kept or read."""


def digest(content: bytes) -> str:
    return "sha256:" + hashlib.sha256(content).hexdigest()


class Artifacts:
    """The content-addressed store of one installation."""

    def __init__(self, state_dir: Path) -> None:
        self._root = state_dir / DIRECTORY

    def _path(self, name: str) -> Path:
        if not _DIGEST.fullmatch(name):
            raise ArtifactError("an artifact is named by its sha256 digest")
        hexdigest = name.removeprefix("sha256:")
        return self._root / hexdigest[:2] / hexdigest[2:]

    def keep(self, content: bytes) -> str:
        """Keep content and return its digest. Keeping the same content again changes nothing."""
        if len(content) > MAX_BYTES:
            raise ArtifactError(f"an artifact is at most {MAX_BYTES} bytes")
        name = digest(content)
        path = self._path(name)
        if path.is_file():
            if self.read(name) != content:
                raise ArtifactError("an artifact on disk is not what its name says")
            return name
        before = os.umask(0o077)
        try:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            partial = path.with_name(f".{path.name}.{secrets.token_hex(8)}")
            descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400)
            try:
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(partial, path)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(partial)
                raise
        finally:
            os.umask(before)
        return name

    def read(self, name: str) -> bytes:
        """The content of an artifact, checked against its name."""
        path = self._path(name)
        try:
            content = path.read_bytes()
        except OSError as error:
            raise ArtifactError(f"the artifact cannot be read ({error.strerror})") from None
        if digest(content) != name:
            raise ArtifactError("an artifact on disk is not what its name says")
        return content
