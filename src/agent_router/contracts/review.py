"""Independent review of an exact, immutable diff."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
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


def acted_on(opinion: ReviewOpinion) -> tuple[Finding, ...]:
    """The findings of a request for changes the writers act on.

    The unresolved blockers and warnings, or every unresolved finding when it
    has neither.
    """
    open_ = [finding for finding in opinion.findings if not finding.resolved]
    return tuple([finding for finding in open_ if finding.severity != "suggestion"] or open_)


def unanswered(earlier: ReviewOpinion, later: ReviewOpinion) -> tuple[str, ...]:
    """The findings of a request for changes a later opinion of the same review leaves open.

    Each finding the writers acted on is answered by its id, about the same
    file, resolved or not; a blocker answered as not resolved stays a blocker.
    An id reused for something else answers nothing.
    """
    by_id = {finding.id: finding for finding in later.findings}
    left = []
    for finding in acted_on(earlier):
        answer = by_id.get(finding.id)
        if (
            answer is None
            or answer.file != finding.file
            or (
                finding.severity == "blocker"
                and not answer.resolved
                and answer.severity != "blocker"
            )
        ):
            left.append(finding.id)
    return tuple(left)


def left_open(
    reviews: Sequence[ReviewResult],
    dispatches: Mapping[str, tuple[str, int]],
    subject: RevisionSubject,
) -> tuple[str, ...]:
    """Blockers a review asked to change that its own approval of ``subject`` does not settle.

    ``dispatches`` names the plan node and attempt of each recorded dispatch.
    The opinions of one node are read in the order of its attempts, whatever
    rounds they are labelled with: a blocker of a request for changes stays open
    until a later opinion of that node lists it as resolved, by id and file, and
    an approval with one still open settles nothing. A review of no recorded
    dispatch is not part of any node's history.
    """
    left: list[str] = []
    for later in reviews:
        mine = dispatches.get(later.reviewer.agent_run_id)
        if later.subject != subject or later.opinion.verdict != "approve" or mine is None:
            continue
        node, attempt = mine
        history = sorted(
            (
                review
                for review in reviews
                if (at := dispatches.get(review.reviewer.agent_run_id)) is not None
                and at[0] == node
                and at[1] <= attempt
            ),
            key=lambda review: dispatches[review.reviewer.agent_run_id][1],
        )
        open_: dict[tuple[str, str | None], str] = {}
        for review in history:
            for finding in review.opinion.findings:
                if finding.resolved:
                    open_.pop((finding.id, finding.file), None)
            if review.opinion.verdict == "request_changes":
                for finding in review.opinion.findings:
                    if finding.severity == "blocker" and not finding.resolved:
                        open_[finding.id, finding.file] = finding.id
        left.extend(open_.values())
    return tuple(dict.fromkeys(left))
