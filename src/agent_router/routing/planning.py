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
  asked for a direct plan. A direct plan is one step: it owes no review of a
  split (ADR 0022).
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
policy's number of dispatches). The reviews the plan owes and does not have
are added by the router as nodes of their own (``_with_review``, ADR 0022): a
plan split among several writers owes a review of each part's work
(``review-<part>``, after it) and one of all the work (``review``, after
those), whatever its risk; a plan of one writer owes one of its work while
the policy demands a review at the risk. Every review of a writer's work is
given the router's instructions, whether a review is owed at the risk known
yet or not: the planner cannot plan it away or narrow it. Nodes are routed in a
stable order of their dependencies, writers away from the manufacturers kept
for the reviews that may read them (``route.side``); a plan whose reviews
cannot each be kept a manufacturer says so (``missing_independent_review``). The plan is then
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
from typing import Literal, get_args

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
from ..contracts.evaluation import EvalInput, EvalRequest, RoleCapabilities
from ..contracts.identity import RunIdentity
from ..contracts.plan import (
    ExecutionPlan,
    NodeRole,
    NodeRouting,
    PlanLimits,
    PlanNode,
    PlanProposal,
    ProposedNode,
    covered,
    owed,
    parts,
    shape,
    split,
)
from ..contracts.project import EffectivePolicy
from ..contracts.redaction import redact
from ..contracts.result import Blocker, BlockerCode, RejectionReason
from ..contracts.risk import RiskAssessment, RiskSubject
from ..contracts.run import PLANNER_TRIES, REPLAN
from ..contracts.task import TaskContext, TaskRequest
from ..evaluation import prompts
from ..evaluation.subject import read_answer
from ..intake.assess import current, reassess
from ..intake.classify import (
    Ask,
    Declined,
    Purse,
    Refresh,
    Seen,
    Unfit,
    Unsent,
    fits,
    handed,
    shown,
)
from ..intake.context import bound
from .route import (
    SIDES,
    Need,
    Routed,
    Signals,
    Tokens,
    allowed,
    caller,
    route,
    side,
    tools_handed,
)

#: The node the router adds when the policy demands a review the plan does not have.
REVIEW_NODE = "review"
#: What every review the policy demands is asked, whatever else the plan asks of it.
REVIEW_INSTRUCTIONS = "Review every change of this run against the whole task."
#: The title of the review of all the work the router adds.
REVIEW_TITLE = "Independent review of every change"
#: The title of the review of one part's work the router adds to a split plan.
PART_TITLE = "Independent review of one part of the work"
#: How many planners are asked at most.
TRIES = PLANNER_TRIES


@dataclass(frozen=True)
class Planned:
    """A plan, or why there is none; the routes it was priced by; every proposal turned down."""

    plan: ExecutionPlan | None
    routes: dict[str, Routed]
    blockers: tuple[Blocker, ...] = ()
    #: Each planner's proposal that was not taken, and why, in the router's words: never a
    #: word of the proposal (ADR 0029).
    rejected: tuple[tuple[str, str], ...] = ()
    #: The assessment of the plan itself (its subject ``plan_content``): its risk is the run's.
    assessment: RiskAssessment | None = None
    #: The policy the plan was assessed under: its rules bind the schedule (all but its budget).
    policy: EffectivePolicy | None = None
    #: The terms the plan was made and checked under, which may be newer than the ones it
    #: was asked under: it is offered only while they are the ones in force.
    terms: DispatchTerms | None = None
    #: A planner asked again after an investigation proposed nothing to change: no plan is
    #: made of it, and the investigation's reports are the answer (ADR 0025).
    unchanged: bool = False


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
    return covered(nodes)


def downstream(nodes: Sequence[ProposedNode]) -> dict[str, frozenset[str]]:
    """For each node, the nodes that depend on it, transitively: they start after it ends."""
    after: dict[str, set[str]] = {node.id: set() for node in nodes}
    for node in topological(nodes):
        for dependency in node.depends_on:
            after[dependency].add(node.id)
    found: dict[str, frozenset[str]] = {}
    for node in reversed(topological(nodes)):
        found[node.id] = frozenset(after[node.id]).union(
            *(found[later] for later in after[node.id])
        )
    return found


