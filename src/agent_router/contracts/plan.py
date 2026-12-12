"""Execution plan: a bounded DAG proposed by a planner and validated by the router.

Two documents, two authors:

* ``PlanProposal`` is what the planner model returns: nodes and their order.
* ``ExecutionPlan`` is what the router makes of it: the same nodes checked against
  the limits of the effective policy, with the router's routing proposal and cost
  estimate. ``ExecutionPlan.from_proposal`` is the one way from the first to the
  second.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Literal, Self

from pydantic import Field, model_validator

from .base import (
    Contract,
    Cost,
    LongText,
    Mode,
    PlanId,
    PolicyVersion,
    Role,
    RunId,
    ShortText,
    Slug,
    VersionedContract,
    is_relative_glob,
    unique,
)
from .project import EffectivePolicy
from .run import ROUTER_NODES

#: Plan node roles; classification and planning themselves are not plan nodes.
NodeRole = Literal["investigator", "implementer", "integrator", "reviewer"]


class PlanLimits(Contract):
    """Authoritative bounds taken from policy, never from the planner."""

    decided_by: Literal["policy"]
    policy_version: PolicyVersion
    max_nodes: int = Field(ge=1, le=64)
    max_depth: int = Field(ge=1, le=16)
    max_fan_out: int = Field(ge=1, le=16)
    max_parallel: int = Field(ge=1, le=16)
    max_retries: int = Field(ge=0, le=5)

    @classmethod
    def from_policy(cls, policy: EffectivePolicy) -> Self:
        return cls(
            decided_by="policy",
            policy_version=policy.version,
            max_nodes=policy.limits.max_nodes,
            max_depth=policy.limits.max_depth,
            max_fan_out=policy.limits.max_fan_out,
            max_parallel=policy.budget.max_parallel,
            max_retries=policy.limits.max_retries,
        )


class ProposedNode(Contract):
    """One unit of work as the planner describes it."""

    id: Slug
    role: NodeRole
    title: ShortText
    instructions: LongText
    depends_on: tuple[Slug, ...] = ()
    write_scope: tuple[str, ...] = ()
    capabilities: tuple[Slug, ...] = Field(
        default=(),
        description=(
            "Only capabilities the task's 'capabilities' lists for the node's role, and none "
            "when it lists none for it. A capability is not a tool: a node is given its role's "
            "tools whatever it asks for."
        ),
    )
    checks: tuple[Slug, ...] = ()

    @model_validator(mode="after")
    def _scope(self) -> Self:
        if not all(is_relative_glob(pattern) for pattern in self.write_scope):
            raise ValueError(f"node '{self.id}' has a write scope outside the repository")
        writes = Role(self.role) in (Role.IMPLEMENTER, Role.INTEGRATOR)
        if self.write_scope and not writes:
            raise ValueError(f"node '{self.id}' is read-only and cannot have a write scope")
        if writes and not self.write_scope:
            raise ValueError(f"node '{self.id}' modifies source and must declare its write scope")
        if not unique(self.depends_on) or self.id in self.depends_on:
            raise ValueError(f"node '{self.id}' has duplicate or self dependencies")
        if self.id in ROUTER_NODES:
            raise ValueError(f"node id '{self.id}' is reserved for the router's own steps")
        return self


def shape(nodes: Sequence[ProposedNode]) -> tuple[int, int]:
    """Depth and fan-out of a graph of nodes; raises ``ValueError`` when it is no DAG of them."""
    return _shape(nodes)


def _shape(nodes: Sequence[ProposedNode]) -> tuple[int, int]:
    """Depth and fan-out of the graph; raises when it is not a DAG over known nodes."""
    ids = tuple(node.id for node in nodes)
    if not unique(ids):
        raise ValueError("plan node ids must be unique")
    by_id = {node.id: node for node in nodes}
    dependents: dict[str, int] = dict.fromkeys(ids, 0)
    for node in nodes:
        for dependency in node.depends_on:
            if dependency not in by_id:
                raise ValueError(f"node '{node.id}' depends on unknown node '{dependency}'")
            dependents[dependency] += 1

    depth: dict[str, int] = {}
    visiting: set[str] = set()

    def visit(node_id: str) -> int:
        if node_id in depth:
            return depth[node_id]
        if node_id in visiting:
            raise ValueError("plan dependencies contain a cycle")
        visiting.add(node_id)
        longest = 1 + max((visit(dep) for dep in by_id[node_id].depends_on), default=0)
        visiting.discard(node_id)
        depth[node_id] = longest
        return longest

    roots = sum(1 for node in nodes if not node.depends_on)
    return max(visit(node_id) for node_id in by_id), max(roots, *dependents.values())


#: The roles whose nodes are the parts of a plan: what they leave is the run's change.
PART_ROLES = frozenset({"implementer", "integrator"})


def covered(nodes: Sequence[ProposedNode]) -> dict[str, frozenset[str]]:
    """For each review, the writers it depends on, transitively: the work it reviews."""
    by_id = {node.id: node for node in nodes}
    found: dict[str, frozenset[str]] = {}
    for node in nodes:
        if node.role != "reviewer":
            continue
        seen: set[str] = set()
        stack = list(node.depends_on)
        while stack:
            current = stack.pop()
            if current not in seen and current in by_id:
                seen.add(current)
                stack.extend(by_id[current].depends_on)
        found[node.id] = frozenset(node_id for node_id in seen if by_id[node_id].role in PART_ROLES)
    return found


def parts(nodes: Sequence[ProposedNode]) -> dict[str, frozenset[str]]:
    """For each part (a writer), its work as a review reads it: it and the writers it builds on.

    A writer that depends on another, directly or through any step, starts
    from the revision that holds the other's work.
    """
    by_id = {node.id: node for node in nodes}
    found: dict[str, frozenset[str]] = {}
    for node in nodes:
        if node.role not in PART_ROLES:
            continue
        seen: set[str] = set()
        stack = list(node.depends_on)
        while stack:
            current = stack.pop()
            if current not in seen and current in by_id:
                seen.add(current)
                stack.extend(by_id[current].depends_on)
        found[node.id] = frozenset(
            {node.id, *(node_id for node_id in seen if by_id[node_id].role in PART_ROLES)}
        )
    return found


def split(nodes: Sequence[ProposedNode]) -> bool:
    """Whether a plan splits its task: more than one part does the work (ADR 0022)."""
    return sum(node.role in PART_ROLES for node in nodes) > 1


def owed(nodes: Sequence[ProposedNode], demanded: bool) -> tuple[frozenset[str], ...]:
    """The work the plan's reviews must cover, each as the set of writers a review reads.

    A split plan owes a review of each part's work (the part and the writers it
    builds on) and one of all the work; a part whose work is all of it is
    reviewed by that one. A plan of one part owes one review of it when the
    policy demands one at the risk (``demanded``), and none otherwise. A plan
    with no part owes none. In the order of the plan, the whole last.
    """
    found = parts(nodes)
    if not found:
        return ()
    whole = frozenset(found)
    if not split(nodes):
        return (whole,) if demanded else ()
    each = [work for work in found.values() if work != whole]
    return (*dict.fromkeys(each), whole)


def unowed(
    nodes: Sequence[ProposedNode], demanded: bool, reviews: Mapping[str, frozenset[str]]
) -> tuple[frozenset[str], ...]:
    """The work a plan owes a review of (``owed``) that none of ``reviews`` covers exactly."""
    have = set(reviews.values())
    return tuple(work for work in owed(nodes, demanded) if work not in have)


def listed(ids: Iterable[str], most: int = 4) -> str:
    """Node IDs for a message, in order: the first ``most``, and how many more there are."""
    ordered = list(ids)
    shown = ", ".join(ordered[:most])
    return shown if len(ordered) <= most else f"{shown} and {len(ordered) - most} more"


def part_reviews(nodes: Sequence[ProposedNode]) -> dict[str, frozenset[str]]:
    """The reviews of a split plan that review one part's work, not all of it: by node.

    The review of all the work is the gate's review of the final diff; these
    are reviews of earlier revisions, each of the work it covers.
    """
    if not split(nodes):
        return {}
    whole = frozenset(parts(nodes))
    wanted = set(owed(nodes, demanded=True)) - {whole}
    return {node_id: work for node_id, work in covered(nodes).items() if work in wanted}


class PlanProposal(VersionedContract):
    """Planner output. A claim: it carries no limits, routing, cost or identifiers.

    Anything else a planner writes (a model to use, a budget, an approval, a
    statement that review is unnecessary) is an unknown field and does not validate.
    """

    nodes: tuple[ProposedNode, ...] = Field(min_length=1, max_length=64)
    rationale: LongText | None = None

    @model_validator(mode="after")
    def _dag(self) -> Self:
        _shape(self.nodes)
        return self


class NodeRouting(Contract):
    """The registry model the router would dispatch a node to.

    A proposal computed by router code from the registry and policy, shown in
    plan mode. It authorizes nothing: every dispatch is decided again when it
    happens, and may choose differently (quota, fallback, a reassessed risk).
    Without a model, ``reason`` says why none is available for the node.
    """

    proposed_by: Literal["router"]
    model: Slug | None = None
    manufacturer: Slug | None = None
    reason: ShortText

    @model_validator(mode="after")
    def _model_or_reason(self) -> Self:
        if (self.model is None) != (self.manufacturer is None):
            raise ValueError("a routing proposal names a registry model with its manufacturer")
        return self


class PlanNode(ProposedNode):
    """A proposed node with what the router adds to it."""

    routing: NodeRouting | None = None
    estimate: Cost | None = None


class PlanOrigin(Contract):
    """``direct`` is the deterministic single-worker path; ``model`` is planner output."""

    source: Literal["direct", "model"]
    model: Slug | None = None

    @model_validator(mode="after")
    def _model_named(self) -> Self:
        if (self.source == "model") != (self.model is not None):
            raise ValueError("a model-produced plan names its planner; a direct plan has none")
        return self


class ExecutionPlan(VersionedContract):
    """A plan describes work; it does not authorize it.

    A plan produced in plan mode may propose implementation nodes. Whether any
    node is dispatched is decided by the run's immutable mode and policy.
    """

    plan_id: PlanId
    run_id: RunId
    mode: Mode
    origin: PlanOrigin
    limits: PlanLimits
    nodes: tuple[PlanNode, ...] = Field(min_length=1)
    estimate: Cost

    @classmethod
    def from_proposal(
        cls,
        proposal: PlanProposal,
        *,
        plan_id: str,
        run_id: str,
        mode: Mode,
        planner: str,
        limits: PlanLimits,
        estimate: Cost,
        routing: Mapping[str, NodeRouting] | None = None,
        estimates: Mapping[str, Cost] | None = None,
    ) -> Self:
        """Validate a planner's proposal against the limits of the run's policy."""
        nodes = tuple(
            PlanNode(
                **node.model_dump(),
                routing=(routing or {}).get(node.id),
                estimate=(estimates or {}).get(node.id),
            )
            for node in proposal.nodes
        )
        return cls(
            contract_version="1",
            plan_id=plan_id,
            run_id=run_id,
            mode=mode,
            origin=PlanOrigin(source="model", model=planner),
            limits=limits,
            nodes=nodes,
            estimate=estimate,
        )

    @classmethod
    def direct(
        cls,
        node: ProposedNode,
        *,
        plan_id: str,
        run_id: str,
        mode: Mode,
        limits: PlanLimits,
        estimate: Cost,
        routing: NodeRouting | None = None,
    ) -> Self:
        """The single-worker path: one node the router writes itself, no planner."""
        return cls(
            contract_version="1",
            plan_id=plan_id,
            run_id=run_id,
            mode=mode,
            origin=PlanOrigin(source="direct"),
            limits=limits,
            nodes=(PlanNode(**node.model_dump(), routing=routing, estimate=estimate),),
            estimate=estimate,
        )

    @model_validator(mode="after")
    def _bounded_dag(self) -> Self:
        depth, fan_out = _shape(self.nodes)
        if len(self.nodes) > self.limits.max_nodes:
            raise ValueError("plan has more nodes than policy allows")
        if fan_out > self.limits.max_fan_out:
            raise ValueError("plan fan-out exceeds the policy limit")
        if depth > self.limits.max_depth:
            raise ValueError("plan depth exceeds the policy limit")
        if self.origin.source == "direct" and len(self.nodes) != 1:
            raise ValueError("a direct plan has exactly one node")
        return self
