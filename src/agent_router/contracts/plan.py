"""Execution plan: a bounded DAG proposed by a planner and validated by the router.

Two documents, two authors:

* ``PlanProposal`` is what the planner model returns: nodes and their order.
* ``ExecutionPlan`` is what the router makes of it: the same nodes checked against
  the limits of the effective policy, with the router's routing proposal and cost
  estimate. ``ExecutionPlan.from_proposal`` is the one way from the first to the
  second.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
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
    capabilities: tuple[Slug, ...] = ()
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