def direct_path(assessment: RiskAssessment, policy_review: bool) -> bool:
    """Whether a request goes to one worker without a planner.

    A direct plan is one step: it owes a review only when the policy demands one
    at the risk (ADR 0022), and it has no node for one, so it is taken only
    when the policy demands none.
    """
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
    # A directory in no repository has its commits in the router's store, not below it.
    where = run.repository.path if run.directory and run.repository else run.workspace.root
    try:
        tracked = files(where, run.workspace.base_revision)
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
    # What each role may ask for, from the policy in force: a capability it does not give
    # turns the plan down (``_validated``, ADR 0029).
    given = tuple(
        RoleCapabilities(role=role, capabilities=tuple(sorted(allowed(run.policy, Role(role)))))
        for role in get_args(NodeRole)
    )
    return asked.model_copy(
        update={
            "instructions": prompts.INSTRUCTIONS["planner"],
            "answer_schema": prompts.schema("planner"),
            "input": EvalInput.parse(
                {
                    **asked.input.model_dump(mode="json"),
                    "role": "planner",
                    "answer": "PlanProposal",
                    "capabilities": [one.model_dump(mode="json") for one in given],
                }
            ),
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
    keep_for_review: frozenset[str] = frozenset(),
    review_capabilities: tuple[tuple[str, ...], ...] = (),
    prefer: str | None = None,
    reviewed: bool = False,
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
        prefer=prefer,
        reviewed=reviewed,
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


#: A node ID (``contracts.base.Slug``).
_SLUG = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def _named(writer: str, taken: set[str]) -> str:
    """The ID of the router's review of one writer's part: ``review-<writer>`` when it is free,
    otherwise the first free ``review-N``. Never the bare ``review``: that names a review of
    all the work."""
    wanted = f"{REVIEW_NODE}-{writer}"
    return wanted if _SLUG.match(wanted) and wanted not in taken else _free(taken | {REVIEW_NODE})


def _with_review(
    proposal: PlanProposal, demanded: bool, investigated: frozenset[str] = frozenset()
) -> PlanProposal:
    """The proposal with its reviews asked in full, and every review it owes (ADR 0022).

    Every review of a writer's work is given the router's instructions, the
    planner's own after them. The reviews the plan owes
    (``contracts.plan.owed``) and does not have are added: when it is split,
    one of each part's work, after that part, and one of all the work, after
    the reviews of the parts and every writer that has none of its own; when
    it is one step, one of its work while the policy demands it (``demanded``).
    A review the planner put after the same work counts: none is added twice.
    Every review of all the work comes after every review of a part's work,
    the planner's as much as the router's: where the plan does not order them
    already, it is put after them. The router's review of all the work is
    ``review`` when the plan has no node of that name. One step the policy does
    not have reviewed gets no review: a review the planner put after its work is
    taken out, and a step after that review follows what the review followed.
    No review is named as a node of the investigation the plan is made after
    (``investigated``, ADR 0025): a dispatch is named by its node.
    """
    writers = {node.id for node in proposal.nodes if Role(node.role) in WRITING_ROLES}
    if not writers:
        return proposal
    of = reviewed(proposal.nodes)
    if not split(proposal.nodes) and not demanded:
        return proposal.model_copy(
            update={"nodes": _without(proposal.nodes, {node_id for node_id, w in of.items() if w})}
        )
    nodes = list(_instructed(node) if of.get(node.id) else node for node in proposal.nodes)
    have = {work: node_id for node_id, work in of.items() if work}
    taken = {node.id for node in proposal.nodes} | investigated
    whole = frozenset(writers)
    work_of = parts(proposal.nodes)
    owing = owed(proposal.nodes, demanded)
    # The review of all the work keeps the bare name before a part's review falls back to a
    # numbered one.
    named_whole = have.get(whole)
    if named_whole is None and whole in owing:
        named_whole = _free(taken)
        taken.add(named_whole)
    reviews_of: dict[frozenset[str], str] = {}
    for work in owing:
        if work in have:
            reviews_of[work] = have[work]
            continue
        if work != whole:
            # One part's work: the part is the writer whose work it is, which comes last.
            (part,) = (writer for writer, its in work_of.items() if its == work)
            review = ProposedNode(
                id=_named(part, taken),
                role="reviewer",
                title=PART_TITLE,
                instructions=REVIEW_INSTRUCTIONS,
                depends_on=(part,),
            )
        else:
            # All the work, after each part was reviewed: a writer whose own work is not all
            # of it is followed through its review.
            separate = {
                writer
                for writer, work_of_writer in work_of.items()
                if work_of_writer != whole and work_of_writer in reviews_of
            }
            after = [
                reviews_of[work_of[node.id]] if node.id in separate else node.id
                for node in proposal.nodes
                if node.id in writers
            ]
            assert named_whole is not None
            review = ProposedNode(
                id=named_whole,
                role="reviewer",
                title=REVIEW_TITLE,
                instructions=REVIEW_INSTRUCTIONS,
                depends_on=_latest(nodes, list(dict.fromkeys(after))),
            )
        taken.add(review.id)
        reviews_of[work] = review.id
        nodes.append(review)
    return proposal.model_copy(update={"nodes": _ordered(nodes, whole, set(work_of.values()))})


def _before(nodes: Sequence[ProposedNode], node_id: str) -> set[str]:
    """Every node ``node_id`` comes after, directly or through others."""
    by_id = {node.id: node for node in nodes}
    seen: set[str] = set()
    stack = list(by_id[node_id].depends_on) if node_id in by_id else []
    while stack:
        current = stack.pop()
        if current not in seen and current in by_id:
            seen.add(current)
            stack.extend(by_id[current].depends_on)
    return seen


def _latest(nodes: Sequence[ProposedNode], ids: list[str]) -> tuple[str, ...]:
    """Of ``ids``, those no other of them comes after: a dependency on the rest adds no order,
    only fan-out."""
    earlier = set().union(*(_before(nodes, one) for one in ids)) if ids else set()
    return tuple(one for one in ids if one not in earlier)


def _ordered(
    nodes: list[ProposedNode], whole: frozenset[str], works: set[frozenset[str]]
) -> tuple[ProposedNode, ...]:
    """Each review of all the work after each review of a part's work (``works``).

    A part a review of it sends back is done again before all of it is read. An
    order the plan has, directly or through other steps, is kept as it is: a
    dependency is added only where it is missing. None of the reviews of a part
    comes after a review of all of it: what does reads all the work.
    """
    scope = reviewed(nodes)
    of_part = [node.id for node in nodes if scope.get(node.id, whole) in works - {whole}]
    of_all = [node.id for node in nodes if scope.get(node.id) == whole]

    # Those that come after others of them first: one put after the reviews of the parts is
    # then before the next, which needs no dependency of its own. Of the reviews missing, only
    # the latest of each chain: an earlier one is before it already.
    for node_id in sorted(of_all, key=lambda one: len(_before(nodes, one))):
        missing = _latest(nodes, [part for part in of_part if part not in _before(nodes, node_id)])
        if missing:
            at = next(index for index, node in enumerate(nodes) if node.id == node_id)
            nodes[at] = nodes[at].model_copy(
                update={"depends_on": (*nodes[at].depends_on, *missing)}
            )
    return tuple(nodes)


def _without(nodes: Sequence[ProposedNode], dropped: set[str]) -> tuple[ProposedNode, ...]:
    """The nodes but ``dropped``: a node after one of those follows what it followed."""
    by_id = {node.id: node for node in nodes}
    # What each dropped node followed, once: a join of many paths through dropped nodes is
    # not walked once for each.
    known: dict[str, tuple[str, ...]] = {}

    def through(node: ProposedNode) -> tuple[str, ...]:
        found: list[str] = []
        for dependency in node.depends_on:
            if dependency not in dropped:
                found.append(dependency)
                continue
            if dependency not in known:
                known[dependency] = tuple(dict.fromkeys(through(by_id[dependency])))
            found.extend(known[dependency])
        return tuple(found)

    return tuple(
        node.model_copy(update={"depends_on": tuple(dict.fromkeys(through(node)))})
        if set(node.depends_on) & dropped
        else node
        for node in nodes
        if node.id not in dropped
    )


def _routes(
    proposal: PlanProposal,
    terms: DispatchTerms,
    context: TaskContext,
    use_mode: UseMode,
    risk: RiskLevel,
    tokens: Tokens,
    consent: bool,
    prefer: str | None = None,
    signals: Signals | None = None,
    preferring: frozenset[str] | None = None,
) -> dict[str, Routed]:
    """Every node routed in the order of its dependencies, whatever order it is listed in.

    When the plan reviews its writers' work, writers are routed away from the
    manufacturer kept for the reviews (``route.side``), so that a reviewer
    independent of all of them is left, whether the policy demands the review
    or the plan asks for it; a reviewer is independent of every writer whose
    work it reviews. Without a side to keep, nodes are routed as they come and
    the reviews that cannot be routed say why. Every node but a review prefers
    the caller's manufacturer (``prefer``, ``route.caller``): of ``preferring``,
    when it is given. ``signals`` is what the run observed of its models so far:
    those it saw run out, and those it cannot launch here. A writer after every
    review (``downstream``) adds nothing a review reads: the side does not bind it.
    A split plan's reviews are owed whatever the risk (ADR 0022): its writers are
    priced with a review of their work, as under a policy that demands one, each
    review with what it needs. A review is routed after every writer, independent
    of each that may have ended before it starts (not one after it): as the
    schedule keeps the side and holds the reviews (``Schedule._side``).
    """
    seen = replace(signals or Signals(), running={})
    nodes = topological(proposal.nodes)
    of = reviewed(proposal.nodes)
    later = downstream(proposal.nodes)
    divided = split(proposal.nodes)
    demanded = divided or terms.policy.controls(risk)[0]

    def need(
        node: ProposedNode,
        *,
        independent_of: frozenset[str] = frozenset(),
        keep_for_review: frozenset[str] = frozenset(),
        review_capabilities: tuple[tuple[str, ...], ...] = (),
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
            prefer=prefer if preferring is None or node.id in preferring else None,
            reviewed=divided and Role(node.role) in WRITING_ROLES,
        )

    def wanted(writer: str) -> tuple[tuple[str, ...], ...]:
        """What each review of a writer's work needs: each may be another manufacturer's."""
        return tuple(
            dict.fromkeys(node.capabilities for node in nodes if writer in of.get(node.id, ()))
        )

    reviews = [node for node in nodes if of.get(node.id)]
    writers = [
        node
        for node in nodes
        if Role(node.role) in WRITING_ROLES
        and any(node.id not in later[review.id] for review in reviews)
    ]
    kept = None
    bounded: list[bool] = []
    if writers and reviews:
        kept = side(
            terms,
            [need(node, review_capabilities=wanted(node.id)) for node in writers],
            [need(node) for node in reviews],
            signals=seen,
            # A review reads every writer that may have ended before it starts.
            reads=[
                frozenset(
                    index
                    for index, review in enumerate(reviews)
                    if writer.id not in later[review.id]
                )
                for writer in writers
            ],
            bounded=bounded,
        )
    routes: dict[str, Routed] = {}
    if demanded and writers and reviews and kept is None:
        # The schedule keeps a manufacturer free for each review of the writers' work.
        note = (
            f"no way of keeping a manufacturer for every review of the writers' work was found "
            f"within the {SIDES} the search tries; one may exist"
            if bounded
            else "no one manufacturer is left to do every review of the writers' work "
            "with what each review needs, and of none of the writers it may read"
        )
        for node in reviews:
            routes[node.id] = Routed(None, (), (), note=note)
    # Every writer first: a review may read one that is not before it in the plan's order.
    for node in (*(n for n in nodes if n not in reviews), *reviews):
        if node.id in routes:
            continue
        if Role(node.role) in WRITING_ROLES:
            routes[node.id] = route(
                terms,
                need(
                    node,
                    keep_for_review=kept.away[writers.index(node)]
                    if kept is not None and node in writers
                    else frozenset(),
                    review_capabilities=wanted(node.id),
                ),
                seen,
            )
            continue
        independent: set[str] = set()
        for writer in nodes if of.get(node.id) else ():
            if Role(writer.role) not in WRITING_ROLES or writer.id in later[node.id]:
                continue
            chosen = routes[writer.id].model
            entry = terms.registry.get(chosen) if chosen is not None else None
            if entry is not None:
                independent.add(entry.manufacturer)
        routes[node.id] = route(terms, need(node, independent_of=frozenset(independent)), seen)
    return {node.id: routes[node.id] for node in proposal.nodes}


def _left(run: RunConfiguration, purse: Purse | None) -> Decimal | None:
    held = purse(run) if purse is not None else None
    return None if held is None else held[0]


def _dear(run: RunConfiguration, purse: Purse | None, routed: Routed) -> bool:
    """Whether a route would take money the run's known mandatory work needs (``purse``)."""
    held = purse(run) if purse is not None else None
    if held is None:
        return False
    left, mandatory = held
    return (routed.attempt_usd or Decimal(0)) > max(left - mandatory, Decimal(0))


def _affordable(
    proposal: PlanProposal,
    ceiling: Decimal,
    route_with: Callable[[frozenset[str] | None], dict[str, Routed]],
) -> dict[str, Routed]:
    """The routes that prefer the caller's manufacturer where the ceiling allows it.

    Every node prefers while one attempt of every node fits. Otherwise, from
    the cheapest routes, node by node in the order of their dependencies, each
    that prefers does so while all of it still fits: a node whose preference
    costs nothing more keeps it. When not even the cheapest fit, they are given.
    """
    routes = route_with(None)
    if _total(routes) <= ceiling:
        return routes
    chosen: frozenset[str] = frozenset()
    routes = route_with(chosen)
    if _total(routes) > ceiling:
        return routes
    for node in topological(proposal.nodes):
        if Role(node.role) is Role.REVIEWER:
            continue
        trial = route_with(chosen | {node.id})
        if _total(trial) <= ceiling:
            chosen, routes = chosen | {node.id}, trial
    return routes


def _total(routes: dict[str, Routed]) -> Decimal:
    """One attempt of every node, as the routes price them."""
    return sum((routed.attempt_usd or Decimal(0) for routed in routes.values()), Decimal(0))


#: Why the router added a review to a plan, by whether the plan is split.
ADDED = {
    True: "the plan is split: each part's work and all of it are reviewed",
    False: "the policy demands an independent review",
}


def _routing(routed: Routed, terms: DispatchTerms, added: str | None) -> NodeRouting:
    if routed.model is None:
        return NodeRouting(proposed_by="router", reason=routed.why_not[:500])
    entry = terms.registry.get(routed.model)
    assert entry is not None
    reason = ", ".join(routed.reasons)
    if added is not None:
        reason = f"added by the router: {added}; {reason}"
    return NodeRouting(
        proposed_by="router",
        model=entry.id,
        manufacturer=entry.manufacturer,
        reason=reason[:500],
    )


#: The dispatches an executed plan's run makes after its nodes. With a writer, its final diff
#: is assessed by a classifier (``reassess``), and the gate decides at that risk (ADR 0022). A
#: plan of readers alone makes no diff: a second planner is shown what they reported, and plans
#: the change or leaves their reports as the answer (ADR 0025).
CLOSING = 1


def closing(nodes: Sequence[PlanNode] | Sequence[ProposedNode]) -> int:
    """The dispatches a run of these nodes makes after them (``CLOSING``): the assessment of
    their final diff when one of them writes (ADR 0022), the planner asked again after them when
    none does (ADR 0025). A plan made after an investigation always writes: a proposal that does
    not is never carried out (``Planned.unchanged``), so no third planner is ever counted."""
    return CLOSING


#: The reasons that are the budget's: the run has not the dispatches the plan takes
#: (``budget_exhausted``).
_SHORT: frozenset[RejectionReason] = frozenset(
    {"more_nodes_than_the_budget", "more_dispatches_than_left"}
)


@dataclass(frozen=True)
class Rejection:
    """Why the router did not take a planner's answer (ADR 0029): one of its own codes, and
    ``why`` in its own words. Nothing of what the answer says is in either: a node's ID or
    title and a capability's name are the planner's words, and only how many there were is
    said."""

    reason: RejectionReason
    why: str
    #: How many nodes the answer proposed; 0 when it is no plan.
    nodes: int = 0
    #: How many of them the reason is about; 0 when it is about the answer as a whole.
    at_fault: int = 0
    #: How many capabilities its nodes ask for that the policy does not give their roles.
    capabilities: int = 0


#: An answer that is no plan in the contract: not JSON, not valid for the schema, or not a
#: graph of nodes (a dependency on no node, a cycle, an ID twice or the router's own).
NOT_A_PLAN = Rejection("not_a_plan", "its answer is no plan in the contract")

#: Told of each answer of a planner the router did not take, with the model that gave it,
#: when it is turned down and before another planner is asked.
TurnedDown = Callable[[str, Rejection], None]


def _split_edits(proposal: PlanProposal) -> str | None:
    """Why a plan changes files in more than one step, or ``None``.

    In a directory in no repository (``RunConfiguration.one_step``), a plan
    that has a writer has that one writer and nothing else but reviews of its
    work, each after it: work split among nodes has no history there to be
    brought together in. A plan of readers alone, a text answer, may be split
    as anywhere (ADR 0024).
    """
    writers = [node.id for node in proposal.nodes if Role(node.role) in WRITING_ROLES]
    others = [
        node.id
        for node in proposal.nodes
        if node.id not in writers and Role(node.role) is not Role.REVIEWER
    ]
    if len(writers) > 1 or (writers and others):
        return (
            "in a directory in no repository files are changed in one step, and this plan "
            f"has {len(writers)} writer(s) and {len(others)} other step(s); make it a repository "
            "to split the work"
        )
    if writers:
        needs = {node.id: node.depends_on for node in proposal.nodes}

        def after(node: str, seen: set[str]) -> bool:
            # Whether the node depends on the writer, through any of its dependencies.
            if node in seen:
                return False
            seen.add(node)
            return any(dep == writers[0] or after(dep, seen) for dep in needs.get(node, ()))

        early = [n.id for n in proposal.nodes if n.id != writers[0] and not after(n.id, set())]
        if early:
            return (
                "in a directory in no repository files are changed in one step, and a review "
                "of it comes after it; this plan has review(s) that do not wait for the writer"
            )
    return None


def _not_given(proposal: PlanProposal, policy: EffectivePolicy) -> Rejection | None:
    """Why a proposal whose nodes ask for capabilities the policy does not give their roles is
    turned down whole (ADR 0029), or ``None``. Every node is looked at, so the record says how
    many ask for what: by count alone, as the names are the planner's."""
    beyond = [set(node.capabilities) - allowed(policy, Role(node.role)) for node in proposal.nodes]
    if not any(beyond):
        return None
    proposed = len(proposal.nodes)
    at_fault = sum(1 for one in beyond if one)
    names = len(set().union(*beyond))
    return Rejection(
        "capability_not_given",
        f"{at_fault} of its {proposed} nodes ask for capabilities the policy does not "
        f"give their role ({names} not given)",
        nodes=proposed,
        at_fault=at_fault,
        capabilities=names,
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
    signals: Signals | None = None,
    left: Decimal | None = None,
    places: int | None = None,
    investigated: frozenset[str] = frozenset(),
) -> tuple[ExecutionPlan | None, dict[str, Routed], Rejection | None]:
    """The plan a proposal becomes, its routes, or why it is turned down.

    ``left`` is what the run may still spend, when the router's own questions
    already spent some of the ceiling; ``places`` the dispatches it may still
    make, when they already took some: an executed plan needs one for each node,
    and one for the assessment of its final diff when it has a writer, or for the
    planner after its readers when it has none (``closing``). ``investigated``
    are the IDs of the nodes of the investigation the plan is made after, which
    no review the router adds takes. A plan that is only returned is not held to
    them: a run that executes it has its own."""
    terms = run.terms
    proposed = len(proposal.nodes)
    not_given = _not_given(proposal, run.policy)
    if not_given is not None:
        return None, {}, not_given
    if run.one_step:
        split_up = _split_edits(proposal)
        if split_up is not None:
            return None, {}, Rejection("split_outside_a_repository", split_up, nodes=proposed)
    demanded = run.policy.controls(risk)[0]
    full = _with_review(proposal, demanded, investigated)
    allows = run.policy.budget.max_agent_runs
    if len(full.nodes) > allows:
        # More than the whole budget, as much as more than what is left, is the budget's.
        return (
            None,
            {},
            Rejection(
                "more_nodes_than_the_budget",
                f"the plan has {len(full.nodes)} nodes; the budget allows {allows} dispatches",
                nodes=proposed,
            ),
        )
    after = closing(full.nodes)
    if places is not None and identity.mode == "execute" and len(full.nodes) + after > places:
        writes = any(Role(node.role) in WRITING_ROLES for node in full.nodes)
        diff = (
            ""
            if not after
            else ", and its final diff one assessment"
            if writes
            else ", and the planner after its readers one dispatch"
        )
        return (
            None,
            {},
            Rejection(
                "more_dispatches_than_left",
                f"the plan has {len(full.nodes)} nodes{diff}; the run has {max(places, 0)} of "
                f"the {allows} dispatches the budget allows left",
                nodes=proposed,
            ),
        )
    consent = request.budget is not None and request.budget.max_cost_usd > 0
    prefer = caller(request)
    ceiling = _ceiling(run, request) if left is None else min(_ceiling(run, request), left)
    # The caller's manufacturer is preferred where the budget allows it, never at the price of
    # the plan (``_affordable``).
    routes = _affordable(
        full,
        ceiling,
        lambda preferring: _routes(
            full, terms, context, use_mode, risk, tokens, consent, prefer, signals, preferring
        ),
    )
    added = {node.id for node in full.nodes} - {node.id for node in proposal.nodes}
    priced = any((routed.attempt_usd or 0) > 0 for routed in routes.values())
    total = _total(routes)
    known = all(routed.attempt_usd is not None for routed in routes.values())
    if total > ceiling:
        return (
            None,
            routes,
            Rejection(
                "over_the_ceiling",
                f"one attempt of every node is estimated at {total} USD, over {ceiling}",
                nodes=proposed,
            ),
        )
    limits = PlanLimits.from_policy(run.policy)
    try:
        depth, fan_out = shape(full.nodes)
    except ValueError:
        return None, routes, NOT_A_PLAN
    if (
        len(full.nodes) > limits.max_nodes
        or fan_out > limits.max_fan_out
        or depth > limits.max_depth
    ):
        return (
            None,
            routes,
            Rejection(
                "over_the_plan_limits",
                f"the plan has {len(full.nodes)} nodes, a fan-out of {fan_out} and a depth of "
                f"{depth}; the policy allows {limits.max_nodes}, {limits.max_fan_out} and "
                f"{limits.max_depth}",
                nodes=proposed,
            ),
        )
    why = ADDED[split(full.nodes)]
    routing = {
        node_id: _routing(routed, terms, why if node_id in added else None)
        for node_id, routed in routes.items()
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
    except ValueError:
        # What the contract says of it may quote the planner: the router's words alone.
        return None, routes, NOT_A_PLAN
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
    why: Rejection | None = None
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
    signals: Signals | None = None,
    left: Decimal | None = None,
    places: int | None = None,
    investigated: frozenset[str] = frozenset(),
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
            signals=signals,
            left=left,
            places=places,
            investigated=investigated,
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
    return _Settled(
        None,
        {},
        Rejection("risk_unsettled", "the plan's risk did not settle", nodes=len(proposal.nodes)),
    )


def _apart(proposal: PlanProposal, taken: frozenset[str]) -> PlanProposal:
    """The proposal with each node named in ``taken`` (a node that already ran, or the planner
    asked again, ``REPLAN``) renamed to the first free ``<id>-N``, the nodes that depend on it
    following it (ADR 0025): a dispatch is named by its node. The planner's words are
    unchanged."""
    if not taken or not {node.id for node in proposal.nodes} & taken:
        return proposal
    used = set(taken) | {node.id for node in proposal.nodes}
    renamed: dict[str, str] = {}
    for node in proposal.nodes:
        if node.id not in taken:
            continue
        number = 2
        while True:
            suffix = f"-{number}"
            name = f"{node.id[: 64 - len(suffix)]}{suffix}"
            if name not in used:
                break
            number += 1
        used.add(name)
        renamed[node.id] = name
    nodes = tuple(
        node.model_copy(
            update={
                "id": renamed.get(node.id, node.id),
                "depends_on": tuple(renamed.get(one, one) for one in node.depends_on),
            }
        )
        for node in proposal.nodes
    )
    return proposal.model_copy(update={"nodes": nodes})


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
    seen: Seen | None = None,
    purse: Purse | None = None,
    places: Callable[[RunConfiguration], int | None] | None = None,
    investigation: ExecutionPlan | None = None,
    reached: RiskAssessment | None = None,
    turned_down: TurnedDown | None = None,
) -> Planned:
    """The plan of a run. ``run`` is refreshed for it; ``ask`` asks a planner (never in direct).

    ``assessment`` is the request's (``assess.assess``). One that no longer
    stands under the policy in force (``assess.current``), now or when a
    second planner would be asked, gives no plan (``stale_evidence``): the
    request is assessed again first. ``refresh`` gives the run as it is before
    a second planner is asked, or ``None`` when it cannot go on. The plan
    comes with its own assessment (``Planned.assessment``), which a schedule
    is made from.

    A planner the run saw run out of quota or cannot launch here (``seen``),
    or one the asker did not send the question to (``UNSENT``), is passed
    over: it is no try, and the next is routed as if it had not been one, on
    the run refreshed when ``refresh`` is given. When the asker says the run
    may send no question at all (``Declined``), nothing more is asked and its
    blocker is the plan's. When no planner is left and one was not sent for want
    of money, the budget's blocker is the plan's (``budget_exhausted``).

    ``purse`` is what the run may still spend and what its mandatory work needs
    at least: the plan's routes fit in the first, and a planner of the caller's
    manufacturer whose question would take what the work needs is not
    preferred. ``places`` is how many dispatches the run may still make: an
    executed plan of more nodes than that, with the assessment of its final
    diff, is turned down before any of them starts; when no other plan is
    left, the blocker is the budget's (``budget_exhausted``).

    ``investigation`` is the plan of readers the run carried out before it plans
    again (ADR 0025), whose reports ``context`` holds: a planner is asked, never
    the direct path; a node it proposes with the ID of one of the investigation's
    is renamed (``_apart``), and no review the router adds takes one. A proposal
    without a writer is no plan to carry out: ``unchanged``, nothing of it routed
    or priced, so no third planner is ever counted (``closing``). ``reached``
    is the risk the run reached before: the plan is made and assessed from it,
    never lower.

    Raises ``ValueError`` when the pin, identity, request and context are not of
    one run, or the assessment is of another run or subject.

    ``turned_down`` is told of each planner's answer the router does not take,
    with why in its own codes and words (``Rejection``), before another planner
    is asked: the caller records it (ADR 0029). ``Planned.rejected`` and the
    blocker say the same words, never the planner's.
    """
    bound(run, identity, request, context)
    if assessment.run_id != identity.run_id:
        raise ValueError("the assessment is of another run")
    if reached is not None and reached.run_id != identity.run_id:
        raise ValueError("the risk reached is of another run")
    if investigation is not None and investigation.run_id != identity.run_id:
        raise ValueError("the investigation is of another run")
    again = investigation is not None
    investigated = (
        frozenset(node.id for node in investigation.nodes) if investigation else frozenset()
    )
    # Neither a node that already ran nor the planner asked again names a node of the plan.
    taken = investigated | {REPLAN}
    floor = reached or assessment
    if assessment.subject != RiskSubject(kind="request", digest=context.request_fingerprint):
        raise ValueError("the assessment is not of this request")
    if not 1 <= tries <= TRIES:
        raise ValueError(f"a plan asks one planner, or two: {tries}")
    if not current(run, context, assessment):
        return Planned(None, {}, (_stale(),))
    risk = RiskLevel(floor.effective.risk)
    rejected: list[tuple[str, str]] = []
    short = False
    direct = not again and direct_path(assessment, run.policy.controls(risk)[0])
    scope = _grounded(run, context, request) if direct else None
    if direct and scope is None:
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
            signals=seen(run.terms) if seen is not None else None,
            left=_left(run, purse),
            places=places(run) if places is not None else None,
        )
        if found.plan is None:
            said = found.why.why if found.why is not None else "no plan"
            blocker = Blocker(code="budget_exhausted", message=said[:500])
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
    #: Planners the asker did not send the question to: passed over, no try.
    unsent: frozenset[str] = frozenset()
    #: The budget's word on the last planner it had no money for.
    priced: Blocker | None = None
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
        if tried > run.policy.limits.max_retries:
            # The policy's retries bound a planner's attempts as any node's: none past them.
            rejected.append(("router", "the policy allows no other planner to be asked"))
            break
        fresh = False
        while True:
            need = _need(
                context,
                use_mode,
                risk,
                tokens,
                consent,
                Role.PLANNER,
                replaces=failed,
                prefer=caller(request),
            )
            observed = seen(run.terms) if seen is not None else Signals()
            signals = replace(observed, unlaunchable=observed.unlaunchable | unsent)
            planner = route(run.terms, replace(need, unfit=unfit), signals)
            if planner.preferred and _dear(run, purse, planner):
                # The caller's planner would take money the run's mandatory work needs.
                planner = route(run.terms, replace(need, unfit=unfit, prefer=None), signals)
            if planner.model is None:
                break
            asked = question(run, context, request, planner.model)
            assert planner.tokens is not None
            chosen = run.terms.registry.get(planner.model)
            assert chosen is not None
            # The question and what its client is handed for the run's tools (ADR 0029).
            reads = handed(asked) + tools_handed(run.terms, chosen, Role.PLANNER)
            if not fits(asked, context) or reads <= planner.tokens.input:
                break
            # Every byte may be a token: more than the dispatch may read on this model.
            rejected.append((planner.model, "the question is more than it can be held to read"))
            unfit |= {planner.model}
        if planner.model is None:
            if failed is None:
                # Every planner left was passed over; one for want of money says so.
                blocker = priced or Blocker(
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
            answer = ask(model, asked, failed, reasons=planner.reasons)
        except Exception:
            answer = None
        if isinstance(answer, Unfit):
            rejected.append((model, "the question is more than it can be held to read"))
            unfit |= {model}
            continue
        if isinstance(answer, Declined):
            # No model can be given a place: another planner would be refused alike.
            return Planned(None, {}, (answer.blocker,), tuple(rejected))
        if isinstance(answer, Unsent):
            # Nothing ran. The next is chosen on the run as it is now, when it can be asked.
            if answer.blocker is not None:
                priced = answer.blocker
                rejected.append((model, "not sent: the budget has no money for it"))
            else:
                rejected.append((model, "not sent: it cannot be launched or held here"))
            unsent |= {model}
            fresh = refresh is None
            continue
        tried += 1
        offered = read(answer, model)
        if offered is None:
            rejected.append((model, NOT_A_PLAN.why))
            if turned_down is not None:
                turned_down(model, NOT_A_PLAN)
            failed = model
            continue
        readers_only = not any(Role(node.role) in WRITING_ROLES for node in offered.nodes)
        not_given = _not_given(offered, run.policy) if again and readers_only else None
        if not_given is not None:
            # A reader that asks for what its role is not given turns the answer down like any
            # other plan's node (ADR 0029): it is no "unchanged".
            rejected.append((model, not_given.why))
            if turned_down is not None:
                turned_down(model, not_given)
            failed = model
            continue
        if again and readers_only:
            # Shown the reports, it changes nothing: they answer, and its readers never run,
            # so nothing of theirs is routed, priced or held to the run's places.
            return Planned(None, {}, (), tuple(rejected), unchanged=True)
        found = _settled(
            _apart(offered, taken),
            run=run,
            identity=identity,
            context=context,
            request=request,
            earlier=floor,
            use_mode=use_mode,
            tokens=tokens,
            origin=("model", model),
            clock=clock,
            signals=seen(run.terms) if seen is not None else None,
            left=_left(run, purse),
            places=places(run) if places is not None else None,
            investigated=investigated,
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
        why = found.why or NOT_A_PLAN
        rejected.append((model, why.why))
        if turned_down is not None:
            turned_down(model, why)
        short = short or why.reason in _SHORT
        failed = model
    message = "; ".join(f"{model}: {why}" for model, why in rejected) or "no planner gave a plan"
    # A plan the run had no dispatches for: the budget is why there is none.
    code: BlockerCode = "budget_exhausted" if short else "no_eligible_model"
    return Planned(None, {}, (Blocker(code=code, message=message[:500]),), tuple(rejected))
