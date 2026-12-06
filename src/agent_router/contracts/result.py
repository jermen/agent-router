"""The records of a run, the candidate the gate decides about, and the terminal result.

Three documents share the same records:

* ``Candidate`` is an execute run at the point where its patch has evidence and
  reviews and nothing has been decided yet. It is the input of the gate.
* ``GateDecision`` is what the gate returns for that candidate's revision.
* ``TaskResult`` is what a client receives when the run has ended: the records,
  the decision if one was made, and what happened outside the router.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from decimal import Decimal
from types import MappingProxyType
from typing import Annotated, Literal, Self

from pydantic import Field, StringConstraints, model_validator

from .base import (
    WRITING_ROLES,
    CheckKind,
    Contract,
    Cost,
    EvidenceId,
    Mode,
    PolicyVersion,
    Revision,
    Role,
    RunId,
    ShortText,
    Slug,
    Timestamp,
    Version,
    VersionedContract,
    restricting_part,
    unique,
)
from .evidence import ArtifactRef, GateEvidence, RevisionSubject
from .plan import ExecutionPlan
from .review import ReviewResult, left_open
from .risk import RiskAssessment
from .run import AgentRun, NormalizedError

BlockerCode = Literal[
    "missing_independent_review",
    "unresolved_findings",
    "missing_evidence",
    "failed_check",
    "stale_evidence",
    "destructive_change",
    "human_approval_required",
    "no_eligible_model",
    "budget_exhausted",
    "paid_fallback_consent",
    "policy_denied",
    "uncertain_external_action",
    "context_unavailable",
    "router_error",
    "no_change",
]

#: The only effects a run has outside the router.
ActionKey = Literal["push-run-branch", "open-merge-request"]

#: Run branches live under a reserved prefix, so a project can keep deployment
#: jobs and protected variables away from them.
RUN_BRANCH_PREFIX = "autoroute/"


def run_branch(run_id: str) -> str:
    """The one branch a run pushes. Run IDs are random, so it is unique per run."""
    return f"{RUN_BRANCH_PREFIX}{run_id}"


class Blocker(Contract):
    code: BlockerCode
    message: ShortText


class ExternalAction(Contract):
    """An external effect the run attempted, as the ledger knows it.

    A push is one action per head revision: pushing a corrected revision is a new
    action, not a repetition of the first. A run opens at most one merge request,
    for its run branch. ``uncertain`` means the external system could not say
    whether the action happened.
    """

    key: ActionKey
    revision: Revision | None = None
    state: Literal["confirmed", "absent", "uncertain"]

    @model_validator(mode="after")
    def _target(self) -> Self:
        if (self.key == "push-run-branch") != (self.revision is not None):
            raise ValueError("a push names the head it pushed; a merge request names none")
        return self


class Contributor(Contract):
    """A model that changed the final diff, including integration changes."""

    model: Slug
    manufacturer: Slug
    roles: tuple[Literal["implementer", "integrator"], ...] = Field(min_length=1)


class CandidatePatch(Contract):
    """The diff of a run and, once it was pushed, the run branch that holds it."""

    subject: RevisionSubject
    diff: ArtifactRef
    branch: (
        Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")] | None
    ) = None

    @model_validator(mode="after")
    def _diff_matches(self) -> Self:
        diff = self.diff
        if (
            diff.kind != "diff"
            or diff.digest != self.subject.diff_digest
            or diff.base_revision != self.subject.base_revision
            or diff.head_revision != self.subject.head_revision
        ):
            raise ValueError("the patch artifact is not the diff the result is about")
        if self.branch is not None and self.branch != run_branch(diff.run_id):
            raise ValueError("a run pushes only its own branch under the reserved prefix")
        return self


class PatchResult(CandidatePatch):
    merge_request_url: (
        Annotated[str, StringConstraints(pattern=r"^https://[^\s@]+$", max_length=500)] | None
    ) = None


#: What the gate is given about a run and takes from no model: the four documents
#: a run pins by version, and that they are of one project and hold the run's
#: repository.
GateInput = Literal[
    "registry", "trusted_policy", "project_policy", "project_config", "project", "repository"
]


def _not_pinned(document: str) -> Blocker:
    return Blocker(
        code="stale_evidence",
        message=f"the {document} at hand is not the version the run was pinned to",
    )


#: What the gate says of each input that was not the run's, in the order it
#: looks at them. One wording, for the gate that refuses and for whoever reads
#: the refusal: its record holds these blockers for the inputs it names and no
#: other.
FOREIGN_INPUT_BLOCKERS: Mapping[GateInput, Blocker] = MappingProxyType(
    {
        "registry": _not_pinned("registry"),
        "trusted_policy": _not_pinned("trusted policy"),
        "project_policy": _not_pinned("project policy"),
        "project_config": _not_pinned("project configuration"),
        "project": Blocker(
            code="policy_denied",
            message="the policy, the project configuration and the run do not belong together",
        ),
        "repository": Blocker(
            code="policy_denied",
            message="the run's repository is not part of the project configuration",
        ),
    }
)


def unproven_checks(required: Iterable[str], cited: Iterable[GateEvidence]) -> tuple[str, ...]:
    """The required checks the cited evidence does not show passed: with no result of the
    check, or with any result of it that is not a pass. An acceptance rests on none."""
    cited = tuple(cited)
    return tuple(
        check
        for check in required
        if not (results := [one.status for one in cited if one.check == check])
        or any(status != "passed" for status in results)
    )


class GateDecision(Contract):
    """Deterministic decision about one revision of one run's patch. Never a model's vote.

    Produced by ``agent_router.contracts.gate.decide`` from a ``Candidate`` and
    trusted inputs. It names the run it was made for, so it cannot be recorded for
    another, and the evidence it rests on, so the result that carries it can be
    checked against the same evidence and no other. ``required_checks`` is what the
    pinned project configuration required, not a statement the result makes about
    itself.
    """

    decided_by: Literal["policy"]
    policy_version: PolicyVersion
    #: The operator's registry when this was decided, where it was another than
    #: the run pinned. What it had taken from the run's models by then counted.
    registry_in_force: Version | None = None
    #: Models the run dispatched whose native login the machine did not have then.
    unbound: tuple[Slug, ...] = ()
    #: Inputs the gate was given that were not this run's. Such a decision is a
    #: refusal to decide: nothing of the candidate was looked at, and there are
    #: no inputs of the run from which it would come out again. It is the whole
    #: record of what happened, so it says exactly this and nothing beside it:
    #: the blocker of each input (``FOREIGN_INPUT_BLOCKERS``), under the run's
    #: accepted pair, which is the one name that is certainly the run's.
    foreign_inputs: tuple[GateInput, ...] = ()
    run_id: RunId
    subject: RevisionSubject
    decision: Literal["accepted", "blocked"]
    required_checks: tuple[Slug, ...]
    #: Evidence from the runners the project defines, for this revision.
    evidence: tuple[EvidenceId, ...] = ()
    blockers: tuple[Blocker, ...] = ()

    @model_validator(mode="after")
    def _decided(self) -> Self:
        if (self.decision == "accepted") != (not self.blockers):
            raise ValueError("a gate accepts when nothing blocks, and names what blocks otherwise")
        if not unique(self.evidence):
            raise ValueError("a gate decision cites a piece of evidence once")
        if not unique(self.unbound):
            raise ValueError("a gate decision names a model without its login once")
        if self.decision == "accepted" and self.unbound:
            raise ValueError("a gate does not accept work of a model whose login is not at hand")
        if self.foreign_inputs:
            self._refused_to_decide()
        elif set(self.blockers) & set(FOREIGN_INPUT_BLOCKERS.values()):
            # Without the name the refusal would read as an ordinary one, and
            # be made again on the run's own inputs as something else.
            raise ValueError(
                "a blocker for an input that was not the run's comes with the input's name"
            )
        return self

    def _refused_to_decide(self) -> None:
        listed = tuple(name for name in FOREIGN_INPUT_BLOCKERS if name in self.foreign_inputs)
        if self.foreign_inputs != listed:
            raise ValueError(
                "a gate decision names an input that was not the run's once, in the order "
                "the gate looks at them"
            )
        if (
            self.evidence
            or self.required_checks
            or self.unbound
            or self.registry_in_force is not None
            or self.blockers != tuple(FOREIGN_INPUT_BLOCKERS[name] for name in listed)
        ):
            raise ValueError(
                "a decision on inputs that were not the run's is a refusal that rests on "
                "nothing else"
            )
        if restricting_part(self.policy_version) is not None:
            raise ValueError(
                "a refusal for inputs that were not the run's carries the run's accepted pair "
                "and no restricting version"
            )


class ModelCost(Contract):
    model: Slug
    cost: Cost


class CostSummary(Contract):
    """Measured charges, estimates and unknowns are reported apart, never summed."""

    measured: Cost
    estimated: Cost
    by_model: tuple[ModelCost, ...] = ()
    unknown_usage_runs: int = Field(ge=0, default=0)

    @model_validator(mode="after")
    def _bases(self) -> Self:
        if self.measured.basis not in ("measured", "unknown"):
            raise ValueError("measured cost is a measured amount or explicitly unknown")
        if self.estimated.basis not in ("estimated", "unknown"):
            raise ValueError("estimated cost is an estimate or explicitly unknown")
        return self

    @classmethod
    def of(cls, agent_runs: Iterable[AgentRun]) -> Self:
        """What the recorded dispatches reported, each basis kept apart.

        ``measured`` is the sum of the amounts providers measured and ``estimated``
        the sum of the amounts that were only estimated. Neither is the full cost
        while ``unknown_usage_runs`` is above zero: a dispatch that reported no
        amount is counted, never priced at zero. A model's entry is ``subscription``
        when all of its runs were, otherwise what was measured for it, otherwise
        what was estimated.
        """
        costs: dict[str, list[Cost]] = {}
        for run in agent_runs:
            reported = run.usage.cost if run.usage is not None else Cost(basis="unknown")
            costs.setdefault(run.model.registry_id, []).append(reported)
        everything = [cost for entries in costs.values() for cost in entries]

        def total(entries: list[Cost], basis: Literal["measured", "estimated"]) -> Cost:
            amounts = [cost.usd for cost in entries if cost.basis == basis and cost.usd is not None]
            if not amounts:
                return Cost(basis="unknown")
            return Cost(basis=basis, usd=sum(amounts, Decimal(0)))

        def one(entries: list[Cost]) -> Cost:
            if all(cost.basis == "subscription" for cost in entries):
                return Cost(basis="subscription")
            measured = total(entries, "measured")
            return measured if measured.usd is not None else total(entries, "estimated")

        return cls(
            measured=total(everything, "measured"),
            estimated=total(everything, "estimated"),
            by_model=tuple(ModelCost(model=m, cost=one(c)) for m, c in sorted(costs.items())),
            unknown_usage_runs=sum(cost.basis == "unknown" for cost in everything),
        )


class _RunRecords(VersionedContract):
    """What a run recorded: dispatches, evidence and reviews, with the plan and risk."""

    run_id: RunId
    project: Slug
    mode: Mode
    risk: RiskAssessment | None = None
    plan: ExecutionPlan | None = None
    patch: CandidatePatch | None = None
    agent_runs: tuple[AgentRun, ...] = ()
    reviews: tuple[ReviewResult, ...] = ()
    evidence: tuple[GateEvidence, ...] = ()
    contributors: tuple[Contributor, ...] = ()

    # --- derived facts shared with the gate ---------------------------------------------------

    def writers(self) -> dict[str, str]:
        """Registry model -> manufacturer of every dispatch that changed the workspace."""
        return {
            run.model.registry_id: run.model.manufacturer
            for run in self.agent_runs
            if run.workspace.writable and run.state == "succeeded"
        }

    def reviewer_run(self, review: ReviewResult) -> AgentRun | None:
        """The dispatch a review claims to come from, when it really is that review's."""
        subject = review.subject
        for run in self.agent_runs:
            if run.agent_run_id != review.reviewer.agent_run_id:
                continue
            genuine = (
                run.role is Role.REVIEWER
                and run.state == "succeeded"
                and run.model.registry_id == review.reviewer.registry_id
                and run.model.manufacturer == review.reviewer.manufacturer
                and run.workspace.kind == "snapshot"
                and run.workspace.base_revision == subject.head_revision
            )
            return run if genuine else None
        return None

    def approvals(self, subject: RevisionSubject, cited: Iterable[str]) -> Iterator[ReviewResult]:
        """Every approving review that counts for this revision.

        It must come from a recorded read-only reviewer dispatch on that revision,
        be independent of every manufacturer that wrote, cover exactly those
        manufacturers, refer only to evidence of this revision, and have been
        given the infrastructure plan the decision rests on, when there is one.
        ``cited`` is the evidence the gate selected: a plan job of the same name
        from a runner the project did not choose is not a plan the reviewer owes.
        """
        manufacturers = set(self.writers().values())
        selected = set(cited)
        current = {e.evidence_id for e in self.evidence if e.subject == subject}
        plans = {
            e.evidence_id
            for e in self.evidence
            if e.subject == subject
            and e.kind is CheckKind.TERRAFORM_PLAN
            and e.evidence_id in selected
        }
        for review in self.reviews:
            given = set(review.inputs.evidence)
            if (
                review.opinion.verdict == "approve"
                and review.subject == subject
                and set(review.contributors) == manufacturers
                and review.independent
                and given <= current
                and plans <= given
                and self.reviewer_run(review) is not None
            ):
                yield review

    # --- validation -----------------------------------------------------------------------------

    @model_validator(mode="after")
    def _same_run(self) -> Self:
        nested: list[RunId] = [run.run_id for run in self.agent_runs]
        nested += [review.run_id for review in self.reviews]
        nested += [evidence.run_id for evidence in self.evidence]
        nested += [doc.run_id for doc in (self.risk, self.plan) if doc is not None]
        if self.patch is not None:
            nested.append(self.patch.diff.run_id)
        if any(run_id != self.run_id for run_id in nested):
            raise ValueError("a result cannot include another run's records")
        if self.plan is not None and self.plan.mode is not self.mode:
            raise ValueError("the plan was made for a different mode than the run")
        identifiers = (
            tuple(run.agent_run_id for run in self.agent_runs),
            tuple(evidence.evidence_id for evidence in self.evidence),
            tuple(review.review_id for review in self.reviews),
        )
        if not all(unique(group) for group in identifiers):
            raise ValueError("agent run, evidence and review ids must be unique within a run")
        if not unique(tuple((run.node, run.attempt) for run in self.agent_runs)):
            raise ValueError("the attempts of a node are numbered, each number once")
        return self


