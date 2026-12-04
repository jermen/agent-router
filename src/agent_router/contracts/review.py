"""Independent review of an exact, immutable diff."""

from __future__ import annotations

from typing import Literal, Self

from pydantic import Field, model_validator

from .base import (
    AgentRunId,
    Contract,
    Digest,
    EvidenceId,
    Level,
    LongText,
    ReviewId,
    RunId,
    ShortText,
    Slug,
    Timestamp,
    VersionedContract,
    is_relative_glob,
    unique,
)
from .evidence import RevisionSubject


class Finding(Contract):
    id: Slug
    severity: Literal["blocker", "warning", "suggestion"]
    title: ShortText
    body: LongText
    file: str | None = None
    line: int | None = Field(ge=1, default=None)
    evidence: LongText
    uncertainty: Level
    resolved: bool = False

    @model_validator(mode="after")
    def _location(self) -> Self:
        if self.file is not None and not is_relative_glob(self.file):
            raise ValueError("a finding points at a repository-relative file")
        if self.line is not None and self.file is None:
            raise ValueError("a line number needs a file")
        return self


class ReviewOpinion(VersionedContract):
    """What a reviewer returns: findings and a verdict.

    This is the whole of the reviewer's own output and, like all model output, a
    claim. Who reviewed, which revision, and what they were given is recorded by
    the router in ``ReviewResult`` and cannot be stated here.
    """

    findings: tuple[Finding, ...] = ()
    verdict: Literal["approve", "request_changes", "abstain"]

    @model_validator(mode="after")
    def _sound(self) -> Self:
        if not unique(tuple(finding.id for finding in self.findings)):
            raise ValueError("finding ids must be unique")
        if self.verdict == "approve" and self.unresolved_blockers:
            raise ValueError("approval with an unresolved blocker is contradictory")
        return self

    @property
    def unresolved_blockers(self) -> bool:
        return any(f.severity == "blocker" and not f.resolved for f in self.findings)


class Reviewer(Contract):
    """The registry model that reviewed and the dispatch that proves it.

    v1 has no human reviewer. A person reviews the returned patch or the merge
    request outside the router, where the model of their session cannot speak
    for them.
    """

    registry_id: Slug
    manufacturer: Slug
    agent_run_id: AgentRunId


class ReviewInputs(Contract):
    """What the reviewer was given: requirements, evidence, the diff. No rationale first.

    ``requirements`` lists the digest of every requirement item of the run's
    context, the person's own instructions included. A review that saw only some
    of them did not review against the task.
    """

    requirements: tuple[Digest, ...] = Field(min_length=1)
    evidence: tuple[EvidenceId, ...] = ()
    implementer_rationale_included: bool


class ReviewResult(VersionedContract):
    """The router's record of one review of one revision.

    Only ``opinion`` comes from the reviewer. An approving opinion is an input to
    the gate, not an authorization: it counts only when the reviewer is
    independent of every manufacturer that contributed to the reviewed diff, when
    the recorded dispatch really was that reviewer, and never for a later revision.
    """

    review_id: ReviewId
    run_id: RunId
    reviewer: Reviewer
    subject: RevisionSubject
    contributors: tuple[Slug, ...] = Field(min_length=1)
    inputs: ReviewInputs
    round: int = Field(ge=1, le=5)
    opinion: ReviewOpinion
    created_at: Timestamp

    @property
    def independent(self) -> bool:
        return self.reviewer.manufacturer not in self.contributors

    @model_validator(mode="after")
    def _sound(self) -> Self:
        if not unique(self.contributors):
            raise ValueError("contributing manufacturers are listed once")
        if not unique(self.inputs.evidence) or not unique(self.inputs.requirements):
            raise ValueError("evidence and requirements given to the reviewer are listed once")
        if self.round == 1 and self.inputs.implementer_rationale_included:
            raise ValueError("the first review round does not see the implementer's rationale")
        if self.opinion.verdict == "approve" and not self.independent:
            raise ValueError("a reviewer cannot approve work of its own manufacturer")
        return self
