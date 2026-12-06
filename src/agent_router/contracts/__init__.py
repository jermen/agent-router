"""Versioned contracts of the agent router (v1).

``CONTRACTS`` maps the public name of every top-level document to its model.
The JSON Schemas under ``schemas/v1`` are generated from it.
"""

from __future__ import annotations

from .api import (
    CancelRequest,
    CancelResponse,
    ErrorCode,
    RouterError,
    RunRef,
    RunState,
    RunStatus,
    SubmitResponse,
)
from .base import CONTRACT_VERSION, Contract, Cost, Mode, RiskLevel, Role, Sensitivity, UseMode
from .ci import HostSettings, host_blockers
from .evaluation import (
    EvalAnnotation,
    EvalCase,
    EvalCorpus,
    EvalObservation,
    EvalReply,
    EvalReport,
    EvalRequest,
    EvalThresholds,
)
from .evidence import ArtifactRef, GateEvidence
from .gate import GateInputs, decide, dispatch_blocker, gate_blockers, push_blockers
from .identity import Principal, RunIdentity
from .plan import ExecutionPlan, PlanLimits, PlanProposal
from .project import (
    EffectivePolicy,
    LocalBindings,
    PolicyWideningError,
    ProjectConfig,
    ProjectPolicy,
    TrustedPolicy,
    effective_policy,
    restricted,
    source_allowed,
)
from .registry import ModelRegistry
from .result import Candidate, GateDecision, TaskResult
from .review import ReviewOpinion, ReviewResult
from .risk import RiskAssessment
from .rollout import CanaryPlan, RolloutAcceptance, accept, advance, next_step
from .run import AgentRun
from .task import TaskContext, TaskRequest
from .telemetry import UsageEvent
from .tools import ToolCallRecord, ToolRule

CONTRACTS: dict[str, type[Contract]] = {
    "TaskRequest": TaskRequest,
    "RunIdentity": RunIdentity,
    "TaskContext": TaskContext,
    "RiskAssessment": RiskAssessment,
    "PlanProposal": PlanProposal,
    "ExecutionPlan": ExecutionPlan,
    "AgentRun": AgentRun,
    "ReviewOpinion": ReviewOpinion,
    "ReviewResult": ReviewResult,
    "GateEvidence": GateEvidence,
    "HostSettings": HostSettings,
    "CanaryPlan": CanaryPlan,
    "RolloutAcceptance": RolloutAcceptance,
    "Candidate": Candidate,
    "TaskResult": TaskResult,
    "ProjectConfig": ProjectConfig,
    "ProjectPolicy": ProjectPolicy,
    "TrustedPolicy": TrustedPolicy,
    "LocalBindings": LocalBindings,
    "ModelRegistry": ModelRegistry,
    "SubmitResponse": SubmitResponse,
    "RunRef": RunRef,
    "RunStatus": RunStatus,
    "CancelRequest": CancelRequest,
    "CancelResponse": CancelResponse,
    "RouterError": RouterError,
    "UsageEvent": UsageEvent,
    "ToolCallRecord": ToolCallRecord,
    "EvalCase": EvalCase,
    "EvalCorpus": EvalCorpus,
    "EvalThresholds": EvalThresholds,
    "EvalRequest": EvalRequest,
    "EvalReply": EvalReply,
    "EvalObservation": EvalObservation,
    "EvalAnnotation": EvalAnnotation,
    "EvalReport": EvalReport,
}

__all__ = [
    "CONTRACTS",
    "CONTRACT_VERSION",
    "AgentRun",
    "ArtifactRef",
    "CanaryPlan",
    "RolloutAcceptance",
    "CancelRequest",
    "CancelResponse",
    "Candidate",
    "Contract",
    "Cost",
    "EffectivePolicy",
    "ErrorCode",
    "EvalAnnotation",
    "EvalCase",
    "EvalCorpus",
    "EvalObservation",
    "EvalReply",
    "EvalReport",
    "EvalRequest",
    "EvalThresholds",
    "ExecutionPlan",
    "GateDecision",
    "GateEvidence",
    "GateInputs",
    "HostSettings",
    "LocalBindings",
    "Mode",
    "ModelRegistry",
    "PlanLimits",
    "PlanProposal",
    "PolicyWideningError",
    "Principal",
    "ProjectConfig",
    "ProjectPolicy",
    "ReviewOpinion",
    "ReviewResult",
    "RiskAssessment",
    "RiskLevel",
    "Role",
    "RouterError",
    "RunIdentity",
    "RunRef",
    "RunState",
    "RunStatus",
    "Sensitivity",
    "SubmitResponse",
    "TaskContext",
    "TaskRequest",
    "TaskResult",
    "ToolCallRecord",
    "ToolRule",
    "TrustedPolicy",
    "UsageEvent",
    "UseMode",
    "decide",
    "dispatch_blocker",
    "effective_policy",
    "restricted",
    "gate_blockers",
    "host_blockers",
    "next_step",
    "accept",
    "advance",
    "push_blockers",
    "source_allowed",
]
