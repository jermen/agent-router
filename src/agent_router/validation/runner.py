"""The trusted runner: a project's local check, run by the router on one revision (ADR 0020).

What runs is the argument vector of the pinned configuration, never one the
revision states: a patch cannot change which program a check is, nor drop a
check. It runs on a copy of the revision's files that nothing else uses,
inside the sandbox (``runtime.sandbox``) without network, with a home and a
temporary directory of its own and no secret of any kind, for at most the
check's time. Its exit status is the result: 0 passed, any other failed.
Anything else (it could not start, ran out of time, wrote more than it may,
left something running, the sandbox could not be made) is an error, which
counts as no pass.

A Terraform plan check writes the plan as ``terraform show -json`` does to
its standard output. The router counts exactly those bytes (``terraform``),
keeps them as an artifact, and binds the evidence to their digest, computed
once from the bytes and compared with what was kept: what a reviewer is
later given is read back by that digest and held to it.

Output that was written and could not be kept makes the check an error: a
log that is not there says the check wrote nothing, never that its words
were lost.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .. import __version__
from ..contracts.base import CheckKind
from ..contracts.evidence import ArtifactRef, EvidenceProducer, GateEvidence, RevisionSubject
from ..contracts.project import CheckDef, reading
from ..contracts.redaction import redact
from ..ledger.artifacts import MAX_BYTES, ArtifactError, Artifacts
from ..runtime import environment
from ..runtime.process import Limits, run
from ..runtime.sandbox import Sandbox, SandboxError
from . import terraform

#: Who the evidence of this runner names as its producer.
PRODUCER = f"agent-router/{__version__}"
#: How much of a check's output is kept as its log.
LOG_BYTES = 256 * 1024


def evidence_id(run_id: str, check: str, subject: RevisionSubject) -> str:
    """The one id of a check's evidence for a revision of a run."""
    named = "\0".join((run_id, check, subject.canonical_json()))
    return "ev_" + hashlib.sha256(named.encode()).hexdigest()[:32]


@dataclass(frozen=True)
class Ran:
    """What a check's run left: its evidence, and why it is no pass when it is not."""

    evidence: GateEvidence
    why: str | None


class Runner:
    """Runs local checks. ``sandbox`` is ``None`` only as a test's stand-in."""

    def __init__(
        self,
        artifacts: Artifacts,
        *,
        sandbox: Sandbox | None,
        clock: Callable[[], datetime],
        retention: Callable[[datetime], datetime | None] = lambda _: None,
    ) -> None:
        self._artifacts = artifacts
        self._sandbox = sandbox
        self._clock = clock
        self._retention = retention

    def run(
        self,
        check: CheckDef,
        *,
        run_id: str,
        subject: RevisionSubject,
        files: Path,
        private: Path,
        cancel: threading.Event | None = None,
    ) -> Ran:
        """Run one local check on ``files``, the revision ``subject.head_revision`` names.

        ``private`` is a directory of the router's that the check may write to
        (its home and temporary directory); it is not removed here.
        """
        if check.argv is None:
            raise ValueError("a CI job is not run by the router")
        started = self._clock()
        home, temporary = private / "home", private / "tmp"
        for place in (home, temporary):
            place.mkdir(mode=0o700, parents=True, exist_ok=True)
        output = bytearray()

        def ended(status: str, why: str | None, **plan: object) -> Ran:
            return self._evidence(
                check, run_id, subject, started, status, why, bytes(output), stderr, **plan
            )

        stderr = ""
        program = _program(check.argv[0], files)
        if program is None:
            return ended(
                "error",
                f"the program '{check.argv[0][:100]}' is not there, or not the operator's",
            )
        for given in reading(check.argv).operators:
            # A file the check is given by its whole path: the operator's, outside the revision.
            if _installed(given, files) is None:
                return ended(
                    "error", f"the file '{given[:100]}' the check is given is not the operator's"
                )
        command = [str(program), *check.argv[1:]]
        if self._sandbox is not None:
            try:
                command = self._sandbox.wrap(
                    command,
                    workdir=files,
                    writable=True,
                    private=private,
                    home=None,
                    network=False,
                )
            except SandboxError as unmade:
                return ended("error", f"the sandbox cannot be made ({unmade})")
        limit = MAX_BYTES
        done = run(
            command,
            environment=environment.child(private, {}, inherited={}),
            directory=files,
            said=Path(os.devnull),
            limits=Limits(seconds=check.timeout_s, output_bytes=limit, line_bytes=limit),
            line=lambda _: None,
            # Exactly as written: a plan is counted, kept and shown as the bytes it is.
            raw=output.extend,
            cancel=cancel,
        )
        stderr = done.error_output
        if done.how != "exited" or done.unstarted is not None or done.refused is not None:
            why = done.unstarted or done.refused or done.how
            return ended("error", f"the check did not run to its end ({why})")
        if not done.all_ended:
            return ended("error", "the check left processes that could not be ended")
        if done.exit is None:
            return ended("error", "the check's exit status is not known")
        if done.exit != 0:
            return ended("failed", f"the check exited with status {done.exit}")
        if check.kind is not CheckKind.TERRAFORM_PLAN:
            return ended("passed", None)
        plan = bytes(output)
        output.clear()
        try:
            counted = terraform.count(plan)
        except terraform.Unreadable as unread:
            return ended("error", f"its output is no plan ({unread})")
        return ended("passed", None, plan=plan, counted=counted)

    def _evidence(
        self,
        check: CheckDef,
        run_id: str,
        subject: RevisionSubject,
        started: datetime,
        status: str,
        why: str | None,
        output: bytes,
        stderr: str,
        plan: object = None,
        counted: object = None,
    ) -> Ran:
        finished = self._clock()
        artifacts: list[ArtifactRef] = []
        reported: dict[str, object] = {}
        if isinstance(plan, bytes) and isinstance(counted, terraform.Counted):
            kept = self._keep(run_id, subject, plan, "iac_plan", "application/json", finished)
            if kept is None:
                status, why = "error", "the plan could not be kept"
            else:
                artifacts.append(kept)
                reported = {
                    "plan_digest": kept.digest,
                    "destructive_changes": counted.destructive,
                    "replacements": counted.replacements,
                }
        log = (output.decode("utf-8", "replace") + stderr)[-LOG_BYTES:]
        if log:
            clean, _ = redact(log)
            kept = self._keep(run_id, subject, clean.encode(), "log", "text/plain", finished)
            if kept is not None:
                artifacts.append(kept)
            elif status != "error":
                status, why = "error", "the check's output could not be kept"
        evidence = GateEvidence(
            contract_version="1",
            evidence_id=evidence_id(run_id, check.id, subject),
            run_id=run_id,
            check=check.id,
            kind=check.kind,
            subject=subject,
            status=status,  # type: ignore[arg-type]
            producer=EvidenceProducer(kind="trusted_runner", id=PRODUCER),
            artifacts=tuple(artifacts),
            started_at=started,
            finished_at=finished,
            **reported,  # type: ignore[arg-type]
        )
        return Ran(evidence, why)

    def _keep(
        self,
        run_id: str,
        subject: RevisionSubject,
        content: bytes,
        kind: str,
        media_type: str,
        now: datetime,
    ) -> ArtifactRef | None:
        expected = "sha256:" + hashlib.sha256(content).hexdigest()
        try:
            name = self._artifacts.keep(content)
        except (ArtifactError, OSError):
            return None
        if name != expected:
            # Kept under another name than the bytes have: not these bytes.
            return None
        return ArtifactRef(
            artifact_id=f"art_{name[7:39]}",
            run_id=run_id,
            kind=kind,  # type: ignore[arg-type]
            digest=name,
            size_bytes=len(content),
            media_type=media_type,
            base_revision=subject.base_revision,
            head_revision=subject.head_revision,
            created_at=now,
            retain_until=self._retention(now),
        )


