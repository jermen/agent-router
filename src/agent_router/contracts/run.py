"""One dispatch of a runtime adapter for one plan node."""

from __future__ import annotations

import json
from typing import Any, Literal, Self

from pydantic import Field, model_validator

from .base import (
    MAX_ATTEMPTS,
    SINGLE_CHARGE_LIMIT,
    WRITING_ROLES,
    AgentRunId,
    Contract,
    Cost,
    Revision,
    Role,
    RunId,
    ShortText,
    Slug,
    Timestamp,
    UseMode,
    VersionedContract,
    text_digest,
)
from .evidence import ArtifactRef
from .identity import Lineage

ErrorCode = Literal[
    "timeout",
    "cancelled",
    "interrupted",
    "quota_exhausted",
    "rate_limited",
    "auth_failed",
    "runtime_missing",
    "malformed_output",
    "model_mismatch",
    "policy_denied",
    "tool_denied",
    "budget_exceeded",
    "internal",
]

#: MCP tool profile for each role. No child profile can submit router tasks.
PROFILE_FOR_ROLE: dict[Role, str] = {
    Role.CLASSIFIER: "classifier",
    Role.PLANNER: "planner",
    Role.INVESTIGATOR: "reviewer",
    Role.REVIEWER: "reviewer",
    Role.IMPLEMENTER: "worker",
    Role.INTEGRATOR: "worker",
}


#: Dispatches the router makes for its own steps. Everything else is a plan node.
ROUTER_NODES: dict[str, Role] = {
    "classify": Role.CLASSIFIER,
    "reassess": Role.CLASSIFIER,
    "plan": Role.PLANNER,
}
#: The planner asked again after a plan of readers, shown what they reported (ADR 0025): its
#: attempts are its own, never a retry or fallback of ``plan``'s. It is the router's node only as
#: a planner's dispatch. A plan made before ADR 0025 may have a node of that name, which stays the
#: plan's; planning renames a node a planner proposes under it (``planning._apart``).
REPLAN = "replan"
#: How many planners one planning stage asks at most (``routing.planning.TRIES``): the first,
#: and a registered fallback of it.
PLANNER_TRIES = 2


def router_role(node: str, role: Role) -> Role | None:
    """The role ``node`` has as one of the router's own nodes, for a dispatch in ``role``;
    ``None`` when it is a node of a plan."""
    if node == REPLAN:
        return Role.PLANNER if role is Role.PLANNER else None
    return ROUTER_NODES.get(node)


class ModelBinding(Contract):
    """Requested registry model and the model the runtime actually reported."""

    registry_id: Slug
    manufacturer: Slug
    runtime_adapter: Slug
    requested_model: ShortText
    actual_model: ShortText | None = None


class NormalizedError(Contract):
    code: ErrorCode
    message: ShortText
    retryable: bool


class Usage(Contract):
    """Token counts as reported by the runtime; ``None`` means not reported."""

    input_tokens: int | None = Field(ge=0, default=None)
    cached_input_tokens: int | None = Field(ge=0, default=None)
    output_tokens: int | None = Field(ge=0, default=None)
    cost: Cost

    @model_validator(mode="after")
    def _one_dispatch(self) -> Self:
        if self.cost.usd is not None and self.cost.usd >= SINGLE_CHARGE_LIMIT:
            raise ValueError("one dispatch reports an amount below a million; more is a sum")
        return self


class AgentWorkspace(Contract):
    """``worktree`` isolates source edits only; it is not a security sandbox."""

    kind: Literal["none", "snapshot", "worktree"]
    base_revision: Revision | None = None
    writable: bool

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.writable != (self.kind == "worktree"):
            raise ValueError("only a worktree is writable, and a worktree is always writable")
        if self.kind != "none" and self.base_revision is None:
            raise ValueError("a workspace is pinned to a base revision")
        return self


#: What a dispatch reports when it ends. Everything else was fixed when it was authorized.
REPORTED = frozenset({"state", "error", "usage", "artifacts", "started_at", "finished_at"})


class AgentRun(VersionedContract):
    agent_run_id: AgentRunId
    run_id: RunId
    node: Slug
    #: Unique across a node's rounds: each round of a review has ``max_retries + 1`` attempts.
    attempt: int = Field(ge=1, le=MAX_ATTEMPTS)
    role: Role
    model: ModelBinding
    use_mode: UseMode
    mcp_profile: Literal["classifier", "planner", "reviewer", "worker"]
    workspace: AgentWorkspace
    lineage: Lineage
    #: The failed attempt on another model that this run replaces, if it is a fallback.
    fallback_of: AgentRunId | None = None
    state: Literal["queued", "running", "succeeded", "failed", "cancelled", "uncertain"]
    error: NormalizedError | None = None
    usage: Usage | None = None
    artifacts: tuple[ArtifactRef, ...] = ()
    started_at: Timestamp | None = None
    finished_at: Timestamp | None = None

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.lineage.depth < 1 or self.lineage.parent_run_id is None:
            raise ValueError("an agent run is always a child in its run's lineage")
        if self.fallback_of == self.agent_run_id:
            raise ValueError("an agent run cannot be a fallback of itself")
        reserved = router_role(self.node, self.role)
        own_step = self.role in (Role.CLASSIFIER, Role.PLANNER)
        if reserved is not self.role if reserved else own_step:
            raise ValueError(
                "classification and planning run as the router's own nodes, and only they do"
            )
        if self.mcp_profile != PROFILE_FOR_ROLE[self.role]:
            raise ValueError(f"role '{self.role}' runs with the '{PROFILE_FOR_ROLE[self.role]}'")
        if self.workspace.writable and self.role not in WRITING_ROLES:
            raise ValueError(f"role '{self.role}' is read-only")
        finished = self.state not in ("queued", "running")
        if finished and (self.state == "succeeded") == (self.error is not None):
            raise ValueError("a finished agent run has an error unless it succeeded")
        if not finished and (self.error or self.finished_at):
            raise ValueError("an unfinished agent run has neither an error nor a finish time")
        mismatch = self.model.actual_model not in (None, self.model.requested_model)
        if mismatch and not (
            self.state == "failed" and self.error and self.error.code == "model_mismatch"
        ):
            raise ValueError("a run answered by another model than requested fails as mismatch")
        for artifact in self.artifacts:
            if artifact.run_id != self.run_id:
                raise ValueError("an agent run cannot reference another run's artifact")
        return self

    def as_authorized(self) -> dict[str, Any]:
        """What was authorized: the end of a dispatch may not turn it into another one.

        The runtime reports which model actually answered and when it started; the
        node, attempt, role, requested model, use mode, tool profile, workspace,
        lineage and the attempt it replaces stay as they were authorized.
        """
        fixed = self.model_dump(mode="json", exclude=set(REPORTED))
        del fixed["model"]["actual_model"]
        return fixed

    def authorization(self) -> str:
        """The digest of what was authorized: the same for every record of one dispatch."""
        return text_digest(json.dumps(self.as_authorized(), sort_keys=True, separators=(",", ":")))
