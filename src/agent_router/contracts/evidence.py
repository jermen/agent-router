"""Artifacts and trusted validation evidence, bound to an exact revision."""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import Field, StringConstraints, model_validator

from .base import (
    ArtifactId,
    CheckKind,
    Contract,
    Digest,
    EvidenceId,
    Revision,
    RunId,
    ShortText,
    Slug,
    Timestamp,
    VersionedContract,
)


class ArtifactRef(Contract):
    """Reference to stored content, bound to its run, revisions and digest."""

    artifact_id: ArtifactId
    run_id: RunId
    kind: Literal["context", "plan", "diff", "iac_plan", "log", "report", "review", "evidence"]
    digest: Digest
    size_bytes: int = Field(ge=0)
    media_type: Annotated[str, StringConstraints(pattern=r"^[a-z0-9.+-]+/[a-z0-9.+-]+$")]
    base_revision: Revision | None = None
    head_revision: Revision | None = None
    created_at: Timestamp
    retain_until: Timestamp | None = None

    @model_validator(mode="after")
    def _diff_is_bound(self) -> Self:
        if self.kind in ("diff", "iac_plan") and not (self.base_revision and self.head_revision):
            raise ValueError(f"a '{self.kind}' artifact is bound to base and head revisions")
        return self


class RevisionSubject(Contract):
    """The exact change a review or a check looked at."""

    base_revision: Revision
    head_revision: Revision
    diff_digest: Digest


class EvidenceProducer(Contract):
    """Who produced the evidence. A model is not a possible producer.

    External CI names the job that ran, so the gate can compare it with the job
    the project configuration requires.
    """

    kind: Literal["trusted_runner", "external_ci"]
    id: ShortText
    job: ShortText | None = None
    url: Annotated[str, StringConstraints(pattern=r"^https://[^\s@]+$", max_length=500)] | None = (
        None
    )

    @model_validator(mode="after")
    def _ci_is_traceable(self) -> Self:
        if (self.kind == "external_ci") != (self.job is not None):
            raise ValueError("external CI evidence names its job; the trusted runner has none")
        if self.kind == "external_ci" and self.url is None:
            raise ValueError("external CI evidence links the pipeline it came from")
        return self


class GateEvidence(VersionedContract):
    """Result of one deterministic check for one exact revision.

    Evidence comes from a trusted runner or external CI. An implementer's
    statement that tests passed is not evidence and has no representation here.

    Infrastructure plan evidence carries the plan itself as an artifact bound to
    the same revisions. ``destructive_changes`` counts every resource the plan
    deletes or replaces; ``replacements`` is the part of them that is recreated.
    A plan job that failed before producing a plan reports neither.
    """

    evidence_id: EvidenceId
    run_id: RunId
    check: Slug
    kind: CheckKind
    subject: RevisionSubject
    status: Literal["passed", "failed", "error"]
    producer: EvidenceProducer
    plan_digest: Digest | None = None
    destructive_changes: int | None = Field(ge=0, default=None)
    replacements: int | None = Field(ge=0, default=None)
    artifacts: tuple[ArtifactRef, ...] = ()
    started_at: Timestamp
    finished_at: Timestamp

    @model_validator(mode="after")
    def _bound(self) -> Self:
        if self.finished_at < self.started_at:
            raise ValueError("evidence cannot finish before it starts")
        revisions = (self.subject.base_revision, self.subject.head_revision)
        for artifact in self.artifacts:
            if artifact.run_id != self.run_id:
                raise ValueError("evidence cannot reference another run's artifact")
            bound = artifact.head_revision is not None
            if bound and (artifact.base_revision, artifact.head_revision) != revisions:
                raise ValueError(
                    "an evidence artifact belongs to the revisions the evidence is about"
                )
        reported = (self.plan_digest, self.destructive_changes, self.replacements)
        if self.kind is not CheckKind.TERRAFORM_PLAN:
            if any(value is not None for value in reported):
                raise ValueError("only terraform plan evidence reports a plan")
            return self
        plans = [artifact for artifact in self.artifacts if artifact.kind == "iac_plan"]
        if self.status != "passed" and not plans and all(value is None for value in reported):
            # The job ended before it produced a plan. That is reported as it is:
            # no invented artifact and no claim of zero changes.
            return self
        if (
            self.plan_digest is None
            or self.destructive_changes is None
            or self.replacements is None
        ):
            raise ValueError(
                "terraform plan evidence records the plan digest, destructive changes "
                "and replacements"
            )
        if self.replacements > self.destructive_changes:
            raise ValueError("replacements are destructive changes and are counted among them")
        if len(plans) != 1 or plans[0].digest != self.plan_digest:
            raise ValueError("terraform plan evidence carries exactly the plan it reports on")
        return self