def _program(name: str, files: Path) -> Path | None:
    """The program a check names: on the router's fixed ``PATH``, by its whole path, or a
    file of the revision by a path from its root (never outside it, never through a link).

    A program named by its whole path, or found on the ``PATH``, is an
    installation of the operator's: a file outside the revision's copy that
    nobody but root or the router's user can change or put another in place of
    (``_trusted``). It is run by the path it resolved to.
    """
    if "/" not in name:
        found = shutil.which(name, path=environment.PATH)
        return _installed(found, files) if found else None
    if os.path.isabs(name):
        # As written: ``Path`` would drop a trailing ``/`` or ``.`` the system does not.
        return _installed(name, files)
    root = files.resolve()
    path = (root / name).resolve()
    # Reached through no link: a link would make another file of the revision the program,
    # one the check's definition does not name.
    if path != root and root in path.parents and path == Path(os.path.normpath(root / name)):
        return path
    return None


def _installed(name: str, files: Path) -> Path | None:
    real = _trusted(name)
    try:
        root = files.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if real is None or real == root or root in real.parents:
        return None
    return real


#: The most links a name may lead through, as the system allows.
_LINKS = 40


def _parts(name: str) -> list[str]:
    """A name's entries, as the system walks them: one ending in ``/`` must be a directory,
    so it ends in ``.``, an entry only a directory has."""
    parts = [part for part in name.split("/") if part]
    if name.endswith("/") and parts:
        parts.append(".")
    return parts


def _trusted(name: str) -> Path | None:
    """The file a whole path leads to, when nobody but root or the router's user can change
    what it leads to; ``None`` otherwise.

    The name is walked as the system walks it, one entry at a time and every
    link as it leads: each directory on the way is the operator's and writable
    by nobody else (unless sticky), each link is the operator's, an entry
    followed by another (also ``.`` or ``..``, also a trailing ``/``) is a
    directory, and what the walk ends at is a regular file of the operator's
    that nobody else may write. A name that cannot be walked is ``None``.
    """
    if not name.startswith("/"):
        return None
    pending = _parts(name)
    current = "/"
    links = 0
    try:
        if not _operators(os.stat("/"), sticky=True):
            return None
        while pending:
            part = pending.pop(0)
            if part == ".":
                continue
            if part == "..":
                # ``current`` was reached through no link, so its parent is its name's.
                current = os.path.dirname(current)
                continue
            here = os.path.join(current, part)
            status = os.lstat(here)
            if stat.S_ISLNK(status.st_mode):
                links += 1
                if links > _LINKS or status.st_uid not in (0, os.geteuid()):
                    return None
                target = os.readlink(here)
                if target.startswith("/"):
                    current = "/"
                pending = _parts(target) + pending
                continue
            if pending and (
                not stat.S_ISDIR(status.st_mode) or not _operators(status, sticky=True)
            ):
                return None
            current = here
        # Whatever the last entry was, the walk ends at a regular file of the operator's.
        status = os.lstat(current)
    except OSError:
        return None
    if not stat.S_ISREG(status.st_mode) or not _operators(status, sticky=False):
        return None
    return Path(current)


def _operators(status: os.stat_result, *, sticky: bool) -> bool:
    """Owned by root or the router's user, and writable by nobody else (unless sticky)."""
    if status.st_uid not in (0, os.geteuid()):
        return False
    shared = status.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
    return not shared or (sticky and bool(status.st_mode & stat.S_ISVTX))
