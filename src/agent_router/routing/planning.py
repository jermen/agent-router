"""From an assessed request to an execution plan: written by the router, or by a qualified planner.

* **Direct.** A request assessed low, whose complexity is trivial or simple,
  and for which the policy demands no independent review at that risk, gets
  one implementer node the router writes itself (``ExecutionPlan.direct``),
  routed to the cheapest eligible worker, when its requirements ask for a
  change of the one file they name, as the commit has it (``_grounded``):
  that file is its write scope. Requirements that name none, or more, or
  something that may be a file and is not one, or that name a file as
  supporting material, are planned. The plan is assessed like any other, and a
  direct plan that is not low after all is planned instead. No planner is
  asked for a direct plan.
* **Planned.** Anything else is planned by a model qualified as a planner at
  the risk, that may see the context: the cheapest first, and a second only as
  a registered fallback of the first after it gave no usable plan (the rule a
  classifier is asked by, ``intake.classify``), decided on the run as it is
  refreshed then; without a refresh no second planner is asked. It is shown what the
  evaluation measured planners with (``evaluation.prompts``).

A plan is made from an assessment of the request that still stands under the
policy in force (``assess.current``); one that does not is assessed again
first (``stale_evidence``).

A proposal is a claim. Before it is a plan it must be a DAG within the
policy's limits (``ExecutionPlan.from_proposal``); every capability a node
asks for must be one the policy gives the role's tool profile; every node is
routed (or says why it cannot be); one attempt of every node must fit the
budget the run has (the lower of the policy's and the person's money, the
policy's number of dispatches). A review the policy demands at the risk,
which the plan does not have, is added by the router as a node of its own
(``review``) after every writer, and every review of a writer's work is given
the router's instructions, whether a review is demanded at the risk known yet
or not: the planner cannot plan it away or narrow it. Nodes are routed in a
stable order of their dependencies, writers away from the manufacturer kept
for their review (``route.side``); a plan whose reviews no one manufacturer
can do all of says so (``missing_independent_review``). The plan is then
assessed as a plan (``assess.reassess``, its subject ``plan_content``), and
made again at the risk it has, until the two agree. Nothing a planner writes
sets a model, a limit, a budget or the mode: they are not fields of a
proposal.

A plan made in plan mode is shown and dispatched by nobody (``Schedule``
refuses it).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal
from typing import Literal

from ..config.repository import GitError, files
from ..config.resolve import RunConfiguration
from ..contracts.base import (
    WRITING_ROLES,
    Complexity,
    Cost,
    RiskLevel,
    Role,
    UseMode,
    risk_rank,
)
from ..contracts.dispatch import DispatchTerms
from ..contracts.evaluation import EvalRequest
from ..contracts.identity import RunIdentity
from ..contracts.plan import ExecutionPlan, NodeRouting, PlanLimits, PlanProposal, ProposedNode
from ..contracts.project import EffectivePolicy
from ..contracts.redaction import redact
from ..contracts.result import Blocker
from ..contracts.risk import RiskAssessment, RiskSubject
from ..contracts.task import TaskContext, TaskRequest
from ..evaluation import prompts
from ..evaluation.subject import read_answer
from ..intake.assess import current, reassess
from ..intake.classify import Ask, Refresh, Unfit, fits, handed, shown
from ..intake.context import bound
from .route import Need, Routed, Tokens, allowed, route, side

#: The node the router adds when the policy demands a review the plan does not have.
REVIEW_NODE = "review"
#: What every review the policy demands is asked, whatever else the plan asks of it.
REVIEW_INSTRUCTIONS = "Review every change of this run against the whole task."
#: The title of the review the router adds.
REVIEW_TITLE = "Independent review of every change"
#: How many planners are asked at most.
TRIES = 2


@dataclass(frozen=True)
class Planned:
    """A plan, or why there is none; the routes it was priced by; every proposal turned down."""

    plan: ExecutionPlan | None
    routes: dict[str, Routed]
    blockers: tuple[Blocker, ...] = ()
    #: Each planner's proposal that was not taken, and why, in the router's words.
    rejected: tuple[tuple[str, str], ...] = ()
    #: The assessment of the plan itself (its subject ``plan_content``): its risk is the run's.
    assessment: RiskAssessment | None = None
    #: The policy the plan was assessed under: its rules bind the schedule (all but its budget).
    policy: EffectivePolicy | None = None
    #: The terms the plan was made and checked under, which may be newer than the ones it
    #: was asked under: it is offered only while they are the ones in force.
    terms: DispatchTerms | None = None


def plan_content(plan: ExecutionPlan) -> bytes:
    """A plan as it is assessed: its nodes as a planner would propose them, canonical JSON.

    What the router adds to a node (its routing, its estimate) is not part of
    it: the subject is the work, not who would do it.
    """
    fields = set(ProposedNode.model_fields)
    nodes = [node.model_dump(mode="json", include=fields) for node in plan.nodes]
    return json.dumps(
        {"nodes": nodes}, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()


def topological(nodes: Sequence[ProposedNode]) -> tuple[ProposedNode, ...]:
    """The nodes in the order of their dependencies; a tie goes to the order they are listed."""
    place = {node.id: index for index, node in enumerate(nodes)}
    left = {node.id: set(node.depends_on) for node in nodes}
    ordered: list[ProposedNode] = []
    while left:
        ready = sorted(
            (node_id for node_id, deps in left.items() if not deps), key=lambda one: place[one]
        )
        if not ready:
            raise ValueError("plan dependencies contain a cycle")
        first = ready[0]
        ordered.append(nodes[place[first]])
        del left[first]
        for deps in left.values():
            deps.discard(first)
    return tuple(ordered)


def reviewed(nodes: Sequence[ProposedNode]) -> dict[str, frozenset[str]]:
    """For each reviewer, the writers it depends on, transitively: the work it reviews."""
    by_id = {node.id: node for node in nodes}
    found: dict[str, frozenset[str]] = {}
    for node in nodes:
        if node.role != "reviewer":
            continue
        seen: set[str] = set()
        stack = list(node.depends_on)
        while stack:
            current_id = stack.pop()
            if current_id not in seen:
                seen.add(current_id)
                stack.extend(by_id[current_id].depends_on)
        found[node.id] = frozenset(
            node_id for node_id in seen if Role(by_id[node_id].role) in WRITING_ROLES
        )
    return found


def direct_path(assessment: RiskAssessment, policy_review: bool) -> bool:
    """Whether a request goes to one worker without a planner."""
    effective = assessment.effective
    return (
        effective.risk == RiskLevel.LOW
        and effective.complexity in (Complexity.TRIVIAL, Complexity.SIMPLE)
        and not policy_review
    )


def _id(prefix: str, *parts: str) -> str:
    return f"{prefix}_{hashlib.sha256(chr(0).join(parts).encode()).hexdigest()[:32]}"


def _cost(usd: Decimal | None, priced: bool) -> Cost:
    if usd is None:
        return Cost(basis="unknown")
    return Cost(basis="estimated", usd=usd) if priced else Cost(basis="subscription")


#: What may name a file: a leading dot is part of a name (``.notes``).
_WORD = re.compile(r"[\w.][\w./-]*")
#: A plain word, not part of a path or a name with an extension.
_PLAIN = re.compile(r"(?<![\w./-])[A-Za-z]+(?![\w/-]|\.\w)")
#: Words that ask for a named file to be changed.
_EDITS = frozenset(
    {
        "fix",
        "correct",
        "update",
        "edit",
        "change",
        "tidy",
        "rewrite",
        "reword",
        "amend",
        "remove",
        "add",
        "replace",
    }
)
#: Words that make what is named supporting material, or the target another file.
_SUPPORTING = frozenset(
    {
        "reference",
        "references",
        "use",
        "using",
        "based",
        "like",
        "according",
        "example",
        "template",
        "copy",
        "from",
        "see",
        "per",
        "following",
        "into",
        "new",
        "create",
    }
)


def _grounded(
    run: RunConfiguration, context: TaskContext, request: TaskRequest
) -> tuple[str, ...] | None:
    """The write scope of a direct plan: the one file the requirements change, or ``None``.

    The requirements are the request's text and every requirement the context
    assembled (a ticket's). They must ask for a change (``_EDITS``), say
    nothing that makes what they name supporting material or the target
    another file (``_SUPPORTING``), and name exactly one file the commit of
    the run has: by its path, or a file at the root by its name (``Makefile``),
    exactly or by the one name that differs only in case. Anything else that
    may be meant as a file (a path the commit does not have, a version such as
    ``2.4``, a directory at the root, a root file without its extension such as
    ``README``, a name that matches two files but for case), or a second file,
    leaves the target unresolved: a planner says what is changed.
    """
    texts = [item.text for item in context.items if item.purpose == "requirement"]
    if request.task.text:
        texts.append(redact(request.task.text)[0])
    words = {word.casefold() for text in texts for word in _PLAIN.findall(text)}
    if not words & _EDITS or words & _SUPPORTING:
        return None
    try:
        tracked = files(run.workspace.root, run.workspace.base_revision)
    except GitError:
        return None
    by_case: dict[str, list[str]] = {}
    for name in sorted(tracked):
        if "/" not in name:
            by_case.setdefault(name.casefold(), []).append(name)
    roots = {name.split("/", 1)[0].casefold() for name in tracked}
    stems = {
        name.split(".", 1)[0].casefold()
        for name in tracked
        if "/" not in name and not name.startswith(".")
    }
    named: set[str] = set()
    for text in texts:
        for raw in _WORD.findall(text):
            word = raw.rstrip(".")
            if not word:
                continue
            if word in tracked:
                named.add(word)
                continue
            found = by_case.get(word.casefold(), [])
            if len(found) == 1:
                named.add(found[0])
            elif found or "/" in word or "." in word or word.casefold() in roots | stems:
                return None
    return (named.pop(),) if len(named) == 1 else None


def _ceiling(run: RunConfiguration, request: TaskRequest) -> Decimal:
    ceiling = run.policy.budget.max_cost_usd
    if request.budget is not None:
        ceiling = min(ceiling, request.budget.max_cost_usd)
    return ceiling


def question(
    run: RunConfiguration, context: TaskContext, request: TaskRequest, you: str
) -> EvalRequest:
    """What a planner is shown: what a classifier is shown of the run, asked for a plan."""
    asked = shown(run, context, request, you)
    return asked.model_copy(
        update={
            "instructions": prompts.INSTRUCTIONS["planner"],
            "answer_schema": prompts.schema("planner"),
            "input": asked.input.model_copy(update={"role": "planner", "answer": "PlanProposal"}),
        }
    )


def read(answer: object, you: str) -> PlanProposal | None:
    """A planner's answer as a proposal, or ``None``."""
    if not isinstance(answer, str):
        return None
    try:
        document = json.loads(answer)
    except (ValueError, RecursionError):
        return None
    if not isinstance(document, dict):
        return None
    found = read_answer("planner", document, you)
    return None if found is None else found.plan


def _need(
    context: TaskContext,
    use_mode: UseMode,
    risk: RiskLevel,
    tokens: Tokens,
    consent: bool,
    role: Role,
    capabilities: tuple[str, ...] = (),
    *,
    replaces: str | None = None,
    independent_of: frozenset[str] = frozenset(),
    keep_for_review: str | None = None,
    review_capabilities: tuple[str, ...] = (),
) -> Need:
    return Need(
        role=role,
        risk=risk,
        sensitivity=context.eligibility.max_sensitivity,
        use_mode=use_mode,
        eligible=frozenset(context.eligibility.eligible_models),
        input_tokens=tokens.input,
        output_tokens=tokens.output,
        capabilities=capabilities,
        replaces=replaces,
        cause="failure" if replaces else None,
        consent=consent,
        independent_of=independent_of,
        keep_for_review=keep_for_review,
        review_capabilities=review_capabilities,
    )


def _instructed(node: ProposedNode) -> ProposedNode:
    """A review that counts for the one the policy demands, asked what the router asks of it."""
    if node.instructions.startswith(REVIEW_INSTRUCTIONS):
        return node
    room = 20_000 - len(REVIEW_INSTRUCTIONS) - 40
    also = node.instructions[:room]
    return node.model_copy(
        update={"instructions": f"{REVIEW_INSTRUCTIONS}\n\nThe plan also asks: {also}"}
    )


def _free(taken: set[str]) -> str:
    """The first ID of the router's review that no node of the plan has."""
    number = 1
    while (found := REVIEW_NODE if number == 1 else f"{REVIEW_NODE}-{number}") in taken:
        number += 1
    return found


def _with_review(proposal: PlanProposal, demanded: bool) -> PlanProposal:
    """The proposal with its reviews asked in full, and the review the policy demands.

    Every review of a writer's work is given the router's instructions, the
    planner's own after them, whether a review is demanded yet or not: the
    risk may be raised later, and the review then counts. A review after
    every writer is added if the policy demands one and the plan has none.
    """
    writers = {node.id for node in proposal.nodes if Role(node.role) in WRITING_ROLES}
    if not writers:
        return proposal
    of = reviewed(proposal.nodes)
    nodes = tuple(_instructed(node) if of.get(node.id) else node for node in proposal.nodes)
    if not demanded or any(writers <= covered for covered in of.values()):
        return proposal.model_copy(update={"nodes": nodes})
    review = ProposedNode(
        id=_free({node.id for node in proposal.nodes}),
        role="reviewer",
        title=REVIEW_TITLE,
        instructions=REVIEW_INSTRUCTIONS,
        depends_on=tuple(node.id for node in proposal.nodes if node.id in writers),
    )
    return proposal.model_copy(update={"nodes": (*nodes, review)})


def _routes(
    proposal: PlanProposal,
    terms: DispatchTerms,
    context: TaskContext,
    use_mode: UseMode,
    risk: RiskLevel,
    tokens: Tokens,
    consent: bool,
) -> dict[str, Routed]:
    """Every node routed in the order of its dependencies, whatever order it is listed in.

    When the policy demands a review, writers are routed away from the
    manufacturer kept for it (``route.side``), so that a reviewer independent
    of all of them is left; a reviewer is independent of every writer whose
    work it reviews. Without a side to keep, nodes are routed as they come and
    the reviews that cannot be routed say why.
    """
    nodes = topological(proposal.nodes)
    of = reviewed(proposal.nodes)
    demanded = terms.policy.controls(risk)[0]

    def need(
        node: ProposedNode,
        *,
        independent_of: frozenset[str] = frozenset(),
        keep_for_review: str | None = None,
        review_capabilities: tuple[str, ...] = (),
    ) -> Need:
        return _need(
            context,
            use_mode,
            risk,
            tokens,
            consent,
            Role(node.role),
            node.capabilities,
            independent_of=independent_of,
            keep_for_review=keep_for_review,
            review_capabilities=review_capabilities,
        )

    def wanted(writer: str) -> tuple[str, ...]:
        """What the reviews of a writer's work need."""
        found: dict[str, None] = {}
        for node in nodes:
            if writer in of.get(node.id, ()):
                found.update(dict.fromkeys(node.capabilities))
        return tuple(found)

    writers = [node for node in nodes if Role(node.role) in WRITING_ROLES]
    reviews = [node for node in nodes if of.get(node.id)]
    kept = None
    if demanded and writers and reviews:
        kept = side(
            terms,
            [need(node, review_capabilities=wanted(node.id)) for node in writers],
            [need(node) for node in reviews],
        )
    routes: dict[str, Routed] = {}
    if demanded and writers and reviews and kept is None:
        # The schedule keeps one manufacturer free for every review of the writers' work.
        for node in reviews:
            routes[node.id] = Routed(
                None,
                (),
                (),
                note="no one manufacturer is left to do every review of the writers' work "
                "with what each review needs, and of none of the writers",
            )
    for node in nodes:
        if node.id in routes:
            continue
        if Role(node.role) in WRITING_ROLES:
            routes[node.id] = route(
                terms,
                need(
                    node,
                    keep_for_review=kept.manufacturer if kept is not None else None,
                    review_capabilities=wanted(node.id),
                ),
            )
            continue
        independent: set[str] = set()
        for writer in of.get(node.id, ()):
            chosen = routes[writer].model
            entry = terms.registry.get(chosen) if chosen is not None else None
            if entry is not None:
                independent.add(entry.manufacturer)
        routes[node.id] = route(terms, need(node, independent_of=frozenset(independent)))
    return {node.id: routes[node.id] for node in proposal.nodes}


def _routing(routed: Routed, terms: DispatchTerms, added: bool) -> NodeRouting:
    if routed.model is None:
        return NodeRouting(proposed_by="router", reason=routed.why_not[:500])
    entry = terms.registry.get(routed.model)
    assert entry is not None
    reason = ", ".join(routed.reasons)
    if added:
        reason = f"added by the router: the policy demands an independent review; {reason}"
    return NodeRouting(
        proposed_by="router",
        model=entry.id,
        manufacturer=entry.manufacturer,
        reason=reason[:500],
    )


def _validated(
    proposal: PlanProposal,
    *,
    run: RunConfiguration,
    identity: RunIdentity,
    context: TaskContext,
    request: TaskRequest,
    use_mode: UseMode,
    risk: RiskLevel,
    tokens: Tokens,
    origin: tuple[Literal["direct"], None] | tuple[Literal["model"], str],
) -> tuple[ExecutionPlan | None, dict[str, Routed], str | None]:
    """The plan a proposal becomes, its routes, or why it is turned down."""
    terms = run.terms
    for node in proposal.nodes:
        beyond = sorted(set(node.capabilities) - allowed(run.policy, Role(node.role)))
        if beyond:
            return (
                None,
                {},
                f"node '{node.id}' asks for capabilities the policy does not give: {beyond}",
            )
    demanded = run.policy.controls(risk)[0]
    full = _with_review(proposal, demanded)
    places = run.policy.budget.max_agent_runs
    if len(full.nodes) > places:
        return (
            None,
            {},
            f"the plan has {len(full.nodes)} nodes; the budget allows {places} dispatches",
        )
    consent = request.budget is not None and request.budget.max_cost_usd > 0
    routes = _routes(full, terms, context, use_mode, risk, tokens, consent)
    added = {node.id for node in full.nodes} - {node.id for node in proposal.nodes}
    priced = any((routed.attempt_usd or 0) > 0 for routed in routes.values())
    total = sum((routed.attempt_usd or Decimal(0) for routed in routes.values()), Decimal(0))
    known = all(routed.attempt_usd is not None for routed in routes.values())
    ceiling = _ceiling(run, request)
    if total > ceiling:
        return (
            None,
            routes,
            f"one attempt of every node is estimated at {total} USD, over {ceiling}",
        )
    limits = PlanLimits.from_policy(run.policy)
    routing = {
        node_id: _routing(routed, terms, node_id in added) for node_id, routed in routes.items()
    }
    # A node no model can take has no price: its cost, and the plan's, is not known.
    estimates = {
        node_id: _cost(routed.attempt_usd, (routed.attempt_usd or 0) > 0)
        for node_id, routed in routes.items()
    }
    kind, planner = origin
    plan_id = _id("plan", identity.run_id, kind, planner or "", full.model_dump_json())
    try:
        if kind == "direct":
            (node,) = full.nodes
            plan = ExecutionPlan.direct(
                node,
                plan_id=plan_id,
                run_id=identity.run_id,
                mode=identity.mode,
                limits=limits,
                estimate=_cost(total if known else None, priced),
                routing=routing[node.id],
            )
        else:
            assert planner is not None
            plan = ExecutionPlan.from_proposal(
                full,
                plan_id=plan_id,
                run_id=identity.run_id,
                mode=identity.mode,
                planner=planner,
                limits=limits,
                estimate=_cost(total if known else None, priced),
                routing=routing,
                estimates=estimates,
            )
    except ValueError as invalid:
        return None, routes, str(invalid).splitlines()[0][:300]
    return plan, routes, None


def _unrouted(plan: ExecutionPlan, routes: dict[str, Routed]) -> tuple[Blocker, ...]:
    """A node no model can take blocks an execute run before anything starts."""
    if plan.mode != "execute":
        return ()
    roles = {node.id: node.role for node in plan.nodes}
    return tuple(
        Blocker(
            code="missing_independent_review"
            if roles[node_id] == "reviewer"
            else "no_eligible_model",
            message=f"node '{node_id}': {routed.why_not}"[:500],
        )
        for node_id, routed in routes.items()
        if routed.model is None
    )


@dataclass(frozen=True)
class _Settled:
    plan: ExecutionPlan | None
    routes: dict[str, Routed] = field(default_factory=dict)
    why: str | None = None
    assessment: RiskAssessment | None = None


def _settled(
    proposal: PlanProposal,
    *,
    run: RunConfiguration,
    identity: RunIdentity,
    context: TaskContext,
    request: TaskRequest,
    earlier: RiskAssessment,
    use_mode: UseMode,
    tokens: Tokens,
    origin: tuple[Literal["direct"], None] | tuple[Literal["model"], str],
    clock: Callable[[], datetime],
) -> _Settled:
    """The plan a proposal becomes at the risk it has as a plan, with that assessment.

    The proposal is made a plan at the risk known, the plan is assessed, and
    at a higher risk it is made again (its routes, the review it needs): until
    the plan's own assessment is the risk it was made at. A risk is never
    lowered, so this ends.
    """
    judged = earlier
    for _ in range(len(RiskLevel)):
        risk = RiskLevel(judged.effective.risk)
        plan, routes, why = _validated(
            proposal,
            run=run,
            identity=identity,
            context=context,
            request=request,
            use_mode=use_mode,
            risk=risk,
            tokens=tokens,
            origin=origin,
        )
        if plan is None:
            return _Settled(None, routes, why)
        judged = reassess(
            run,
            identity,
            request,
            judged,
            context,
            kind="plan",
            content=plan_content(plan),
            clock=clock,
        )
        if origin[0] == "direct" or risk_rank(RiskLevel(judged.effective.risk)) <= risk_rank(risk):
            # A direct plan is one node at the risk it was asked at, or it is not direct.
            return _Settled(plan, routes, None, judged)
    return _Settled(None, {}, "the plan's risk did not settle")


def _stale() -> Blocker:
    return Blocker(
        code="stale_evidence",
        message="the request was assessed under another policy than the one in force: "
        "it is assessed again before it is planned",
    )


def make_plan(
    run: RunConfiguration,
    identity: RunIdentity,
    context: TaskContext,
    request: TaskRequest,
    assessment: RiskAssessment,
    ask: Ask,
    *,
    use_mode: UseMode,
    tokens: Tokens,
    clock: Callable[[], datetime],
    refresh: Refresh | None = None,
    tries: int = TRIES,
) -> Planned:
    """The plan of a run. ``run`` is refreshed for it; ``ask`` asks a planner (never in direct).

    ``assessment`` is the request's (``assess.assess``). One that no longer
    stands under the policy in force (``assess.current``), now or when a
    second planner would be asked, gives no plan (``stale_evidence``): the
    request is assessed again first. ``refresh`` gives the run as it is before
    a second planner is asked, or ``None`` when it cannot go on. The plan
    comes with its own assessment (``Planned.assessment``), which a schedule
    is made from.

    Raises ``ValueError`` when the pin, identity, request and context are not of
    one run, or the assessment is of another run or subject.
    """
    bound(run, identity, request, context)
    if assessment.run_id != identity.run_id:
        raise ValueError("the assessment is of another run")
    if assessment.subject != RiskSubject(kind="request", digest=context.request_fingerprint):
        raise ValueError("the assessment is not of this request")
    if not 1 <= tries <= TRIES:
        raise ValueError(f"a plan asks one planner, or two: {tries}")
    if not current(run, context, assessment):
        return Planned(None, {}, (_stale(),))
    risk = RiskLevel(assessment.effective.risk)
    rejected: list[tuple[str, str]] = []
    scope = (
        _grounded(run, context, request)
        if direct_path(assessment, run.policy.controls(risk)[0])
        else None
    )
    if direct_path(assessment, run.policy.controls(risk)[0]) and scope is None:
        rejected.append(("router", "the requirements do not name the one file they change"))
    if scope is not None:
        node = ProposedNode(
            id="implement",
            role="implementer",
            title=f"Do what {request.task.jira_key or 'the request'} asks",
            instructions="Do what the request in the context asks, and nothing else.",
            write_scope=scope,
        )
        found = _settled(
            PlanProposal(contract_version="1", nodes=(node,)),
            run=run,
            identity=identity,
            context=context,
            request=request,
            earlier=assessment,
            use_mode=use_mode,
            tokens=tokens,
            origin=("direct", None),
            clock=clock,
        )
        if found.plan is None:
            blocker = Blocker(code="budget_exhausted", message=(found.why or "no plan")[:500])
            return Planned(None, found.routes, (blocker,))
        assert found.assessment is not None
        settled = RiskLevel(found.assessment.effective.risk)
        if direct_path(found.assessment, run.policy.controls(settled)[0]):
            return Planned(
                found.plan,
                found.routes,
                _unrouted(found.plan, found.routes),
                assessment=found.assessment,
                policy=run.policy,
                terms=run.terms,
            )
        # What the request names is not all it may change: a planner says what is.
        rejected.append(("router", f"the direct plan is assessed {settled.value}"))

    consent = request.budget is not None and request.budget.max_cost_usd > 0
    failed: str | None = None
    # A model its own question is too large for is passed over before it is chosen: it
    # was not asked, so it is no try and nothing falls back from it.
    unfit: frozenset[str] = frozenset()
    tried, fresh = 0, True
    while tried < tries:
        if not fresh:
            # The first may have taken a while, or have been passed over under terms newer
            # than the run's: the next is decided on the run as it is now.
            now = refresh() if refresh is not None else None
            if now is None:
                break
            bound(now, identity, request, context)
            run = now
            if not current(run, context, assessment):
                return Planned(None, {}, (_stale(),), tuple(rejected))
        fresh = False
        while True:
            need = _need(context, use_mode, risk, tokens, consent, Role.PLANNER, replaces=failed)
            planner = route(run.terms, replace(need, unfit=unfit))
            if planner.model is None:
                break
            asked = question(run, context, request, planner.model)
            assert planner.tokens is not None
            if not fits(asked, context) or handed(asked) <= planner.tokens.input:
                break
            # Every byte may be a token: more than the dispatch may read on this model.
            rejected.append((planner.model, "the question is more than it can be held to read"))
            unfit |= {planner.model}
        if planner.model is None:
            if failed is None:
                blocker = Blocker(
                    code="no_eligible_model", message=f"planner: {planner.why_not}"[:500]
                )
                return Planned(None, {}, (blocker,), tuple(rejected))
            break
        model = planner.model
        if not fits(asked, context):
            # Larger than the context's budget and the router's text: asked of nobody.
            rejected.append((model, "the question would show more than the bound"))
            break
        try:
            answer = ask(model, asked, failed)
        except Exception:
            answer = None
        if isinstance(answer, Unfit):
            rejected.append((model, "the question is more than it can be held to read"))
            unfit |= {model}
            continue
        tried += 1
        offered = read(answer, model)
        if offered is None:
            rejected.append((model, "no plan in the contract"))
            failed = model
            continue
        found = _settled(
            offered,
            run=run,
            identity=identity,
            context=context,
            request=request,
            earlier=assessment,
            use_mode=use_mode,
            tokens=tokens,
            origin=("model", model),
            clock=clock,
        )
        if found.plan is not None:
            return Planned(
                found.plan,
                found.routes,
                _unrouted(found.plan, found.routes),
                tuple(rejected),
                found.assessment,
                run.policy,
                run.terms,
            )
        rejected.append((model, found.why or "not a plan"))
        failed = model
    message = "; ".join(f"{model}: {why}" for model, why in rejected) or "no planner gave a plan"
    return Planned(
        None, {}, (Blocker(code="no_eligible_model", message=message[:500]),), tuple(rejected)
    )
