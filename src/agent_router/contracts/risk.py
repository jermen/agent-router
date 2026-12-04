"""Risk assessment: an untrusted model claim next to the authoritative decision."""

from __future__ import annotations

from typing import Literal, Self

from pydantic import model_validator

from .base import (
    AssessmentId,
    Complexity,
    Contract,
    Digest,
    Level,
    LongText,
    PolicyVersion,
    RiskLevel,
    RunId,
    Sensitivity,
    ShortText,
    Slug,
    Timestamp,
    Version,
    VersionedContract,
    restricting_part,
    risk_rank,
)


class ModelRiskClaim(Contract):
    """Structured classifier output. A claim, never proof of low risk."""

    source: Literal["model"]
    model: Slug
    risk: RiskLevel
    complexity: Complexity
    blast_radius: Level
    uncertainty: Level
    reversibility: Literal["reversible", "hard_to_reverse", "irreversible"]
    production_impact: bool
    data_sensitivity: Sensitivity
    required_capabilities: tuple[Slug, ...] = ()
    dependencies: tuple[ShortText, ...] = ()
    rationale: LongText


class PolicyFloor(Contract):
    """A deterministic rule that matched and the minimum risk it imposes."""

    rule: Slug
    origin: Literal["trusted", "project"]
    #: For a rule a running run was given by a later version of the trusted
    #: policy: that version. A rule is known by its id and this together.
    revision: Version | None = None
    min_risk: RiskLevel
    reason: ShortText

    @model_validator(mode="after")
    def _later_is_the_operators(self) -> Self:
        if self.revision is not None and self.origin != "trusted":
            raise ValueError("a floor of a later version is the trusted policy's")
        return self


class EffectiveRisk(Contract):
    """The decision the router acts on. Only policy code produces it."""

    decided_by: Literal["policy"]
    policy_version: PolicyVersion
    risk: RiskLevel
    complexity: Complexity
    requires_independent_review: bool
    requires_human_approval: bool


class RiskSubject(Contract):
    """What was assessed: the request, a plan, or the actual final diff."""

    kind: Literal["request", "plan", "diff"]
    digest: Digest


class RiskAssessment(VersionedContract):
    """Complexity and risk are independent; risk can only be raised by evidence.

    The effective risk is at least the highest of: every matched floor, the
    model's own claim, and ``high`` when the claim is missing or highly uncertain.
    """

    assessment_id: AssessmentId
    run_id: RunId
    subject: RiskSubject
    claim: ModelRiskClaim | None = None
    #: What the claim was given about, when that is another subject than this
    #: assessment's: a reassessment that asked no model keeps the claim it had,
    #: and says what it was a claim about.
    claim_subject: RiskSubject | None = None
    floors: tuple[PolicyFloor, ...] = ()
    effective: EffectiveRisk
    assessed_at: Timestamp

    @model_validator(mode="after")
    def _floors_of_the_policy(self) -> Self:
        # The name of the policy says which later version its floors can be from.
        restricting = restricting_part(self.effective.policy_version)
        if any(floor.revision not in (None, restricting) for floor in self.floors):
            raise ValueError(
                "a floor of a later version is of the version that restricts the policy"
            )
        return self

    @model_validator(mode="after")
    def _claim_of_its_subject(self) -> Self:
        if self.claim_subject is not None and (
            self.claim is None or self.claim_subject == self.subject
        ):
            raise ValueError("a claim names another subject only when it is not of this one")
        return self

    @model_validator(mode="after")
    def _never_lowered(self) -> Self:
        effective = risk_rank(self.effective.risk)
        for floor in self.floors:
            if effective < risk_rank(floor.min_risk):
                raise ValueError(f"effective risk is below policy floor '{floor.rule}'")
        if self.claim is not None and effective < risk_rank(self.claim.risk):
            raise ValueError("effective risk is below the model's own claim")
        unsure = self.claim is None or self.claim.uncertainty is Level.HIGH
        if unsure and effective < risk_rank(RiskLevel.HIGH):
            raise ValueError("a missing or highly uncertain classification is at least high")
        if effective >= risk_rank(RiskLevel.HIGH) and not (
            self.effective.requires_independent_review and self.effective.requires_human_approval
        ):
            raise ValueError("high and critical risk require independent review and a human")
        return self
