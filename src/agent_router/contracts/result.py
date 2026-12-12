"""The records of a run, the candidate the gate decides about, and the terminal result.

Three documents share the same records:

* ``Candidate`` is an execute run at the point where its patch has evidence and
  reviews and nothing has been decided yet. It is the input of the gate.
* ``GateDecision`` is what the gate returns for that candidate's revision.
* ``TaskResult`` is what a client receives when the run has ended: the records,
  the decision if one was made, what became of the patch in the caller's working
  tree (``Delivery``), the text the run answers with (``Answer``), and what
  happened outside the router.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator, Mapping
from decimal import Decimal
from types import MappingProxyType
from typing import Annotated, Any, ClassVar, Literal, Self

from pydantic import Field, StringConstraints, ValidationInfo, model_validator

from .base import (
    WRITING_ROLES,
    AgentRunId,
    CheckKind,
    Contract,
    Cost,
    Digest,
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
    is_canonical_path,
    is_repository_path,
    restricting_part,
    text_digest,
    unique,
)
from .evidence import ArtifactRef, GateEvidence, RevisionSubject
from .plan import ExecutionPlan, covered, owed, part_reviews, parts, split, unowed
from .review import ReviewResult, left_open
from .risk import RiskAssessment
from .run import PLANNER_TRIES, REPLAN, ROUTER_NODES, AgentRun, NormalizedError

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
    "delivery_conflict",
    "delivery_failed",
]

#: The validation context of a result the ledger kept (``TaskResult.recorded``).
RECORDED = "recorded"

#: The only effects a run has outside the router. ``write-working-tree`` is the delivery of an
#: accepted patch into the caller's working tree (ADR 0023): once begun, a cancellation no
#: longer takes effect, and the run ends with what became of it.
ActionKey = Literal["push-run-branch", "open-merge-request", "write-working-tree"]

#: Run branches live under a reserved prefix, so a project can keep deployment
#: jobs and protected variables away from them.
RUN_BRANCH_PREFIX = "autoroute/"


def run_branch(run_id: str) -> str:
    """The one branch a run pushes. Run IDs are random, so it is unique per run."""
    return f"{RUN_BRANCH_PREFIX}{run_id}"


class Blocker(Contract):
    code: BlockerCode
    message: ShortText


#: Why the router did not take a model's answer (ADR 0029). The router's own codes: what the
#: answer said is not recorded, a node's name or a capability's least of all.
RejectionReason = Literal[
    # No plan in the contract: not JSON, not valid for the schema, or not a graph of nodes.
    "not_a_plan",
    # A node asks for a capability the policy does not give its role.
    "capability_not_given",
    # Files changed in more than one step in a directory in no repository (ADR 0024).
    "split_outside_a_repository",
    # More nodes, with the reviews the router adds, than the budget allows dispatches.
    "more_nodes_than_the_budget",
    # More dispatches than the run has left.
    "more_dispatches_than_left",
    # One attempt of every node costs more than the run may spend.
    "over_the_ceiling",
    # More nodes, a wider fan-out or a deeper graph than the policy's limits for a plan.
    "over_the_plan_limits",
    # The plan's own risk did not settle.
    "risk_unsettled",
]


class RejectedAnswer(Contract):
    """An answer of one of the run's dispatches that the router did not take, and why, in its
    own codes and counts (ADR 0029). Nothing of what the answer said: a planner's node IDs,
    titles and capability names are its own words."""

    agent_run_id: AgentRunId
    role: Role
    model: Slug
    reason: RejectionReason
    #: How many nodes the answer proposed; 0 when it is no plan.
    nodes: int = Field(ge=0, le=64)
    #: How many of them the reason is about; 0 when it is about the answer as a whole.
    at_fault: int = Field(ge=0, le=64)
    #: How many capabilities its nodes ask for that the policy does not give their roles.
    capabilities: int = Field(ge=0, default=0)
    #: When the router turned it down; the usage log's event of it may be written later.
    decided_at: Timestamp | None = None

    #: Added after rejections were first kept (TCD-107): one kept without it keeps its digest.
    added_fields: ClassVar[frozenset[str]] = frozenset({"decided_at"})

    @model_validator(mode="after")
    def _counted(self) -> Self:
        counted(self.reason, self.nodes, self.at_fault, self.capabilities)
        return self


def counted(reason: RejectionReason, nodes: int, at_fault: int, capabilities: int) -> None:
    """Raises ``ValueError`` unless the counts of a rejection are those its reason has."""
    if at_fault > nodes:
        raise ValueError("no more nodes are at fault than the answer proposed")
    given = reason == "capability_not_given"
    if given != (at_fault > 0) or given != (capabilities > 0):
        raise ValueError(
            "nodes and capabilities are counted for a capability not given, and only then"
        )
    if (reason == "not_a_plan") != (nodes == 0):
        # Any other reason is of a plan in the contract, which has a node at least.
        raise ValueError("an answer that is no plan has no nodes, and any other has some")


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
    #: Where the caller can read the patch: a file the router wrote with the diff's bytes,
    #: which ``git apply --3way`` takes in the caller's checkout.
    file: str | None = None

    added_fields: ClassVar[frozenset[str]] = frozenset({"file"})

    @model_validator(mode="after")
    def _file(self) -> Self:
        if self.file is not None and not is_canonical_path(self.file):
            raise ValueError("a patch file is named by its canonical absolute path")
        return self


#: The most text a run returns as its answer, in characters.
MAX_ANSWER = 64_000


class Answer(Contract):
    """The text a run returns to the session as its answer.

    It is what the plan's last read-only steps reported (the steps no other
    step depends on, a review the gate demands excepted), each made safe and
    bounded as every report is, in the plan's order. Like every model's output
    it is a claim; the router vouches only for the steps it comes from and that
    it is their reports as it kept them.
    """

    text: Annotated[str, StringConstraints(min_length=1, max_length=MAX_ANSWER)]
    digest: Digest
    nodes: tuple[Slug, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _bound(self) -> Self:
        if self.digest != text_digest(self.text):
            raise ValueError("an answer's digest is the digest of its text")
        if not unique(self.nodes):
            raise ValueError("an answer names each step it comes from once")
        return self


class Delivery(Contract):
    """What became of an accepted patch in the caller's working tree.

    The router writes the patch as plain files, as the session would have: the
    checkout's index, ``HEAD``, refs and branches are not touched, and nothing
    is committed. Each path the patch changes is compared with the file as it
    is in the tree when it is written.

    * ``applied``: every path of the patch (``paths``) is now as the patch
      leaves it. ``merged`` are those the tree had changed itself since the
      run's base, merged three ways with the patch.
    * ``conflicted``: a change of the tree's own does not merge with the
      patch's (``conflicts``); nothing was written.
    * ``failed``: the tree could not be written as a whole (it is not the
      directory the run was accepted for, a file changed while it was written,
      a write failed). What was written was put back; ``paths`` names what
      could not be, and what a restart could not look at.

    ``left`` names every file of the router's own still in the tree beside the
    paths (``.<name>.autoroute-<token>-<n>``): a new version not swapped in, or
    the tree's former version of a file, kept where it could not be put back or
    removed. The person removes them, or takes what they hold.

    ``unverified`` names, after a restart, the names the router chose for its
    files where something is that it cannot tell for its own: a file holding
    none of its versions (the person's own, or one of the router's not
    written whole or changed since), one that cannot be read, or, where the
    tree was not looked at, every such name. They are not the router's to
    remove: the person looks at them. None is evidence of a write.
    """

    subject: RevisionSubject
    #: The checkout's root, as the run was accepted for it.
    directory: str
    state: Literal["applied", "conflicted", "failed"]
    paths: tuple[str, ...] = ()
    merged: tuple[str, ...] = ()
    conflicts: tuple[str, ...] = ()
    left: tuple[str, ...] = ()
    unverified: tuple[str, ...] = ()
    explanation: ShortText

    @model_validator(mode="after")
    def _sound(self) -> Self:
        if not is_canonical_path(self.directory):
            raise ValueError("a working tree is named by its canonical absolute path")
        named = (self.paths, self.merged, self.conflicts, self.left, self.unverified)
        if not all(unique(group) and all(map(is_repository_path, group)) for group in named):
            raise ValueError("a delivery names repository paths, each once")
        if not set(self.merged) <= set(self.paths):
            raise ValueError("a path merged is a path written")
        if self.state == "applied" and (not self.paths or self.conflicts):
            raise ValueError("an applied patch names every path it wrote, and no conflict")
        if self.state == "conflicted" and (
            not self.conflicts or self.paths or self.left or self.unverified
        ):
            raise ValueError("a conflicted delivery names its conflicts and wrote nothing")
        if self.state == "failed" and (self.conflicts or self.merged):
            raise ValueError("a failed delivery names only what it could not put back")
        return self


#: The blocker each delivery that did not apply ends the run with.
DELIVERY_BLOCKERS: Mapping[str, BlockerCode] = MappingProxyType(
    {"conflicted": "delivery_conflict", "failed": "delivery_failed"}
)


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
    #: The plan of readers the run carried out before ``plan`` was made, whose reports its
    #: planner was shown (ADR 0025). Only when ``plan`` was made after it and ran.
    investigation: ExecutionPlan | None = None
    patch: CandidatePatch | None = None
    agent_runs: tuple[AgentRun, ...] = ()
    reviews: tuple[ReviewResult, ...] = ()
    evidence: tuple[GateEvidence, ...] = ()
    contributors: tuple[Contributor, ...] = ()

    # Unset, it is left out of the digest: a record made before ADR 0025 keeps its digest.
    added_fields: ClassVar[frozenset[str]] = frozenset({"investigation"})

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

    def approvals(
        self, subject: RevisionSubject, cited: Iterable[str], *, of_all: bool = True
    ) -> Iterator[ReviewResult]:
        """Every approving review that counts for this revision.

        It must come from a recorded read-only reviewer dispatch on that revision,
        be independent of every manufacturer that wrote, cover exactly those
        manufacturers, refer only to evidence of this revision, and have been
        given the infrastructure plan the decision rests on, when there is one.
        ``cited`` is the evidence the gate selected: a plan job of the same name
        from a runner the project did not choose is not a plan the reviewer owes.
        Of a split plan (``of_all``), it must be of a node after every writer: a
        review of one part that read the same revision judged only that part;
        and of that node's last dispatch, in the order of its attempts: an
        approval its next reading did not give again does not stand (ADR 0022).
        """
        whole = (
            frozenset(parts(self.plan.nodes))
            if of_all and self.plan is not None and self.is_split()
            else None
        )
        nodes = {} if self.plan is None else covered(self.plan.nodes)
        latest = self._latest()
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
                and (run := self.reviewer_run(review)) is not None
                and (
                    whole is None or (nodes.get(run.node) == whole and run == latest.get(run.node))
                )
            ):
                yield review

    def _latest(self) -> dict[str, AgentRun]:
        """Each node's last dispatch, in the order of its attempts."""
        latest: dict[str, AgentRun] = {}
        for run in self.agent_runs:
            if run.node not in latest or run.attempt > latest[run.node].attempt:
                latest[run.node] = run
        return latest

    def is_split(self) -> bool:
        """Whether the run's plan split its task among several writers (ADR 0022)."""
        return self.plan is not None and split(self.plan.nodes)

    def unreviewed_work(self) -> tuple[frozenset[str], ...]:
        """The work a split plan owes a review of and has no review node for (ADR 0022).

        Each as the set of writers a review of it would read
        (``contracts.plan.unowed``); empty for a plan that is not split.
        """
        if self.plan is None or not split(self.plan.nodes):
            return ()
        return unowed(self.plan.nodes, False, covered(self.plan.nodes))

    def part_approvals(self) -> dict[str, ReviewResult | None]:
        """For each review of one part's work a split plan owes, the approval that counts.

        By node (``contracts.plan.part_reviews``): the opinion of the node's last
        recorded review, in the order of its attempts, when it approves, from a
        recorded read-only reviewer dispatch of that node, names among its
        contributors every manufacturer whose dispatches wrote that part's work
        and is independent of all it names, refers only to evidence of the
        revision it read, and settles every blocker the node asked to change
        before (``left_open``). ``None``: none counts. The last recorded review
        is the one of the node's last dispatch: when that dispatch gave none, an
        earlier approval does not stand for it. A review of a part reads the
        revision its part left on the run branch, which may hold the work of
        another writer that ended before: it may name more. A review of an
        earlier revision than its part's last work is read again by the schedule
        (ADR 0018); its last opinion is what is asked.
        """
        if self.plan is None:
            return {}
        at = {run.agent_run_id: (run.node, run.attempt) for run in self.agent_runs}
        latest = self._latest()
        found: dict[str, ReviewResult | None] = {}
        for node, work in part_reviews(self.plan.nodes).items():
            wrote = {
                run.model.manufacturer
                for run in self.agent_runs
                if run.node in work and run.workspace.writable and run.state == "succeeded"
            }
            mine = sorted(
                (
                    review
                    for review in self.reviews
                    if at.get(review.reviewer.agent_run_id, ("", 0))[0] == node
                ),
                key=lambda review: at[review.reviewer.agent_run_id][1],
            )
            dispatch = latest.get(node)
            last = next(
                (
                    review
                    for review in reversed(mine)
                    if dispatch is not None
                    and review.reviewer.agent_run_id == dispatch.agent_run_id
                ),
                None,
            )
            found[node] = (
                last
                if last is not None
                and last.opinion.verdict == "approve"
                and wrote <= set(last.contributors)
                and last.independent
                and self.reviewer_run(last) is not None
                and set(last.inputs.evidence)
                <= {e.evidence_id for e in self.evidence if e.subject == last.subject}
                and not left_open(mine, at, last.subject)
                else None
            )
        return found

    def roles(self) -> dict[str, Role]:
        """The role of every node a dispatch of the run may be an attempt of: the plan's, the
        investigation's (ADR 0025) and the router's own."""
        planned = [
            node for doc in (self.plan, self.investigation) if doc is not None for node in doc.nodes
        ]
        roles = {node.id: Role(node.role) for node in planned} | ROUTER_NODES
        # A plan made before ADR 0025 may have a node named as the planner asked again.
        roles.setdefault(REPLAN, Role.PLANNER)
        return roles

    # --- validation -----------------------------------------------------------------------------

    def _investigated(self, investigation: ExecutionPlan) -> None:
        """A plan made after an investigation of readers (ADR 0025): of an execute run, the
        investigation without a writer and the plan with one, no node of one named as a node of
        the other."""
        if self.mode is not Mode.EXECUTE or investigation.mode is not Mode.EXECUTE:
            raise ValueError("only an execute run carries out an investigation before its plan")
        if self.plan is None:
            raise ValueError("an investigation is recorded with the plan made after it")
        if any(Role(node.role) in WRITING_ROLES for node in investigation.nodes):
            raise ValueError("an investigation is of readers: none of its nodes writes")
        if not any(Role(node.role) in WRITING_ROLES for node in self.plan.nodes):
            raise ValueError(
                "a plan made after an investigation is recorded with it only when it writes"
            )
        if {node.id for node in investigation.nodes} & {node.id for node in self.plan.nodes}:
            raise ValueError("a node of the investigation and a node of the plan share an id")

    def _asked(self, node: str) -> list[AgentRun]:
        """The planner dispatches of the router's node ``node``, in the order of their attempts."""
        return sorted(
            (run for run in self.agent_runs if run.node == node and run.role is Role.PLANNER),
            key=lambda run: run.attempt,
        )

    def _turned(self) -> frozenset[str]:
        """The dispatches whose answers the router did not take (``TaskResult.rejected``)."""
        return frozenset()

    def _planners(self) -> None:
        """Each planning stage of the run, ``plan`` and (ADR 0025) ``replan``: at most
        ``PLANNER_TRIES`` dispatches, each after the first a fallback of the one before on
        another model, every one that ran ended before any dispatch of the work it planned began,
        and the stage's plan comes from its last dispatch, which succeeded and says when."""
        again = bool(self._asked(REPLAN))
        stages: list[tuple[str, ExecutionPlan | None, set[str]]]
        if self.investigation is not None:
            assert self.plan is not None
            stages = [
                ("plan", self.investigation, {n.id for n in self.investigation.nodes} | {REPLAN}),
                (REPLAN, self.plan, {n.id for n in self.plan.nodes} | {"reassess"}),
            ]
        else:
            planned = {n.id for n in self.plan.nodes} if self.plan is not None else set()
            stages = [("plan", self.plan, planned | {REPLAN, "reassess"})]
            if again:
                stages.append((REPLAN, None, {"reassess"}))
        for node, made, work in stages:
            asked = self._asked(node)
            if len(asked) > PLANNER_TRIES:
                raise ValueError(f"a planning stage asks at most {PLANNER_TRIES} planners")
            for before, after in zip(asked, asked[1:], strict=False):
                if (
                    after.fallback_of != before.agent_run_id
                    or after.model.registry_id == before.model.registry_id
                ):
                    raise ValueError(
                        f"each later dispatch of '{node}' is a fallback of the one before it, "
                        "on another model"
                    )
            for one in asked:
                if one.state == "succeeded" and (one.started_at is None or one.finished_at is None):
                    raise ValueError(f"a dispatch of '{node}' that succeeded says when it ran")
                if one.started_at is None and one.state == "cancelled":
                    continue  # never launched: nothing of it was used
                ended = one.finished_at or one.started_at
                if ended is None:
                    continue
                for run in self.agent_runs:
                    began = run.started_at or run.finished_at
                    if (
                        run.node in work
                        and run.node != node
                        and began is not None
                        and began < ended
                    ):
                        raise ValueError(
                            f"a dispatch of '{node}' ends before the work of the plan it made "
                            "begins"
                        )
            if made is None or not (asked or again):
                # The direct path's plan, or one recorded before the router's own steps were:
                # no planner made it.
                continue
            last = asked[-1] if asked else None
            if (
                last is None
                or made.origin.source != "model"
                or last.state != "succeeded"
                or last.model.registry_id != made.origin.model
            ):
                raise ValueError(
                    f"a plan comes from the last dispatch of '{node}', which succeeded"
                )
            if last.agent_run_id in self._turned():
                # An earlier one may have been turned down; the one whose plan was taken was not.
                raise ValueError(
                    f"the dispatch of '{node}' whose plan was taken is not turned down"
                )

    def _replanned(self) -> None:
        """The planner asked again (ADR 0025): only in an execute run, after a plan of readers
        whose nodes each ended with a dispatch that succeeded, all their dispatches ended. Its
        order with the work of the plan it made, and which plan is whose, is ``_planners``'."""
        asked = self._asked(REPLAN)
        if not asked:
            if self.investigation is not None:
                raise ValueError("an investigation is recorded only when a planner was asked again")
            return
        if self.mode is not Mode.EXECUTE:
            raise ValueError("only an execute run asks a planner again")
        if self.plan is None:
            return
        readers = self.investigation or self.plan
        named = {node.id for doc in (self.plan, self.investigation) if doc for node in doc.nodes}
        if REPLAN in named:
            raise ValueError(f"a run that asked a planner again has no plan node '{REPLAN}'")
        if any(Role(node.role) in WRITING_ROLES for node in readers.nodes):
            raise ValueError("a planner is asked again only after a plan of readers")
        # The plan of readers was carried out: each node's last dispatch succeeded in its role.
        for reader in readers.nodes:
            tried = sorted(
                (run for run in self.agent_runs if run.node == reader.id),
                key=lambda run: run.attempt,
            )
            last = tried[-1] if tried else None
            if last is None or last.state != "succeeded" or last.role is not Role(reader.role):
                raise ValueError(
                    "a node of the plan of readers has no last dispatch that succeeded in its role"
                )
        read = {node.id for node in readers.nodes}
        for again in asked:
            began = again.started_at or again.finished_at
            if began is None:
                continue
            for run in self.agent_runs:
                if (
                    run.node in read
                    and run.started_at is not None
                    and (run.finished_at is None or run.finished_at > began)
                ):
                    raise ValueError("a planner is asked again only once the plan of readers ended")

    @model_validator(mode="after")
    def _same_run(self) -> Self:
        nested: list[RunId] = [run.run_id for run in self.agent_runs]
        nested += [review.run_id for review in self.reviews]
        nested += [evidence.run_id for evidence in self.evidence]
        nested += [
            doc.run_id for doc in (self.risk, self.plan, self.investigation) if doc is not None
        ]
        if self.patch is not None:
            nested.append(self.patch.diff.run_id)
        if any(run_id != self.run_id for run_id in nested):
            raise ValueError("a result cannot include another run's records")
        if self.plan is not None and self.plan.mode is not self.mode:
            raise ValueError("the plan was made for a different mode than the run")
        if self.investigation is not None:
            self._investigated(self.investigation)
        self._replanned()
        self._planners()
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

    The router returns a plan; or a patch with evidence, written into the
    caller's working tree once the gate accepted it (``delivery``); or text, the
    run's answer (``answer``); or a patch and an answer. It never deploys:
    ``deployed`` is constant.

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
    #: What became of the accepted patch in the caller's working tree.
    delivery: Delivery | None = None
    #: The text the run answers with.
    answer: Answer | None = None
    blockers: tuple[Blocker, ...] = ()
    error: NormalizedError | None = None
    #: Each answer the router did not take, and why (ADR 0029).
    rejected: tuple[RejectedAnswer, ...] = ()

    added_fields: ClassVar[frozenset[str]] = frozenset(
        {"delivery", "answer", "investigation", "rejected"}
    )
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
        del records["patch"]["file"]
        return Candidate.parse(records)

    @classmethod
    def recorded(cls, document: Any) -> Self:
        """A result the ledger kept, read by the rules it was decided under.

        It was checked whole when it was kept. A split plan's reviews of its
        parts (ADR 0022) are asked of a decision when it is made: a result an
        earlier version kept without them is read as it was decided, not
        refused. Everything else is checked as ``parse`` checks it.
        """
        text = document if isinstance(document, str | bytes) else json.dumps(document, default=str)
        return cls.model_validate_json(text, context={RECORDED: True})

    @model_validator(mode="after")
    def _coherent(self, info: ValidationInfo) -> Self:
        if (self.status == "failed") != (self.error is not None):
            raise ValueError("a failed result carries its error, and only a failed result does")
        if self.status == "completed" and self.blockers:
            raise ValueError("a completed result has no blockers")
        if self.status == "blocked" and not self.blockers:
            raise ValueError("a blocked result names its blockers")
        # The reviews made before a cancellation stay in it: an audit, not an offer.
        if self.status == "cancelled" and (self.patch or self.plan or self.gate):
            raise ValueError("a cancelled run offers no plan, patch or gate decision")
        if self.answer is not None and self.status not in ("completed", "blocked"):
            raise ValueError("only a run that completed or is blocked answers")
        recorded = isinstance(info.context, dict) and bool(info.context.get(RECORDED))
        self._turned_down()
        self._decision()
        self._actions()
        self._delivered()
        self._answered(recorded=recorded)
        if self.mode is Mode.PLAN:
            self._plan_mode()
        elif self.status == "completed" and self.patch is None:
            if self.gate is not None or self.answer is None:
                raise ValueError(
                    "a completed execute run returns a patch accepted by the gate, or an answer"
                )
            if self.is_split() and not recorded:
                self._reviewed_without_patch()
        elif self.status == "completed" and (self.gate is None or self.gate.decision != "accepted"):
            raise ValueError("a completed execute run returns a patch accepted by the gate")
        if self.gate is not None and self.gate.decision == "accepted":
            self._accepted(self.gate, recorded=recorded)
        return self

    def _reviewed_without_patch(self) -> None:
        """A split run that completed with an answer and no patch had each piece of work its
        plan owes a review of approved, by the last dispatch of a review of exactly that work,
        as the schedule asked before it ended (ADR 0022). No gate decided, so the result says
        it: the reviews are on record whether the writers changed anything or not."""
        assert self.plan is not None
        latest = self._latest()
        approving = {
            review.reviewer.agent_run_id
            for review in self.reviews
            if review.opinion.verdict == "approve"
        }
        scope = covered(self.plan.nodes)
        for work in owed(self.plan.nodes, False):
            if not any(
                (run := latest.get(node)) is not None and run.agent_run_id in approving
                for node, of in scope.items()
                if of == work
            ):
                raise ValueError(
                    "a split run completed without the approval, by its last dispatch, of a "
                    "review of work its plan owes one of"
                )

    def _delivered(self) -> None:
        """A delivery is of the accepted patch, and one that did not apply blocks the run."""
        delivery = self.delivery
        codes = {blocker.code for blocker in self.blockers}
        said = {code for code in DELIVERY_BLOCKERS.values() if code in codes}
        wrote = self.action("write-working-tree")
        if delivery is None:
            if said:
                raise ValueError("a run blocked by its delivery says what became of it")
            # Only a result that returns no work, the ledger's own end of a run (interrupted,
            # or of an unknown outcome), may name the write without what became of it.
            returns_work = self.patch is not None or self.answer is not None
            if wrote is not None and (returns_work or self.status not in ("failed", "blocked")):
                raise ValueError("a write into the working tree is reported with its delivery")
            return
        if self.patch is None or delivery.subject != self.patch.subject:
            raise ValueError("a delivery is of the patch the result returns")
        if self.gate is None or self.gate.decision != "accepted":
            raise ValueError("only a patch the gate accepted reaches the working tree")
        # Writing the tree is an external action of the run: an applied patch is in the tree,
        # a conflicted one wrote nothing, a failed one left something exactly when it names
        # it, and what it left may not be known.
        if wrote is None:
            raise ValueError("a delivery is an external action of the run")
        if delivery.state == "failed":
            expected = "confirmed" if delivery.paths or delivery.left else "absent"
        else:
            expected = {"applied": "confirmed", "conflicted": "absent"}[delivery.state]
        if wrote not in (expected, "uncertain") or (
            wrote == "uncertain" and delivery.state != "failed"
        ):
            raise ValueError("a delivery is the outcome of the run's write into the working tree")
        if delivery.state == "applied":
            if said:
                raise ValueError("an applied patch is not blocked by its delivery")
            return
        if self.status != "blocked" or said != {DELIVERY_BLOCKERS[delivery.state]}:
            raise ValueError("a patch that was not applied blocks the run, as its delivery says")

    def _answered(self, *, recorded: bool = False) -> None:
        """An answer comes from read-only steps of the plan, each of which succeeded. A review
        of a writer's work is a record of a review, never the answer, whether its opinion is
        on record or not: the plan says which it is (ADR 0022). ``recorded``: a result the
        ledger kept, read by the rules it was decided under."""
        answer = self.answer
        if answer is None:
            return
        if self.mode is not Mode.EXECUTE or self.plan is None:
            raise ValueError("an answer is the work of an execute run's plan")
        needed = {dependency for node in self.plan.nodes for dependency in node.depends_on}
        reviewers = {review.reviewer.agent_run_id for review in self.reviews}
        reviewed = {run.node for run in self.agent_runs if run.agent_run_id in reviewers}
        # The last read-only steps: no step depends on them, and none is a review the gate
        # counted, whose record is the review and not text.
        scope = {} if recorded else covered(self.plan.nodes)
        sources = [
            node.id
            for node in self.plan.nodes
            if Role(node.role) not in WRITING_ROLES
            and node.id not in needed
            and node.id not in reviewed
            and not scope.get(node.id)
        ]
        reported = {
            run.node
            for run in self.agent_runs
            if run.state == "succeeded" and not run.workspace.writable
        }
        if not set(answer.nodes) <= set(sources) & reported:
            raise ValueError("an answer comes from read-only steps of the plan that succeeded")
        if list(answer.nodes) != [node for node in sources if node in answer.nodes]:
            raise ValueError("an answer's steps are in the plan's order")

    def _turned(self) -> frozenset[str]:
        return frozenset(one.agent_run_id for one in self.rejected)

    def _turned_down(self) -> None:
        """Each answer turned down is of a dispatch of this run that succeeded, on the model and
        in the role it names, and is turned down once. A run that completed with what its
        readers found, its planner asked again having changed nothing (ADR 0025), took that
        planner's answer: the last dispatch of ``replan`` is not one turned down."""
        runs = {one.agent_run_id: one for one in self.agent_runs}
        if not unique(tuple(one.agent_run_id for one in self.rejected)):
            raise ValueError("an answer is turned down once")
        replans = self._asked(REPLAN)
        if (
            self.status == "completed"
            and self.investigation is None
            and replans
            and replans[-1].agent_run_id in self._turned()
        ):
            raise ValueError(
                f"the dispatch of '{REPLAN}' whose answer was taken is not turned down"
            )
        for one in self.rejected:
            answered = runs.get(one.agent_run_id)
            if (
                answered is None
                or answered.state != "succeeded"
                or answered.role is not one.role
                or answered.model.registry_id != one.model
            ):
                raise ValueError(
                    "an answer turned down is of a dispatch of the run that succeeded, on its "
                    "model and in its role"
                )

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

    def _accepted(self, gate: GateDecision, *, recorded: bool = False) -> None:
        """What an accepted patch is. ``recorded``: one the ledger kept (``recorded``)."""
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
        # A split plan owes its reviews whatever the risk (ADR 0022): of a decision made, not of
        # one an earlier version kept.
        owes = self.is_split() and not recorded
        approved = list(self.approvals(subject, gate.evidence, of_all=owes))
        if (risk.effective.requires_independent_review or owes) and not approved:
            raise ValueError(
                "no approving review of this diff by a recorded reviewer independent of all "
                "contributors"
            )
        if owes and self.unreviewed_work():
            raise ValueError("a split plan lacks a review of work it owes one of")
        counted = self.part_approvals() if owes else {}
        if any(review is None for review in counted.values()):
            raise ValueError("a split plan's review of one part's work has no approval that counts")
        for review in counted.values():
            # The checks a reviewer starts with are named by the decision: each part's review
            # was shown a result of every one of them, of the revision it read.
            shown = {
                e.check
                for e in self.evidence
                if review is not None
                and e.evidence_id in review.inputs.evidence
                and e.subject == review.subject
            }
            if set(gate.required_checks) - shown:
                raise ValueError(
                    "a split plan's review of one part's work was not given evidence of every "
                    "required check of the revision it read"
                )
        given = {frozenset(review.inputs.requirements) for review in counted.values() if review}
        if given and (
            len(given) > 1
            or not any(frozenset(review.inputs.requirements) in given for review in approved)
        ):
            raise ValueError(
                "the reviews of a split plan's parts and of all of its work were not given the "
                "same requirements"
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