class Candidate(_RunRecords):
    """An execute run's patch with everything recorded about it, before any decision.

    This is what the gate is asked about. It has no verdict, no blockers and no
    merge request: those come after, and a document that carries one is not a
    candidate.
    """

    risk: RiskAssessment
    plan: ExecutionPlan
    patch: CandidatePatch

    @model_validator(mode="after")
    def _execute(self) -> Self:
        if self.mode is not Mode.EXECUTE:
            raise ValueError("only an execute run has a candidate patch")
        return self


class TaskResult(_RunRecords):
    """What ``task_result`` returns for a terminal run.

    The router returns a plan, or a patch/merge request with evidence. It never
    deploys: ``deployed`` is constant.

    Validation makes a result consistent with itself: an accepted patch has
    passing evidence and an independent approval for the same revision, recorded
    by dispatches the result contains. Whether those records are the ones the
    run's pinned configuration, policy and registry demand is decided by the gate
    (``agent_router.contracts.gate``) from trusted inputs this document cannot
    supply about itself.
    """

    patch: PatchResult | None = None
    status: Literal["completed", "blocked", "failed", "cancelled"]
    gate: GateDecision | None = None
    blockers: tuple[Blocker, ...] = ()
    error: NormalizedError | None = None
    external_actions: tuple[ExternalAction, ...] = ()
    cost: CostSummary
    deployed: Literal[False]
    finished_at: Timestamp

    def action(self, key: ActionKey, revision: str | None = None) -> str | None:
        return next(
            (a.state for a in self.external_actions if (a.key, a.revision) == (key, revision)),
            None,
        )

    def candidate(self) -> Candidate | None:
        """The records as they stood when the gate was asked, or ``None`` without a patch."""
        if self.mode is not Mode.EXECUTE or None in (self.patch, self.risk, self.plan):
            return None
        records = self.model_dump(mode="json", include=set(_RunRecords.model_fields))
        del records["patch"]["merge_request_url"]
        return Candidate.parse(records)

    @model_validator(mode="after")
    def _coherent(self) -> Self:
        if (self.status == "failed") != (self.error is not None):
            raise ValueError("a failed result carries its error, and only a failed result does")
        if self.status == "completed" and self.blockers:
            raise ValueError("a completed result has no blockers")
        if self.status == "blocked" and not self.blockers:
            raise ValueError("a blocked result names its blockers")
        # The reviews made before a cancellation stay in it: an audit, not an offer.
        if self.status == "cancelled" and (self.patch or self.plan or self.gate):
            raise ValueError("a cancelled run offers no plan, patch or gate decision")
        self._decision()
        self._actions()
        if self.mode is Mode.PLAN:
            self._plan_mode()
        elif self.status == "completed" and (
            self.patch is None or self.gate is None or self.gate.decision != "accepted"
        ):
            raise ValueError("a completed execute run returns a patch accepted by the gate")
        if self.gate is not None and self.gate.decision == "accepted":
            self._accepted(self.gate)
        return self

    def _decision(self) -> None:
        gate = self.gate
        if gate is None:
            return
        if gate.run_id != self.run_id:
            raise ValueError("a result cannot carry another run's gate decision")
        if self.plan is None or self.risk is None:
            raise ValueError("a gate decides about a candidate: a patch with its plan and risk")
        if self.patch is None or gate.subject != self.patch.subject:
            raise ValueError("a gate decision is about the patch the result returns")
        known = {e.evidence_id for e in self.evidence if e.subject == gate.subject}
        if not set(gate.evidence) <= known:
            raise ValueError("a gate decision cites evidence of the result, for its revision")
        if not set(gate.blockers) <= set(self.blockers):
            raise ValueError("a result names every blocker of its gate decision")
        if not set(gate.unbound) <= {run.model.registry_id for run in self.agent_runs}:
            raise ValueError("a gate decision names a missing login of a model the run dispatched")

    def _actions(self) -> None:
        if not unique(tuple((a.key, a.revision) for a in self.external_actions)):
            raise ValueError("an external action is reported once")
        if "uncertain" in {action.state for action in self.external_actions} and not (
            self.status == "blocked"
            and any(blocker.code == "uncertain_external_action" for blocker in self.blockers)
        ):
            raise ValueError("an external action with an unknown outcome blocks the run")
        patch = self.patch
        # Pushes are reported in the order they happened and only fast-forward, so
        # the run branch holds the head of the last confirmed one.
        confirmed = [
            action.revision
            for action in self.external_actions
            if action.key == "push-run-branch" and action.state == "confirmed"
        ]
        pushed = bool(patch and confirmed and confirmed[-1] == patch.subject.head_revision)
        if patch is not None and (patch.branch is not None) != pushed:
            raise ValueError("a result returns the run branch when it holds the returned head")
        if patch is None or patch.merge_request_url is None:
            return
        if self.action("open-merge-request") != "confirmed" or not pushed:
            raise ValueError("a returned merge request is a confirmed external action of the run")
        if self.gate is None or self.gate.decision != "accepted":
            raise ValueError("a merge request is opened only for a patch the gate accepted")

    def _plan_mode(self) -> None:
        if self.patch is not None or self.gate is not None or self.contributors or self.reviews:
            raise ValueError("a plan run returns no patch, review or gate decision")
        if any(run.workspace.writable or run.role in WRITING_ROLES for run in self.agent_runs):
            raise ValueError("a plan run never dispatches a writing worker")
        if self.external_actions:
            raise ValueError("a plan run has no external actions")
        if self.status != "completed":
            return
        if self.plan is None or self.risk is None:
            raise ValueError("a completed plan run returns its plan and risk assessment")
        if any(node.routing is None for node in self.plan.nodes):
            raise ValueError(
                "a completed plan says for every node which model would run it, or why none can"
            )

    def _accepted(self, gate: GateDecision) -> None:
        patch, risk = self.patch, self.risk
        if patch is None or risk is None:
            raise ValueError("an accepted gate needs the patch and its risk assessment")
        subject = patch.subject
        if risk.subject.kind != "diff" or risk.subject.digest != subject.diff_digest:
            raise ValueError("risk must be reassessed on the final diff before acceptance")
        if risk.effective.policy_version != gate.policy_version:
            # A blocked decision may say that the risk is of another policy. An
            # accepted one never rests on such an assessment.
            raise ValueError("an accepted patch was assessed under the policy that accepted it")
        writers = self.writers()
        if not writers or writers != {c.model: c.manufacturer for c in self.contributors}:
            raise ValueError(
                "contributors are exactly the models whose writable runs succeeded, once each"
            )
        current = [e for e in self.evidence if e.subject == subject]
        # The evidence the decision rests on, and no other: a result of the same
        # name from a runner the project did not choose neither helps nor hurts.
        cited = [e for e in current if e.evidence_id in gate.evidence]
        for check in unproven_checks(gate.required_checks, cited):
            raise ValueError(f"required check '{check}' has no passing evidence for this diff")
        if any(e.kind is CheckKind.TERRAFORM_PLAN and e.destructive_changes for e in current):
            raise ValueError("a destructive infrastructure plan is not accepted automatically")
        if risk.effective.requires_independent_review and not any(
            self.approvals(subject, gate.evidence)
        ):
            raise ValueError(
                "no approving review of this diff by a recorded reviewer independent of all "
                "contributors"
            )
        if any(r.subject == subject and r.opinion.unresolved_blockers for r in self.reviews):
            raise ValueError("an unresolved blocker finding for this diff blocks acceptance")
        if any(
            r.subject == subject and r.opinion.verdict == "request_changes" for r in self.reviews
        ):
            raise ValueError("a review of this diff that asks for changes blocks acceptance")
        if left_open(
            self.reviews,
            {run.agent_run_id: (run.node, run.attempt) for run in self.agent_runs},
            subject,
        ):
            raise ValueError(
                "an approval of this diff leaves a blocker of its review's earlier request open"
            )
