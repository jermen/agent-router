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
    VersionedContract,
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
    min_risk: RiskLevel
    reason: ShortText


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
    floors: tuple[PolicyFloor, ...] = ()
    effective: EffectiveRisk
    assessed_at: Timestamp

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
