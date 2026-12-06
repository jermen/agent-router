"""Evidence from external CI: a job's own report on exactly the run's revision (ADR 0020).

A CI job counts for a check only as the job the pinned configuration names
(``CheckDef.ci_job``), only when it ran the run's head on the run's own branch
(``run_branch``), and only by its final status: ``success`` passed, ``failed``
failed, ``canceled`` an error. A job that is pending, manual, skipped, missing,
or whose state the source could not tell is no evidence at all, which the gate
reads as missing: never as a pass, and never as a job that is not there when
nobody knows.

A Terraform plan job hands over its plan, and the router counts it as it
counts its own (``terraform``): a summary the job writes is not read. A plan
job that succeeded without a plan the router can count is an error, and so is
one whose plan was not kept as exactly the bytes that were counted, for this
run and revision.

Nothing is pushed in this version, so the executor has no source and every
required CI job is missing evidence (``Executor``); this module is what a
source plugs into.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol

from ..contracts.base import CheckKind
from ..contracts.evidence import ArtifactRef, EvidenceProducer, GateEvidence, RevisionSubject
from ..contracts.project import CheckDef
from ..contracts.result import run_branch
from . import terraform
from .runner import evidence_id

#: A job's final statuses, and what each is as evidence.
FINAL = {"success": "passed", "failed": "failed", "canceled": "error"}


@dataclass(frozen=True)
class CiJob:
    """A job of a pipeline as the host reports it."""

    name: str
    status: str
    sha: str
    ref: str
    url: str
    pipeline_id: str
    started_at: datetime
    finished_at: datetime
    #: The plan the job saved, as ``terraform show -json`` wrote it, when it saved one.
    plan: bytes | None = None


Unknown = Literal["unknown"]


class CiSource(Protocol):
    """Where a job is read: the host's API. ``None``: no such job; ``"unknown"``: not known."""

    def job(self, repository: str, head: str, job: str) -> CiJob | None | Unknown: ...


def ci_evidence(
    check: CheckDef,
    found: CiJob | None | Unknown,
    *,
    run_id: str,
    subject: RevisionSubject,
    keep: Callable[[bytes], ArtifactRef | None],
) -> GateEvidence | None:
    """The evidence a job is for a check of a revision of a run, or ``None`` when it is none.

    ``keep`` keeps a plan's bytes as an artifact of the run bound to the
    subject's revisions, or returns ``None`` when it cannot.
    """
    if check.ci_job is None:
        raise ValueError("a local check is not read from CI")
    if found is None or found == "unknown":
        return None
    if (
        found.name != check.ci_job
        or found.sha != subject.head_revision
        or found.ref != run_branch(run_id)
        or found.status not in FINAL
        or not found.url.startswith("https://")
    ):
        return None
    status = FINAL[found.status]
    reported: dict[str, object] = {}
    artifacts: list[ArtifactRef] = []
    if check.kind is CheckKind.TERRAFORM_PLAN and status == "passed":
        counted = None
        if found.plan is not None:
            try:
                counted = terraform.count(found.plan)
            except terraform.Unreadable:
                counted = None
        kept = keep(found.plan) if counted is not None and found.plan is not None else None
        if counted is None or kept is None or found.plan is None:
            status = "error"
        elif not _kept_as_counted(kept, found.plan, run_id, subject):
            status, kept = "error", None
        else:
            artifacts.append(kept)
            reported = {
                "plan_digest": kept.digest,
                "destructive_changes": counted.destructive,
                "replacements": counted.replacements,
            }
    try:
        return _evidence(check, found, run_id, subject, status, artifacts, reported)
    except ValueError:
        # A report the contract does not take (a link that is not one, an end before its start)
        # is no evidence.
        return None


def _kept_as_counted(kept: ArtifactRef, plan: bytes, run_id: str, subject: RevisionSubject) -> bool:
    """Whether what was kept is the plan that was counted, as an artifact of this revision."""
    return (
        kept.kind == "iac_plan"
        and kept.digest == "sha256:" + hashlib.sha256(plan).hexdigest()
        and kept.size_bytes == len(plan)
        and kept.run_id == run_id
        and kept.base_revision == subject.base_revision
        and kept.head_revision == subject.head_revision
    )


def _evidence(
    check: CheckDef,
    found: CiJob,
    run_id: str,
    subject: RevisionSubject,
    status: str,
    artifacts: list[ArtifactRef],
    reported: dict[str, object],
) -> GateEvidence:
    return GateEvidence(
        contract_version="1",
        evidence_id=evidence_id(run_id, check.id, subject),
        run_id=run_id,
        check=check.id,
        kind=check.kind,
        subject=subject,
        status=status,  # type: ignore[arg-type]
        producer=EvidenceProducer(
            kind="external_ci",
            id=f"pipeline {found.pipeline_id}"[:500],
            job=check.ci_job,
            url=found.url,
        ),
        artifacts=tuple(artifacts),
        started_at=found.started_at,
        finished_at=found.finished_at,
        **reported,  # type: ignore[arg-type]
    )
