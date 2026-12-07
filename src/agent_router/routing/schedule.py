"""Running a plan: which node goes next, on which model, and what happens when one fails.

``Schedule`` is a state machine and decides everything; ``drive`` only carries
its decisions out (the budget, the dispatcher). Given the same plan, the same
terms and the same ends of dispatches in the same order, it makes the same
decisions: nothing in it reads a clock or draws a number, and the IDs of its
dispatches are derived from the run, the node and the attempt.

What it holds to:

* **Made from what was accepted.** A schedule is made from a plan without
  blockers and the plan's own assessment (``planning.make_plan``), under the
  policy in force, with the run's pin, identity, request and context: its
  risk, the models that may have the data, the person's budget and the
  revision come from them, never from a caller. No task class is named.
* **Execute mode only, and not too deep.** The run's identity says the mode,
  and a plan of a plan-mode run dispatches nothing, whatever the plan or a
  model says. A run at the policy's lineage depth cannot start children:
  ``recursion_denied``.
* **The policy the plan was assessed under** (``Planned.policy``). A policy in
  force, when the schedule is made or refreshed later, that differs from it in
  anything but its budget (a floor, a limit such as the depth or
  the number of nodes, a profile, the review controls) blocks the run before
  anything more starts: ``stale_evidence``, the plan needs to be made and
  assessed again. A lowered budget binds from the next dispatch on.
* **Order and bounds.** A node starts when every node it depends on has
  succeeded, at most ``max_parallel`` at once, within each model's registry
  concurrency. Writers run side by side only when no path can be in the
  write scopes of two of them (``disjoint``), each in a worktree of its own;
  their work is put together after them, and work that clashes all the same
  is the integrator's to report (TCD-69). Independent read-only nodes run side
  by side. An attempt starts from the revision the run has reached when it is
  decided (``head``): a reviewer after writers is shown their work.
  A node whose model is busy with the run's own work waits for an end, also
  when a dearer model is free: the run's own occupancy never makes it pay
  more. The bounds are the stricter of the plan's and the policy's of the
  moment.
* **Every attempt is decided again.** On the terms of that moment (the run is
  refreshed before every round) and at the risk known then: the route
  (``route.route``) asks the dispatch rule, eligibility, capability, the
  model's limits, independence and availability, and the budget is asked by
  whoever carries the decision out. A round either starts every attempt it
  decided or none: a node with nowhere to go blocks the run before anything
  of its round is started. An attempt is launched only on the terms it was
  decided and held on (``drive``).
* **After a failure.** A node has at most ``max_retries + 1`` attempts,
  retries and fallbacks together. A failure the error says may pass
  (``retryable``) is tried again on the same model while that leaves an
  attempt for a fallback, or when no fallback can be had; otherwise the node
  falls back along a registry edge
  (``replaces``: the dispatch rule decides, and a step to a model that may
  bill needs the person's budget). A model that ran out of quota or was
  rate-limited is not used again by the run. A dispatch whose end is not
  known (``uncertain``) is not repeated: it may have done what it was for. A
  node that has nowhere to go is blocked, and a blocked node blocks the run:
  nothing more is started.
* **Reviews.** While the plan is split among several writers, or the policy
  demands a review at the risk known (``demanded``), the plan has every review
  it owes (``contracts.plan.owed``: of each part's work and of all of it when
  split, ADR 0022), asked in the router's words
  (``planning.REVIEW_INSTRUCTIONS``), or the run blocks for a new plan: the
  gate takes one approval of all the work independent of every manufacturer
  that wrote, and one of each part's work independent of its writers; a
  writer is routed away from the manufacturer kept for the review
  (``route.side``), so a reviewer independent of every writer is left;
  the money for the reviews is kept back from that side's prices, and the
  first attempt of every review keeps its place in the budget against any
  other dispatch, another review's retry too (``drive``); money the charges
  since have taken from it stops other work. A run completes only with an
  approval of each review it owes by a manufacturer that wrote none of that
  work, by a model the registries still name under its ID and qualify as a
  reviewer at the last risk known on the last terms. A missing, failed or no
  longer qualified reviewer blocks; it is never a reason to go without the
  review.
* **New risk.** A reassessment can only raise the risk, and the risk is kept
  at once, also when the terms cannot be had at that moment. Later routes are
  made at the new risk, and work done by a model that is not qualified at it
  on the terms of the moment, also work that ends after the risk was raised,
  blocks the run: v1 changes the model of a node only after a failed attempt
  (ADR 0008).
* **Cancellation.** Nothing is started after it; what runs is asked to stop,
  and what runs when the runner cannot be asked is left unresolved. An
  attempt held in the budget and not yet launched gives its hold back.
* **No duplicate side effects.** A node that succeeded is dispatched again
  only as a revision a review asked for (ADR 0018), an attempt ID is launched
  once, an end is taken only of a launched attempt, as it was authorized,
  once, and checked before the budget hears of it; an attempt the budget says
  it has seen before, under any terms, is not launched again (``drive``), and
  one whose start or end the runner could not report is never launched again
  either: it keeps its hold until its end comes, and the run stays blocked.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal
from typing import Literal, Protocol, cast

from ..budget.account import BudgetError, BudgetRefused, NoAccount
from ..budget.service import Budgets
from ..config.resolve import Refused, RunConfiguration
from ..contracts import ErrorCode
from ..contracts.base import MAX_ATTEMPTS, WRITING_ROLES, RiskLevel, Role, UseMode, risk_rank
from ..contracts.dispatch import DispatchTerms
from ..contracts.identity import Lineage, RunIdentity
from ..contracts.plan import PlanNode, listed, owed, part_reviews, parts, split, unowed
from ..contracts.project import EffectivePolicy
from ..contracts.result import Blocker, BlockerCode
from ..contracts.review import Finding, ReviewOpinion
from ..contracts.risk import RiskSubject
from ..contracts.run import (
    PROFILE_FOR_ROLE,
    AgentRun,
    AgentWorkspace,
    ModelBinding,
    NormalizedError,
)
from ..contracts.task import TaskContext, TaskRequest
from ..contracts.telemetry import DispatchKind
from ..intake.assess import digest
from ..intake.context import bound
from ..review import ROUNDS, fixers
from .planning import REVIEW_INSTRUCTIONS, Planned, downstream, plan_content, reviewed, topological
from .route import SIDES, Need, Routed, Side, Signals, Tokens, better, caller, route, side

#: Errors that say the model is unavailable to the run, not that the work failed.
_UNAVAILABLE: dict[str, Literal["rate_limited", "quota_exhausted"]] = {
    "quota_exhausted": "quota_exhausted",
    "rate_limited": "rate_limited",
}
#: Refusals of the budget for want of money, rather than of a place.
_MONEY = frozenset({"ceiling", "required_reserve"})
#: The states a dispatch ends in.
_ENDED = frozenset({"succeeded", "failed", "cancelled", "uncertain"})
McpProfile = Literal["classifier", "planner", "reviewer", "worker"]


@dataclass(frozen=True)
class Attempt:
    """One dispatch the schedule decided on, before it is carried out."""

    #: The dispatch as authorized: ``queued``, with its model, lineage and what it replaces.
    run: AgentRun
    decision: DispatchKind
    routed: Routed
    #: The model of the attempt this one takes over from, for a fallback.
    replaces: str | None
    risk: RiskLevel
    #: A step the gate demands (an independent review), not one of the work's own.
    required: bool
    #: What reviews found in the work it does again, as it is given to it. ``None``: no review
    #: sent it back with findings.
    asked: tuple[Finding, ...] | None = None
    #: Done again because work it follows was changed after a review asked for changes.
    again: bool = False
    #: How many times reviews had sent its node back when it was decided.
    served: int = 0

    @property
    def node(self) -> str:
        return self.run.node


@dataclass(frozen=True)
class Unsent:
    """A decision that was not launched, and why: it is decided again, or the run ended."""

    attempt: Attempt
    why: str


NodeState = Literal["waiting", "running", "succeeded", "blocked", "cancelled"]


@dataclass
class _Node:
    plan: PlanNode
    state: NodeState = "waiting"
    ends: list[AgentRun] = field(default_factory=list)
    #: The model the next attempt must take over from, and why the last one ended.
    replaces: str | None = None
    cause: Literal["failure", "rate_limited", "quota_exhausted"] | None = None
    #: The model a retry stays on.
    retry: str | None = None
    #: The model a retry may stay on when no fallback can be had (its failure may pass).
    last: str | None = None
    #: The model of its last success, while a review asked for its work again: the next
    #: attempt is a revision on it.
    revise: str | None = None
    #: The model of the round a review sent it into: every attempt of the round is on it.
    bound: str | None = None
    #: How many of its ends were before the round it is in: its attempts are counted after them.
    opened: int = 0
    #: A review's round: the requests for changes it made, and one.
    round: int = 1
    #: What reviews found in its work and it has not been given by an attempt that succeeded.
    asked: list[Finding] = field(default_factory=list)
    #: Whether a review sent it back with findings of its own, rather than to be done again.
    fixing: bool = False
    #: How many times reviews sent it back.
    sent: int = 0
    #: Decided by cost alone: the budget gave the caller's manufacturer's model no place.
    thrifty: bool = False

    @property
    def role(self) -> Role:
        return Role(self.plan.role)


@dataclass(frozen=True)
class Finished:
    """What became of a plan."""

    state: Literal["completed", "blocked", "cancelled"]
    blockers: tuple[Blocker, ...]
    #: Every dispatch as it ended, in the order the ends were taken in.
    agent_runs: tuple[AgentRun, ...]
    #: Every attempt that was launched, once, in the order it was launched.
    attempts: tuple[Attempt, ...]
    #: Every decision that was not launched, with why, in the order it was given up.
    unsent: tuple[Unsent, ...] = ()
    #: Launched attempts whose end is not known: they keep their hold in the budget.
    unresolved: tuple[Attempt, ...] = ()


_GLOB = frozenset("*?[")


def _fixed(pattern: str) -> tuple[str, ...]:
    """The directories a pattern stays below: its parts before the first that can match more."""
    parts = pattern.split("/")
    for index, part in enumerate(parts):
        if _GLOB & set(part):
            return tuple(parts[:index])
    return tuple(parts)


def disjoint(one: Sequence[str], other: Sequence[str]) -> bool:
    """Whether no path can be in both write scopes.

    Judged by what each pattern stays below: two patterns can meet only when
    the fixed part of one leads into the other's. ``docs/**`` and ``src/*.py``
    cannot; ``docs/**`` and ``docs/a.md`` can, and so can a pattern that
    starts with a wildcard and any other.
    """
    for left in one:
        for right in other:
            a, b = _fixed(left), _fixed(right)
            shorter = min(len(a), len(b))
            if a[:shorter] == b[:shorter]:
                return False
    return True


def attempt_id(run_id: str, node: str, number: int) -> str:
    """The one ID of a node's attempt: the same after a restart, never another's."""
    digest_ = hashlib.sha256(f"{run_id}\x00{node}\x00{number}".encode()).hexdigest()
    return f"arun_{digest_[:32]}"


class Schedule:
    """The decisions of one plan. Raises ``Refused`` when the run may dispatch nothing."""

    def __init__(
        self,
        planned: Planned,
        run: RunConfiguration,
        identity: RunIdentity,
        request: TaskRequest,
        context: TaskContext,
        *,
        use_mode: UseMode,
        tokens: Tokens,
        head: Callable[[], str] | None = None,
    ) -> None:
        """A schedule of a plan as ``make_plan`` gave it, for the run it was made for.

        ``head`` gives the revision the run has reached, which a new attempt
        starts from: the run branch's head, which moves as writers' work is
        put on it. Without it every attempt starts from the pinned base.

        Raises ``ValueError`` when the pin, identity, request and context are
        not of one run, or the plan or its assessment are of another.
        """
        bound(run, identity, request, context)
        plan = planned.plan
        if identity.mode != "execute" or (plan is not None and plan.mode != identity.mode):
            # Nothing a plan, a model or a resumed session says turns a plan into work.
            raise Refused(
                ErrorCode.MODE_NOT_ALLOWED,
                "only an execute run dispatches plan nodes; a plan needs a new request to run",
            )
        if plan is None or planned.blockers:
            why = planned.blockers[0].message if planned.blockers else "there is no plan"
            raise Refused(ErrorCode.DISPATCH_DENIED, f"a blocked plan dispatches nothing: {why}")
        if plan.run_id != identity.run_id:
            raise ValueError("the plan is of another run")
        assessment = planned.assessment
        subject = RiskSubject(kind="plan", digest=digest(plan_content(plan)))
        if (
            assessment is None
            or assessment.run_id != identity.run_id
            or assessment.subject != subject
        ):
            raise ValueError("the plan's assessment is not of this plan")
        assessed = planned.policy
        if (
            assessed is None
            or assessed.version != assessment.effective.policy_version
            or _rules(run.policy) != _rules(assessed)
        ):
            # A budget the operator lowered since is no new plan: it binds the dispatches.
            raise Refused(
                ErrorCode.DISPATCH_DENIED,
                "the plan was assessed under another policy than the one in force",
            )
        if identity.lineage.depth + 1 > run.policy.limits.max_lineage_depth:
            raise Refused(
                ErrorCode.RECURSION_DENIED,
                f"a run at lineage depth {identity.lineage.depth} may start no children",
            )
        self.plan = plan
        self.identity = identity
        #: The policy the plan was assessed under: its rules, not its budget, bind the run.
        self.policy = assessed
        self.risk = RiskLevel(assessment.effective.risk)
        self.sensitivity = context.eligibility.max_sensitivity
        self.eligible = frozenset(context.eligibility.eligible_models)
        self.consent = request.budget is not None and request.budget.max_cost_usd > 0
        #: The manufacturer of the client the task came from, which every node but a
        #: review prefers (``route.caller``).
        self.prefer = caller(request)
        self.base_revision = identity.workspace.base_revision
        self._head = head or (lambda: self.base_revision)
        self.use_mode = use_mode
        self.tokens = tokens
        #: What the prompt of a node whose dependencies succeeded takes to read, at most, when
        #: it starts from a revision (``reads(node, revision)``): no model its dispatch's
        #: limits leave less to read on is chosen for it. A blocker: no prompt can be made for
        #: it from there, and the node is blocked before anything is held for it. ``None``,
        #: or 0: not known before it starts.
        self.reads: Callable[[str, str], int | Blocker] | None = None
        #: The opinion a review's dispatch gave (``opinion(agent_run_id)``), which the runner
        #: read from its answer and recorded. ``None``: no review is read, and a review that
        #: succeeded is done.
        self.opinion: Callable[[str], ReviewOpinion | None] | None = None
        #: The terms the last decision was made on.
        self.terms: DispatchTerms = run.terms
        self.nodes = {node.id: _Node(node) for node in plan.nodes}
        #: For each node, the nodes that depend on it, transitively: a writer after a review
        #: never adds to the work the review reads.
        self.later = downstream(plan.nodes)
        self.order = tuple(node.id for node in topological(plan.nodes))
        #: For each review of the gate's, the writers whose work it reviews: a reviewer
        #: after writers and asked in the router's words (``planning._with_review``).
        self.reviews = {
            reviewer: writers
            for reviewer, writers in reviewed(plan.nodes).items()
            if writers and self.nodes[reviewer].plan.instructions.startswith(REVIEW_INSTRUCTIONS)
        }
        #: Whether the plan splits its task among several writers: then each part's work and
        #: all of it are owed a review, whatever the risk (ADR 0022).
        self.split = split(plan.nodes)
        #: The reviews of one part's work, by node, with the writers whose work they read.
        self.parts = {
            reviewer: work
            for reviewer, work in part_reviews(plan.nodes).items()
            if reviewer in self.reviews
        }
        #: For each review of one part's work, the part: the writer whose work it is, which
        #: comes after the others of it.
        of_work = {work: writer for writer, work in parts(plan.nodes).items()}
        self.part_of = {reviewer: of_work[work] for reviewer, work in self.parts.items()}
        #: Where a writer's dispatch put its work (``put(agent_run_id)``): the revision of the
        #: run branch it left. A review of one part reads the revision its part left.
        #: ``None``, or nothing known of the dispatch: it reads the run's head.
        self.put: Callable[[str], str | None] | None = None
        #: Whether the last side not found (``_side``) was searched for only to its bound.
        self.side_bounded = False
        #: The dispatches the run makes after its nodes, which every attempt leaves a place for
        #: while its reviews are owed: the assessment of its final diff
        #: (``planning.CLOSING``, set by the executor).
        self.closing = 0
        self.exhausted: set[str] = set()
        #: What the run observed beside its schedule, under the terms of a decision: the
        #: models its own questions saw run out, and those it cannot launch here.
        self.seen: Callable[[DispatchTerms], Signals] = lambda _: Signals()
        #: What the run may still hold for work to come under some terms (``drive``): the
        #: lower of its ceiling and the policy's in force, less what counts against it now;
        #: ``None`` when that is not known.
        self.left: Callable[[DispatchTerms], Decimal | None] = lambda _: None
        #: The nodes still to come that prefer the caller's manufacturer (``afford``);
        #: ``None``: every one of them.
        self.preferring: frozenset[str] | None = None
        #: Decided and not ended: being launched, or launched and running.
        self.running: dict[str, Attempt] = {}
        self.started: set[str] = set()
        self.attempts: list[Attempt] = []
        self.unsent: list[Unsent] = []
        self.unresolved: list[Attempt] = []
        self.ends: list[AgentRun] = []
        self.blockers: list[Blocker] = []
        self.cancelled = False

    # --- the bounds of the moment ---------------------------------------------------------

    def _parallel(self, terms: DispatchTerms) -> int:
        return min(self.plan.limits.max_parallel, terms.policy.budget.max_parallel)

    def _retries(self, terms: DispatchTerms) -> int:
        return min(self.plan.limits.max_retries, terms.policy.limits.max_retries)

    def demanded(self, terms: DispatchTerms) -> bool:
        """Whether the run's reviews are owed: its plan is split, or the policy demands one at
        the risk known now (ADR 0022)."""
        return self.split or terms.policy.controls(self.risk)[0]

    def _writers(self) -> frozenset[str]:
        return frozenset(
            node_id for node_id, node in self.nodes.items() if node.role in WRITING_ROLES
        )

    def _uncovered(self, terms: DispatchTerms) -> tuple[str, ...]:
        """The writers whose work the plan owes a review of that none of its reviews is.

        The gate takes one approval of all the work independent of every
        manufacturer that wrote the revision: reviews of a part each do not
        make one. A split plan owes one of each part's work besides
        (``contracts.plan.owed``).
        """
        missing = unowed(self.plan.nodes, self.demanded(terms), self.reviews)
        left = frozenset[str]().union(*missing)
        return tuple(node_id for node_id in self.nodes if node_id in left)

    # --- what goes next ------------------------------------------------------------------

    def next(self, terms: DispatchTerms | None) -> tuple[Attempt, ...]:
        """The attempts to start now, decided on ``terms``. ``None``: the run cannot go on.

        Either every attempt decided in the round, or none: a node that blocks
        leaves the others of its round unstarted.
        """
        if self.cancelled or self.blockers:
            return ()
        if terms is None:
            self._block(Blocker(code="policy_denied", message="the run can no longer go on here"))
            return ()
        if _rules(terms.policy) != _rules(self.policy):
            # Floors, limits, profiles or review controls the plan was not
            # assessed under: what it may do is not known before it is again.
            self._block(
                Blocker(
                    code="stale_evidence",
                    message=f"the policy in force ({terms.policy.version}) is not the one the "
                    f"plan was assessed under ({self.policy.version}): it needs a new plan",
                )
            )
            return ()
        self.terms = terms
        self._requalify()
        if self.blockers:
            return ()
        missing = self._uncovered(terms)
        if missing:
            self._block(
                Blocker(
                    code="missing_independent_review",
                    message=f"{self._why()} of the work of {listed(missing)}, "
                    "which the plan does not have: it needs a new plan",
                )
            )
            return ()
        chosen: list[Attempt] = []
        for node_id in self._ready():
            if len(self.running) + len(chosen) >= self._parallel(terms):
                break
            node = self.nodes[node_id]
            if node.role in WRITING_ROLES and self._writing(node, chosen):
                continue
            decided = self._decide(terms, node, chosen)
            if decided is None:
                return ()
            if decided == "wait":
                continue
            chosen.append(decided)
        for attempt in chosen:
            self.nodes[attempt.node].state = "running"
            self.running[attempt.run.agent_run_id] = attempt
        return tuple(chosen)

    def _ready(self) -> list[str]:
        """Waiting nodes whose dependencies succeeded, in the plan's order."""
        return [
            node_id
            for node_id, node in self.nodes.items()
            if node.state == "waiting"
            and all(self.nodes[dep].state == "succeeded" for dep in node.plan.depends_on)
        ]

    def _writing(self, node: _Node, chosen: list[Attempt]) -> bool:
        """Whether a writer running or chosen may write a path this one may."""
        return any(
            attempt.run.role in WRITING_ROLES
            and not disjoint(node.plan.write_scope, self.nodes[attempt.node].plan.write_scope)
            for attempt in (*self.running.values(), *chosen)
        )

    def _pinned(self, node: _Node) -> str | None:
        """The revision a review of one part reads: the one its part's last success put on
        the run branch (``put``). ``None``: the run's head.

        Work put on the branch after its part's is not of it, and may change or undo
        what the part did (ADR 0022).
        """
        writer = self.part_of.get(node.plan.id)
        if writer is None or self.put is None:
            return None
        done = [end for end in self.nodes[writer].ends if end.state == "succeeded"]
        return self.put(done[-1].agent_run_id) if done else None

    def _writers_of(self, node: _Node) -> frozenset[str]:
        """The manufacturers of the work a reviewer reads: of every writer that succeeded.

        A reviewer is shown the run's head, which holds all the work put on the run
        branch, not only the writers it follows. A review of one part is shown the
        revision its part left (``_pinned``), which holds no more: it is kept
        independent of the same writers, as its side was (``_side``). A writer that
        ends after the reviewer was decided is caught when the reviewer starts
        (``ledger.executor``).
        """
        return frozenset(
            end.model.manufacturer
            for end in self.ends
            if end.state == "succeeded" and end.workspace.writable
        )

    def _wanted(self, writer: str) -> tuple[tuple[str, ...], ...]:
        """What each review of a writer's work needs: each may be another manufacturer's."""
        return tuple(
            dict.fromkeys(
                self.nodes[reviewer].plan.capabilities
                for reviewer, covered in self.reviews.items()
                if writer in covered
            )
        )

    def _prompt(self, node: _Node, revision: str | None) -> int | Blocker:
        """What the node's prompt takes to read from ``revision``.

        ``None``: the revision it would start from now, the one its part left for a review
        of one part (``_pinned``), the run's head for every other node. It is held and
        priced on what it will read.
        """
        if self.reads is None or not all(
            self.nodes[dependency].state == "succeeded" for dependency in node.plan.depends_on
        ):
            return 0
        if revision is None:
            revision = self._pinned(node) or self._head()
        # Its prompt is known now: the revision it starts from and what was found for it.
        return self.reads(node.plan.id, revision)

    def _need(self, node: _Node, revision: str | None = None) -> Need:
        prompt = self._prompt(node, revision)
        reads = prompt if isinstance(prompt, int) else 0
        return Need(
            role=node.role,
            risk=self.risk,
            sensitivity=self.sensitivity,
            use_mode=self.use_mode,
            eligible=self.eligible,
            input_tokens=self.tokens.input,
            output_tokens=self.tokens.output,
            capabilities=node.plan.capabilities,
            replaces=node.replaces,
            cause=node.cause,
            consent=self.consent,
            only=node.retry or node.revise,
            independent_of=self._writers_of(node)
            if node.role is Role.REVIEWER
            else self._read_again()
            if node.role in WRITING_ROLES
            else frozenset(),
            tried=frozenset(end.model.registry_id for end in node.ends),
            review_capabilities=self._wanted(node.plan.id),
            reads=reads,
            reviewed=self.split and node.role in WRITING_ROLES,
            prefer=self.prefer
            if not node.thrifty and (self.preferring is None or node.plan.id in self.preferring)
            else None,
        )

    def _again(self) -> dict[str, str]:
        """The reviews that will read the run's work again on a model they are held to.

        By node: a review waiting in a round of a request for changes (``bound``),
        and a review whose input was sent back while it reads, on the model it
        reads on. Each reads the whole branch again.
        """
        found = {
            node_id: node.bound
            for node_id, node in self.nodes.items()
            if node_id in self.reviews and node.bound and node.state == "waiting"
        }
        for attempt in self.running.values():
            node = self.nodes[attempt.node]
            if attempt.node in self.reviews and node.sent > attempt.served:
                found.setdefault(attempt.node, attempt.run.model.registry_id)
        return found

    def _read_again(self) -> frozenset[str]:
        """The manufacturers of the reviews that read the work again: no writer is of one.

        A review reading in a round of its own may ask for changes again: it counts too.
        """
        again = self._again()
        for attempt in self.running.values():
            if attempt.node in self.reviews and self.nodes[attempt.node].bound:
                again.setdefault(attempt.node, attempt.run.model.registry_id)
        found = set()
        for node_id, model in again.items():
            node = self.nodes[node_id]
            done = [end.model for end in node.ends if end.model.registry_id == model]
            running = [
                attempt.run.model
                for attempt in self.running.values()
                if attempt.node == node_id and attempt.run.model.registry_id == model
            ]
            found |= {each.manufacturer for each in done + running}
        return frozenset(found)

    def _signals(self, terms: DispatchTerms, running: Mapping[str, int] | None = None) -> Signals:
        """What the run observed of its models, its schedule's ends and its own questions'."""
        outside = self.seen(terms)
        return Signals(
            exhausted=frozenset(self.exhausted) | outside.exhausted,
            running=dict(running or {}),
            unlaunchable=outside.unlaunchable,
        )

    def _option(self, node: _Node, terms: DispatchTerms, revision: str | None = None) -> Need:
        """What a node's next attempt asks for: a fallback, or the retry left when there is none.

        Asked alike for the side kept for the reviews, their reserves and the
        decision itself.
        """
        need = self._need(node, revision)
        if (
            node.last is not None
            and need.replaces == node.last
            and route(terms, need, self._signals(terms)).model is None
        ):
            return replace(need, replaces=None, cause=None, only=node.last)
        return need

    def afford(self, terms: DispatchTerms) -> None:
        """Which nodes still to come prefer the caller's manufacturer (``preferring``).

        Every one of them while one attempt of every node still waiting fits in
        what the run may still hold (``left``). Otherwise, from the cheapest
        routes, node by node in the order of the plan's dependencies, each that
        prefers does so while all of it still fits: a node whose preference
        costs nothing more keeps it. Asked before every round (``drive``): money
        a dispatch gave back, or a ceiling lowered since, is counted.
        """
        self.preferring = None
        if self.prefer is None:
            return
        left = self.left(terms)
        if left is None or self._cost(terms) <= left:
            return
        chosen: frozenset[str] = frozenset()
        self.preferring = chosen
        if self._cost(terms) > left:
            return  # Not even by cost alone: the budget says what blocks.
        for node_id in self.order:
            node = self.nodes[node_id]
            if node.state != "waiting" or node.role is Role.REVIEWER:
                continue
            self.preferring = chosen | {node_id}
            if self._cost(terms) <= left:
                chosen = self.preferring
        self.preferring = chosen

    def _cost(self, terms: DispatchTerms) -> Decimal:
        """One attempt of every node still waiting, as each would be routed now."""
        kept, writers, reviews = self._side(terms)
        total = Decimal(0)
        sided: set[str] = set()
        if kept is not None:
            total += kept.usd
            sided = {node.plan.id for node in (*writers, *reviews)}
        seen = self._signals(terms)
        for node in self.nodes.values():
            if node.state == "waiting" and node.plan.id not in sided:
                total += route(terms, self._option(node, terms), seen).attempt_usd or Decimal(0)
        return total

    def _side(self, terms: DispatchTerms) -> tuple[Side | None, list[_Node], list[_Node]]:
        """The manufacturers kept for the reviews still to come, the writers they bind, and those
        reviews.

        Of the writers still waiting whose work a review still to come may read:
        not one that comes after every one of them (``later``). Each writer is
        kept away only from the manufacturers of the reviews that may read it,
        and each review from those of the writes done or running that it may
        read (``route.side``).
        """
        # A review in a round of a request for changes is on its model already (``bound``).
        reviews = [
            node
            for node in self.nodes.values()
            if node.state == "waiting" and self.reviews.get(node.plan.id) and node.bound is None
        ]
        if not reviews:
            return None, [], []

        def readers(node_id: str) -> frozenset[int]:
            """The reviews (by index) that may read a writer's work: not those it comes after."""
            return frozenset(
                index
                for index, review in enumerate(reviews)
                if node_id not in self.later[review.plan.id]
            )

        # Each review is independent of the writes done or running that it may read.
        fixed_by = [
            frozenset(
                {
                    end.model.manufacturer
                    for node in self.nodes.values()
                    if node.role in WRITING_ROLES and node.plan.id not in self.later[review.plan.id]
                    for end in node.ends
                    if end.state == "succeeded"
                }
                | {
                    attempt.run.model.manufacturer
                    for attempt in self.running.values()
                    if attempt.run.role in WRITING_ROLES
                    and attempt.node not in self.later[review.plan.id]
                }
            )
            for review in reviews
        ]
        writers = [
            node
            for node in self.nodes.values()
            if node.role in WRITING_ROLES and node.state == "waiting" and readers(node.plan.id)
        ]
        bounded: list[bool] = []
        kept = side(
            terms,
            [self._option(node, terms) for node in writers],
            [self._option(node, terms) for node in reviews],
            signals=self._signals(terms),
            reads=[readers(node.plan.id) for node in writers],
            fixed_by=fixed_by,
            bounded=bounded,
        )
        #: Whether the last side not found was not found within the search's bound: then one
        #: may exist, and a blocker does not say none does.
        self.side_bounded = bool(bounded)
        return kept, writers, reviews

    def _unsearched(self) -> str:
        """What a blocker for want of a side adds when the search stopped at its bound."""
        if not self.side_bounded:
            return ""
        return f" among the ways the search tries ({SIDES}); one may exist past them"

    def _decide(
        self, terms: DispatchTerms, node: _Node, chosen: list[Attempt]
    ) -> Attempt | Literal["wait"] | None:
        role = node.role
        number = len(node.ends) + 1
        allowed = self._retries(terms) + 1
        if number > MAX_ATTEMPTS:
            # Many reviews sending one node back: past what a run records of a node.
            self._block_node(
                node,
                "missing_independent_review"
                if node.plan.id in self.reviews
                else "no_eligible_model",
                f"node '{node.plan.id}' has had the most attempts a run records ({MAX_ATTEMPTS}); "
                "it is for a person",
            )
            return None
        if number - node.opened > allowed:
            self._block_node(
                node,
                # A review the gate demands that never gave an opinion is a review missing.
                "missing_independent_review"
                if node.plan.id in self.reviews
                else "no_eligible_model",
                f"node '{node.plan.id}' has had every attempt the policy allows ({allowed})",
            )
            return None
        busy: dict[str, int] = {}
        for attempt in (*self.running.values(), *chosen):
            model = attempt.run.model.registry_id
            busy[model] = busy.get(model, 0) + 1
        # One revision for the whole decision: the prompt it is sized by, the route, the hold
        # and the workspace the attempt starts from. A writer's work put on the run branch
        # meanwhile is for the next decision. A review of one part reads what its part left.
        pinned = self._pinned(node)
        revision = self._head() if pinned is None else pinned
        prompt = self._prompt(node, revision)
        if isinstance(prompt, Blocker):
            self._block_node(node, prompt.code, prompt.message)
            return None
        need = self._option(node, terms, revision)
        if role in WRITING_ROLES:
            # The reviews still to come keep a manufacturer free, demanded or only planned:
            # a writer on the caller's model may otherwise take the one reviewer there is.
            # A writer after every one of them adds nothing they read: it is not bound.
            kept, writers, reviews = self._side(terms)
            if node in writers:
                if kept is None and self.demanded(terms):
                    self._block_node(
                        node,
                        "missing_independent_review",
                        f"node '{node.plan.id}': no reviewer independent of every writer "
                        "would be left for the review the run owes" + self._unsearched(),
                    )
                    return None
                if kept is not None:
                    need = replace(need, keep_for_review=kept.away[writers.index(node)])
        signals = self._signals(terms, busy)
        # No fallback can be had: the retry its failure allows is the last attempt (``_option``).
        replaces = need.replaces
        routed = route(terms, need, signals)
        if busy:
            free = route(terms, need, replace(signals, running={}))
            if (
                free.model is not None
                and free.model != routed.model
                and (routed.model is None or better(free, routed))
            ):
                # The model it would have is busy with the run's own work: an end
                # frees it. The run's own occupancy never makes it pay more, nor
                # leave the caller's manufacturer.
                return "wait"
        if routed.model is None:
            refusals = {each.refusal for each in routed.considered}
            code: BlockerCode = (
                "paid_fallback_consent"
                if "paid_fallback_consent" in refusals
                else "no_eligible_model"
            )
            if node.plan.id in self.reviews and code == "no_eligible_model":
                code = "missing_independent_review"
            self._block_node(node, code, f"node '{node.plan.id}': {routed.why_not}")
            return None
        entry = terms.registry.get(routed.model)
        assert entry is not None
        decision: DispatchKind = (
            "initial"
            if number == 1
            else "fallback"
            if replaces
            else "revision"
            if node.revise is not None
            else "retry"
        )
        previous = node.ends[-1].agent_run_id if replaces and node.ends else None
        lineage = self.identity.lineage
        agent_run = AgentRun(
            contract_version="1",
            agent_run_id=attempt_id(self.identity.run_id, node.plan.id, number),
            run_id=self.identity.run_id,
            node=node.plan.id,
            attempt=number,
            role=role,
            model=ModelBinding(
                registry_id=entry.id,
                manufacturer=entry.manufacturer,
                runtime_adapter=entry.runtime_adapter,
                requested_model=entry.model,
            ),
            use_mode=self.use_mode,
            mcp_profile=cast(McpProfile, PROFILE_FOR_ROLE[role]),
            workspace=AgentWorkspace(
                kind="worktree" if role in WRITING_ROLES else "snapshot",
                base_revision=revision,
                writable=role in WRITING_ROLES,
            ),
            lineage=Lineage(
                root_run_id=lineage.root_run_id,
                parent_run_id=self.identity.run_id,
                depth=lineage.depth + 1,
            ),
            fallback_of=previous,
            state="queued",
        )
        required = node.plan.id in self.reviews and self.demanded(terms)
        return Attempt(
            agent_run,
            decision,
            routed,
            replaces,
            self.risk,
            required,
            asked=tuple(node.asked) if node.fixing else None,
            again=node.bound is not None and not node.fixing,
            served=node.sent,
        )

    # --- what the reviews need ------------------------------------------------------------

    def reserves(self, terms: DispatchTerms) -> dict[str, Decimal] | Blocker:
        """What to keep back for each review still to come, or why it cannot be had.

        Priced on the routes of the side kept for the reviews: never less than
        the review will cost on these terms.
        """
        if not self.demanded(terms):
            return {}
        found: dict[str, Decimal] = {}
        kept, _, reviews = self._side(terms)
        if reviews and kept is None:
            return Blocker(
                code="missing_independent_review",
                message="no reviewer independent of every writer is left for the review "
                "the run owes" + self._unsearched(),
            )
        if kept is not None:
            for node, routed in zip(reviews, kept.reviews, strict=True):
                found[node.plan.id] = routed.attempt_usd or Decimal(0)
        # A review that reads the work again does so on its model: priced there, each on its own,
        # also when it is still reading the revision a request for changes replaced.
        seen = self._signals(terms)
        for node_id, model in self._again().items():
            node = self.nodes[node_id]
            if not self.reviews.get(node_id):
                continue
            routed = route(terms, replace(self._option(node, terms), only=model), seen)
            if routed.model is None:
                return Blocker(
                    code="missing_independent_review",
                    message=f"the review '{node_id}' can no longer be had on '{model}', the "
                    "model of its round",
                )
            found[node_id] = routed.attempt_usd or Decimal(0)
        return found

    def owed(self, terms: DispatchTerms, attempt: Attempt) -> int:
        """The places the budget must leave after an attempt: the first of every other step.

        When the run's reviews are owed (the policy demands one, or the plan is
        split), each other step that has not had its first attempt of the round it
        is in is owed one, whatever comes first: work, or another step's retry. The
        reviews need the work before them: work that leaves no place for them is
        not started (ADR 0022). The assessment of the final diff after them
        (``closing``) is owed its place whether reviews are or not: without it the
        gate decides at a risk nobody judged, which blocks a run a judged risk
        would have let through.
        """
        if not self.demanded(terms):
            return self.closing
        starting = {each.node for key, each in self.running.items() if key not in self.started}
        # A review sent back while it reads owes the place of its next reading as well.
        rereading = {
            each.node
            for key, each in self.running.items()
            if key in self.started and self.nodes[each.node].sent > each.served
        }
        return (
            len(
                [
                    node
                    for node_id, node in self.nodes.items()
                    if node_id != attempt.node
                    and (
                        (
                            len(node.ends) == node.opened
                            and (node.state == "waiting" or node_id in starting)
                        )
                        or node_id in rereading
                    )
                ]
            )
            + self.closing
        )

    # --- what happened -------------------------------------------------------------------

    def launched(self, attempt: Attempt) -> None:
        """The attempt was given its place and handed to the runner: it is launched, once."""
        key = attempt.run.agent_run_id
        if self.running.get(key) != attempt or key in self.started:
            raise ValueError("an attempt that is not being started, or was launched before")
        self.started.add(key)
        self.attempts.append(attempt)

    def check(self, agent_run: AgentRun) -> Attempt:
        """The launched attempt an end is of. Raises ``ValueError`` for any other end.

        An attempt whose start or end the runner could not report is one: its
        end may still come.
        """
        key = agent_run.agent_run_id
        attempt = self.running.get(key)
        if attempt is None or key not in self.started:
            attempt = next((each for each in self.unresolved if each.run.agent_run_id == key), None)
        if attempt is None:
            raise ValueError("the end of a dispatch this schedule did not launch, or ended twice")
        if agent_run.state not in _ENDED:
            raise ValueError("a dispatch that has not ended")
        if agent_run.as_authorized() != attempt.run.as_authorized():
            raise ValueError("a dispatch ended as another one than was authorized")
        return attempt

    def ended(self, agent_run: AgentRun) -> None:
        """The end of a dispatch this schedule launched. Raises ``ValueError`` for any other.

        Nothing changes when it is refused. The late end of an attempt whose
        start or end was not known is recorded; its node stays blocked.
        """
        attempt = self.check(agent_run)
        key = agent_run.agent_run_id
        node = self.nodes[attempt.node]
        if attempt in self.unresolved:
            self.unresolved.remove(attempt)
            node.ends.append(agent_run)
            self.ends.append(agent_run)
            return
        del self.running[key]
        node.ends.append(agent_run)
        self.ends.append(agent_run)
        model = agent_run.model.registry_id
        node.retry = node.replaces = node.cause = node.last = node.revise = None
        if agent_run.state == "succeeded" and node.sent > attempt.served:
            # A review sent it back while it ran: what it was not given makes it go again.
            node.asked = node.asked[len(attempt.asked or ()) :]
            node.fixing = bool(node.asked)
            node.state = "waiting"
            node.opened = len(node.ends)
            node.bound = node.revise = model
            if node.plan.id in self.reviews:
                # What it found on the revision it read still counts: a request for changes
                # goes to the writers with the rest; otherwise it reads the new work next.
                opinion = None if self.opinion is None else self.opinion(agent_run.agent_run_id)
                if opinion is not None and opinion.verdict != "approve":
                    self._reviewed(node, agent_run)
                else:
                    self._next_round(node)
            return
        if agent_run.state == "succeeded":
            node.state = "succeeded"
            node.asked, node.fixing, node.bound = [], False, None
            if risk_rank(attempt.risk) < risk_rank(self.risk):
                # Decided at a lower risk than the one known when it ended.
                self._qualified(node, agent_run, self.terms)
            if node.plan.id in self.reviews and node.state == "succeeded":
                self._reviewed(node, agent_run)
            return
        if self.cancelled or agent_run.state == "cancelled":
            node.state = "cancelled"
            return
        if agent_run.state == "uncertain":
            # It may have done what it was for: doing it again may do it twice.
            self._block_node(
                node,
                "uncertain_external_action",
                f"node '{node.plan.id}': attempt {agent_run.attempt} ended without a known end",
            )
            return
        node.state = "waiting"
        error = agent_run.error
        code = error.code if error is not None else "internal"
        if code in _UNAVAILABLE:
            # Seen by the run whatever the node does next: no later step chooses it.
            self.exhausted.add(model)
        if node.bound is not None:
            # A round a review began stays on its model: retried on it, or for a person.
            if code not in _UNAVAILABLE and error is not None and error.retryable:
                node.retry = node.bound
                return
            self._block_node(
                node,
                "missing_independent_review"
                if node.plan.id in self.reviews
                else "no_eligible_model",
                f"node '{node.plan.id}': its attempt on '{node.bound}' after a review asked for "
                f"changes ended ({code}) and the round stays on that model; it is for a person",
            )
            return
        if code in _UNAVAILABLE:
            node.replaces, node.cause = model, _UNAVAILABLE[code]
            return
        same = sum(1 for end in node.ends[node.opened :] if end.model.registry_id == model)
        if error is not None and error.retryable:
            # A retry while it leaves an attempt for a fallback; with none to be
            # had, the retry is the last attempt (``_decide``).
            if same < self._retries(self.terms):
                node.retry = model
                return
            node.last = model
        node.replaces, node.cause = model, "failure"

    def _reviewed(self, node: _Node, end: AgentRun) -> None:
        """What a review's verdict makes of the run.

        An approval is done. A request for changes sends the work back to the
        writers the review follows, each with the findings about what it may
        change (``review.fixers``), and the review waits for their new work: the
        next attempt of each is a revision on the model of its last success, its
        attempts counted afresh. Not in the last round: there, and for findings
        no writer may act on, the run ends for a person (``unresolved_findings``).
        A reviewer that abstains approved nothing.
        """
        opinion = None if self.opinion is None else self.opinion(end.agent_run_id)
        if opinion is None or opinion.verdict == "approve":
            return
        name = node.plan.id
        if opinion.verdict == "abstain":
            self._block_node(
                node,
                "missing_independent_review",
                f"node '{name}': the reviewer '{end.model.registry_id}' abstained from judging "
                "the work; it is handed over for a person to review",
            )
            return
        if node.round >= ROUNDS:
            self._block_node(
                node,
                "unresolved_findings",
                f"node '{name}': the review still asks for changes after {node.round} round(s); "
                "the work and the review are handed over for a person",
            )
            return
        # The writers whose work it covers, as it was planned to: it waits for their new work.
        covered = self.reviews.get(name, frozenset())
        sent = fixers(
            opinion,
            {
                writer: self.nodes[writer].plan.write_scope
                for writer in self.nodes
                if writer in covered
            },
        )
        if isinstance(sent, str):
            self._block_node(
                node, "unresolved_findings", f"node '{name}': {sent}; it is for a person"
            )
            return
        for writer_id, found in sent.items():
            self._send_back(self.nodes[writer_id], found)
        # Everything made from their work is done again on the new work, in order: the steps
        # between them and the review, and every other branch that takes their work further.
        for step in self._after(frozenset(sent)):
            if step != name:
                self._send_back(self.nodes[step], None)
        node.state = "waiting"
        node.opened = len(node.ends)
        node.bound = node.revise = end.model.registry_id
        self._next_round(node)

    def _next_round(self, node: _Node) -> None:
        """A review that gave its opinion reads the new work next: in a round of its own.

        Every round counts, whichever review sent the work back: past ``ROUNDS``
        the work is for a person.
        """
        if node.state != "waiting":
            return
        if node.round >= ROUNDS:
            self._block_node(
                node,
                "unresolved_findings",
                f"node '{node.plan.id}': the work it reviews was sent back after its round "
                f"{node.round}, the last; the work and its reviews are for a person",
            )
            return
        node.round += 1

    def _send_back(self, node: _Node, found: tuple[Finding, ...] | None) -> None:
        """A node a review sends back: with findings for it (``found``), or to be done again.

        One that runs keeps going and goes again after it (``ended``): a request
        that came while it ran is never lost. Findings of several reviews add up.
        """
        if node.state in ("blocked", "cancelled"):
            return
        if found is not None:
            node.fixing = True
            node.asked.extend(one for one in found if one not in node.asked)
        node.sent += 1
        if node.state != "succeeded":
            return
        done = [one for one in node.ends if one.state == "succeeded"]
        node.state = "waiting"
        node.opened = len(node.ends)
        node.bound = node.revise = done[-1].model.registry_id
        if node.plan.id in self.reviews:
            self._next_round(node)

    def _after(self, sources: frozenset[str]) -> list[str]:
        """The nodes that take the work of ``sources`` further, in the plan's order."""
        after: list[str] = []
        for node_id, node in self.nodes.items():
            seen: set[str] = set()
            stack = list(node.plan.depends_on)
            while stack:
                current = stack.pop()
                if current not in seen:
                    seen.add(current)
                    stack.extend(self.nodes[current].plan.depends_on)
            if seen & sources and node_id not in sources:
                after.append(node_id)
        return after

    def _unsend(self, attempt: Attempt, why: str) -> _Node:
        key = attempt.run.agent_run_id
        if self.running.get(key) != attempt or key in self.started:
            raise ValueError("an attempt that is not being started")
        del self.running[key]
        self.unsent.append(Unsent(attempt, why))
        node = self.nodes[attempt.node]
        node.state = "cancelled" if self.cancelled else "waiting"
        return node

    def refused(self, attempt: Attempt, refusal: BudgetRefused) -> bool:
        """The budget gave an attempt no place. Too many at once waits; anything else blocks.

        An attempt on the caller's manufacturer's model that the money does not
        cover is decided again by cost alone (``_Node.thrifty``), once: the
        caller is preferred where the budget allows it, never at the price of
        the run. Whether the node is to be decided again at once.
        """
        node = self._unsend(attempt, f"budget: {refusal.reason}")
        if refusal.waits:
            return False
        if attempt.routed.preferred and not node.thrifty and refusal.reason in _MONEY:
            node.thrifty = True
            return True
        self._block_node(node, "budget_exhausted", refusal.blocker().message)
        return False

    def seen_before(self, attempt: Attempt) -> None:
        """The budget knew the attempt already: it may have run. It is not launched again."""
        node = self._unsend(attempt, "the budget has seen it before")
        self._block_node(
            node,
            "uncertain_external_action",
            f"node '{attempt.node}': attempt {attempt.run.attempt} was dispatched before",
        )

    def short(self, attempt: Attempt) -> None:
        """No place would be left in the budget for the steps and reviews the run owes, or for
        the planner after a plan of readers (ADR 0025)."""
        writes = any(Role(one.role) in WRITING_ROLES for one in self.plan.nodes)
        owes = (
            "the steps and the reviews the run owes"
            if writes or not self.closing
            else "the steps the run owes and the planner after its readers"
        )
        node = self._unsend(attempt, f"no place would be left for {owes}")
        self._block_node(
            node,
            "budget_exhausted",
            f"node '{attempt.node}': the run would have no dispatch left for {owes}",
        )

    def abandon(self, attempt: Attempt, why: str) -> None:
        """An attempt of a round that ended before it was launched."""
        self._unsend(attempt, why)

    def lost(self, attempt: Attempt, why: str) -> None:
        """A launched attempt whose end cannot be known. It is never launched again."""
        key = attempt.run.agent_run_id
        if self.running.get(key) != attempt or key not in self.started:
            raise ValueError("an attempt that was not launched, or has ended")
        del self.running[key]
        self.unresolved.append(attempt)
        self._block_node(
            self.nodes[attempt.node],
            "uncertain_external_action",
            f"node '{attempt.node}': attempt {attempt.run.attempt}: {why}",
        )

    def stall(self) -> None:
        """Nothing runs and nothing could be given a place: waiting would wait for ever."""
        self._block(Blocker(code="budget_exhausted", message="no dispatch can be given a place"))

    def block(self, blocker: Blocker) -> None:
        """The run cannot go on: nothing more starts."""
        self._block(blocker)

    def blocked_by(self, refusal: BudgetRefused) -> None:
        """The budget refused the run's own required steps: nothing starts."""
        self._block(refusal.blocker())

    def cancel(self) -> None:
        """Nothing is started after this; waiting nodes are cancelled."""
        self.cancelled = True
        for node in self.nodes.values():
            if node.state == "waiting":
                node.state = "cancelled"

    def reassessed(self, risk: RiskLevel, terms: DispatchTerms | None) -> None:
        """A new risk: never lower, and kept at once. Work done by a model not qualified at it
        blocks the run.

        Without terms (the run cannot be refreshed now) the risk is kept and
        the work is judged at the next round, which is on terms or blocks.
        """
        if risk_rank(risk) > risk_rank(self.risk):
            self.risk = risk
        if terms is not None:
            self.terms = terms
            self._requalify()

    def _requalify(self) -> None:
        """Every success judged again at the risk known, on the terms of the last decision."""
        for node in self.nodes.values():
            for end in node.ends:
                if end.state == "succeeded":
                    self._qualified(node, end, self.terms)

    def _qualified(self, node: _Node, end: AgentRun, terms: DispatchTerms) -> None:
        if not _bears(terms, end) or not terms.qualified(
            end.model.registry_id, end.role, self.risk, None
        ):
            self._block_node(
                node,
                "missing_independent_review" if node.plan.id in self.reviews else "policy_denied",
                f"node '{node.plan.id}' was done by '{end.model.registry_id}', "
                f"which is not qualified as {end.role} at {self.risk}, or is another model now",
            )

    def _block_node(self, node: _Node, code: BlockerCode, message: str) -> None:
        node.state = "blocked"
        self._block(Blocker(code=code, message=message[:500]))

    def _block(self, blocker: Blocker) -> None:
        if blocker not in self.blockers:
            self.blockers.append(blocker)

    # --- the end -------------------------------------------------------------------------

    @property
    def done(self) -> bool:
        """Nothing runs, and nothing more will start."""
        if self.running:
            return False
        if self.cancelled or self.blockers:
            return True
        return all(node.state == "succeeded" for node in self.nodes.values()) or not self._ready()

    def _why(self) -> str:
        """Why the run owes its reviews, in the router's words."""
        if self.split:
            return "the plan is split, and owes a review"
        return f"the policy demands a review at {self.risk}"

    def _unreviewed(self) -> tuple[str, ...]:
        """The writers whose work the plan owes a review of that no review counts for.

        For each work owed a review (``contracts.plan.owed``: all of it, and each
        part's of a split plan), one review of it succeeded, in a node after
        exactly those writers, by a manufacturer that wrote none of it, by a
        model the registries still name as the one that did it and qualify as a
        reviewer at the risk known now. Of each node, only its last dispatch
        counts: an approval its next reading of the work did not give again is
        none. Of all the work, this is the review the gate counts.
        """
        left: set[str] = set()
        for work in owed(self.plan.nodes, self.demanded(self.terms)):
            made = {
                end.model.manufacturer
                for node_id in work
                for end in self.nodes[node_id].ends
                if end.state == "succeeded"
            }
            if not any(
                end.state == "succeeded"
                and self._approved(end)
                and end.model.manufacturer not in made
                and _bears(self.terms, end)
                and self.terms.qualified(end.model.registry_id, Role.REVIEWER, self.risk, None)
                for reviewer, covered in self.reviews.items()
                if covered == work
                for end in self.nodes[reviewer].ends[-1:]
            ):
                left |= work
        return tuple(node_id for node_id in self.nodes if node_id in left)

    def _approved(self, end: AgentRun) -> bool:
        """Whether a review's dispatch approved, as far as its opinion is read."""
        if self.opinion is None:
            return True
        opinion = self.opinion(end.agent_run_id)
        return opinion is not None and opinion.verdict == "approve"

    def finished(self) -> Finished:
        if self.running:
            raise ValueError("a plan with dispatches still running has not finished")
        if not self.blockers and not self.cancelled:
            if all(node.state == "succeeded" for node in self.nodes.values()):
                unreviewed = self._unreviewed()
                if unreviewed:
                    self._block(
                        Blocker(
                            code="missing_independent_review",
                            message=f"{self._why()} of the work of "
                            f"{listed(unreviewed)} by a manufacturer that wrote none of it, "
                            "which no review of the run is",
                        )
                    )
            else:
                self._block(Blocker(code="router_error", message="nodes left that cannot start"))
        state: Literal["completed", "blocked", "cancelled"] = (
            "blocked" if self.blockers else "cancelled" if self.cancelled else "completed"
        )
        return Finished(
            state,
            tuple(self.blockers),
            tuple(self.ends),
            tuple(self.attempts),
            tuple(self.unsent),
            tuple(self.unresolved),
        )


# --- carrying the decisions out ---------------------------------------------------------------


class Runner(Protocol):
    """Starts dispatches and gives back their ends. TCD-69 runs them in workspaces."""

    def start(self, attempt: Attempt) -> None: ...

    def wait(self) -> list[AgentRun]:
        """At least one end of a started dispatch, in the order the dispatches were started."""
        ...

    def cancel(self) -> None:
        """Ask every running dispatch to stop."""
        ...


#: The run's terms as they are at this moment (refreshed), or ``None``: it cannot go on.
Terms = Callable[[], DispatchTerms | None]


def drive(
    schedule: Schedule,
    runner: Runner,
    budgets: Budgets,
    terms: Terms,
    *,
    clock: Callable[[], datetime],
    cancelled: Callable[[], bool] = lambda: False,
    reassess: Callable[[AgentRun], RiskLevel | None] | None = None,
    refuse: Callable[[Attempt], Blocker | None] | None = None,
) -> Finished:
    """Carry a schedule out: refresh, decide, hold the budget, launch, take the ends.

    Before every round the money for each review the run owes (the policy
    demands it, or the plan is split) is kept back (``Budgets.keep``, at
    ``Schedule.reserves``, again when the policy changed: the run cannot
    afford its own reviews, and the work does not
    start). Each attempt of a round is launched only on the terms it was
    decided on (asked again before every attempt after the first: other terms
    give up the rest of the round, to be decided again, and none block), only
    while the run is not cancelled or blocked, and only with a place left in
    the budget for the first attempt of every other review owed (in the
    reservation's own transaction, under the policy in force). It is held in
    the budget (``Budgets.reserve``, with the route's reasons as the
    decision's record), marked launched, and handed to the runner. A hold
    whose run was cancelled before the launch is given back. A refusal that
    blocks, an attempt the budget holds already or a runner that cannot say
    whether it started one gives up the rest of the round; what was launched
    is waited for. An end is checked before the budget hears of it: one of no
    attempt launched blocks the run, and the others of its batch are taken. A
    runner that cannot give ends, or gives none, leaves what runs unresolved:
    its holds stay. ``reassess`` gives the risk of the work of an attempt once
    it has ended, if it was assessed again: it is kept at once. ``refuse``
    says why a held attempt may not be launched (a client that cannot be held
    to what the budget holds): its hold goes back unlaunched and the run blocks
    with that reason.
    """
    run_id = schedule.identity.run_id
    kept: dict[str, tuple[Decimal, str]] = {}

    def left(now: DispatchTerms) -> Decimal | None:
        try:
            account = budgets.account(run_id)
        except NoAccount:
            return None
        # The policy in force may have lowered the ceiling since the account last heard of it.
        # Past it, what costs nothing still fits: a dispatch that holds nothing is not refused.
        ceiling = min(account.ceiling_usd, now.policy.budget.max_cost_usd)
        return max(ceiling - account.committed, Decimal(0))

    schedule.left = left

    def stop() -> bool:
        if cancelled() and not schedule.cancelled:
            schedule.cancel()
            try:
                runner.cancel()
            except Exception as error:
                # What runs was not told to stop: its end cannot be counted on.
                for key, attempt in list(schedule.running.items()):
                    if key in schedule.started:
                        schedule.lost(
                            attempt,
                            f"the runner could not be asked to stop it ({type(error).__name__})",
                        )
        return schedule.cancelled or bool(schedule.blockers)

    while True:
        stop()
        now = terms()
        if now is not None and not schedule.cancelled and not schedule.blockers:
            # Who prefers the caller's manufacturer, priced before the reviews are kept for.
            schedule.afford(now)
            _keep(schedule, budgets, now, kept, clock)
        batch = schedule.next(now)
        #: A refusal left a node to be decided again at once (``Schedule.refused``).
        again = False
        for index, attempt in enumerate(batch):
            if stop():
                _abandon(schedule, batch[index:], "the run was cancelled or blocked first")
                break
            assert now is not None
            if index:
                fresh = terms()
                if fresh is None:
                    schedule.block(
                        Blocker(code="policy_denied", message="the run can no longer go on here")
                    )
                    _abandon(schedule, batch[index:], "the run can no longer go on here")
                    break
                if fresh != now:
                    _abandon(schedule, batch[index:], "the terms changed: decided again")
                    break
            owed = schedule.owed(now, attempt)
            # Held by the limits the route sized to the model, as it was priced by them.
            sized = attempt.routed.tokens
            assert sized is not None
            try:
                held = budgets.reserve(
                    run_id,
                    attempt.run,
                    now,
                    clock(),
                    input_tokens=sized.input,
                    output_tokens=sized.output,
                    required=attempt.required,
                    decision=attempt.decision,
                    replaces=attempt.replaces,
                    reasons=attempt.routed.reasons,
                    risk=attempt.risk,
                    owed=owed,
                )
            except BudgetRefused as refusal:
                account = refusal.account
                if refusal.reason == "agent_runs" and len(account.holds) < account.max_agent_runs:
                    # A place was left, but it is owed to a review.
                    schedule.short(attempt)
                else:
                    again = schedule.refused(attempt, refusal) or again
                if not refusal.waits:
                    _abandon(schedule, batch[index + 1 :], "the round was given up")
                    break
                continue
            except BudgetError:
                if budgets.account(run_id).hold(attempt.run.agent_run_id) is None:
                    raise
                # The budget holds this attempt already, under other terms.
                schedule.seen_before(attempt)
                _abandon(schedule, batch[index + 1 :], "the round was given up")
                break
            if held.outcome != "new":
                schedule.seen_before(attempt)
                _abandon(schedule, batch[index + 1 :], "the round was given up")
                break
            if stop():
                # Cancelled while it was being held: it is not launched, and its hold goes back.
                _release(budgets, attempt, clock)
                _abandon(schedule, batch[index:], "the run was cancelled before it was launched")
                break
            held_on = terms()
            if held_on != now:
                # The terms it was decided and held on are not the run's now.
                _release(budgets, attempt, clock)
                schedule.block(
                    Blocker(
                        code="policy_denied",
                        message="the run can no longer go on here"
                        if held_on is None
                        else "the run's terms changed while a dispatch was held: "
                        "it was not launched",
                    )
                )
                _abandon(schedule, batch[index:], "the terms changed before it was launched")
                break
            refused = None if refuse is None else refuse(attempt)
            if refused is not None:
                _release(budgets, attempt, clock, refused)
                schedule.block(refused)
                _abandon(schedule, batch[index:], "it was refused before it was launched")
                break
            # Its own reserve became its hold.
            kept.pop(attempt.node, None)
            budgets.launch(run_id, attempt.run.agent_run_id, clock())
            schedule.launched(attempt)
            try:
                runner.start(attempt)
            except Exception as error:
                schedule.lost(attempt, f"the runner could not start it ({type(error).__name__})")
                _abandon(schedule, batch[index + 1 :], "the round was given up")
                break
        if schedule.done:
            return schedule.finished()
        if not schedule.running:
            if again:
                continue
            schedule.stall()
            return schedule.finished()
        if any(key not in schedule.started for key in schedule.running):
            raise RuntimeError("the driver would wait for a dispatch it did not launch")
        try:
            ends = runner.wait()
        except Exception as error:
            for attempt in list(schedule.running.values()):
                schedule.lost(attempt, f"the runner gave no end ({type(error).__name__})")
            return schedule.finished()
        if not ends:
            for attempt in list(schedule.running.values()):
                schedule.lost(attempt, "the runner gave no end")
            return schedule.finished()
        taken = 0
        for agent_run in ends:
            try:
                schedule.check(agent_run)
            except ValueError as error:
                schedule.block(
                    Blocker(code="router_error", message=f"the runner gave an end: {error}")
                )
                continue
            budgets.settle(run_id, agent_run, clock())
            schedule.ended(agent_run)
            taken += 1
            if reassess is not None and agent_run.state == "succeeded":
                risk = reassess(agent_run)
                if risk is not None:
                    schedule.reassessed(risk, terms())
        if not taken:
            # Nothing it gave was an end of what runs: waiting again may wait for ever.
            for attempt in list(schedule.running.values()):
                schedule.lost(attempt, "the runner gave no end of it")
            return schedule.finished()


def _keep(
    schedule: Schedule,
    budgets: Budgets,
    terms: DispatchTerms,
    kept: dict[str, tuple[Decimal, str]],
    clock: Callable[[], datetime],
) -> None:
    """Keep back what each review still to come is expected to cost, as it is priced now.

    A reserve is kept again when its price or the policy changed: a lowered
    ceiling must still hold it before anything else starts. The changed ones
    are kept in one step, against what they all come to: one lowered makes
    room for one raised, whatever the order, and refused, none changes.
    """
    wanted = schedule.reserves(terms)
    if isinstance(wanted, Blocker):
        schedule.block(wanted)
        return
    changed = {
        node_id: usd
        for node_id, usd in wanted.items()
        if kept.get(node_id) != (usd, terms.policy.version)
    }
    if changed:
        try:
            budgets.keep_all(schedule.identity.run_id, changed, clock(), policy=terms.policy)
        except BudgetRefused as refusal:
            schedule.blocked_by(refusal)
            return
        kept.update((node_id, (usd, terms.policy.version)) for node_id, usd in changed.items())
    # What was charged since may have taken the money kept: free work does not start then.
    account = budgets.account(schedule.identity.run_id)
    if account.reserved > 0 and account.reserved > account.ceiling_usd - account.committed:
        schedule.block(
            Blocker(
                code="budget_exhausted",
                message=f"budget (required_reserve): ceiling {account.ceiling_usd} USD, counted "
                f"{account.committed} USD, kept for required steps {account.reserved} USD",
            )
        )


def _release(
    budgets: Budgets,
    attempt: Attempt,
    clock: Callable[[], datetime],
    refused: Blocker | None = None,
) -> None:
    """Give back the hold of an attempt that was never launched: cancelled or refused, untouched."""
    at = clock()
    ended = AgentRun.model_validate(
        {
            **attempt.run.model_dump(),
            # Cancelled either way: never launched, so its hold goes back (``Budgets.settle``).
            "state": "cancelled",
            "error": NormalizedError(
                code="cancelled", message="cancelled before it was launched", retryable=False
            )
            if refused is None
            else NormalizedError(code="policy_denied", message=refused.message, retryable=False),
            "finished_at": at,
        }
    )
    budgets.settle(attempt.run.run_id, ended, at)


def _bears(terms: DispatchTerms, end: AgentRun) -> bool:
    """Whether every registry of the terms still names, under the ID, the model that did the work.

    An ID is the operator's name: a qualification of its next bearer says
    nothing about the work of the last.
    """
    found = [terms.registry.get(end.model.registry_id)]
    if terms.in_force is not None:
        found.append(terms.in_force.get(end.model.registry_id))
    first = found[0]
    return (
        first is not None
        and (first.manufacturer, first.model, first.runtime_adapter)
        == (end.model.manufacturer, end.model.requested_model, end.model.runtime_adapter)
        and all(entry is not None and first.same_model(entry) for entry in found)
    )


def _rules(policy: EffectivePolicy) -> EffectivePolicy:
    """A policy without what may change under a run without changing its plan: the budget."""
    return policy.model_copy(update={"budget": None, "restricted_by": None})


def _abandon(schedule: Schedule, rest: Sequence[Attempt], why: str) -> None:
    for attempt in rest:
        schedule.abandon(attempt, why)


class Sequential:
    """A runner that runs each started dispatch when it is waited for, in start order.

    For replays and tests: the order of the ends, and so every decision, is
    the order of the starts. ``dispatch`` gives the end of one attempt.
    """

    def __init__(self, dispatch: Callable[[Attempt], AgentRun]) -> None:
        self._dispatch = dispatch
        self._started: list[Attempt] = []
        self.cancelled = False

    def start(self, attempt: Attempt) -> None:
        self._started.append(attempt)

    def wait(self) -> list[AgentRun]:
        started, self._started = self._started, []
        return [self._dispatch(attempt) for attempt in started]

    def cancel(self) -> None:
        self.cancelled = True
