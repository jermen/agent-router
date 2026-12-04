"""Portable project configuration, policy layers and machine-local bindings.

Three documents with three owners:

* ``ProjectConfig`` and ``ProjectPolicy`` live in the repository and are portable:
  no paths, endpoints or secrets.
* ``TrustedPolicy`` belongs to the operator of an installation and is the
  permission ceiling for a tenant.
* ``LocalBindings`` belongs to the machine: workspace paths, endpoints and
  references to credentials held elsewhere.

A project policy and a project configuration can only narrow the trusted policy;
see ``effective_policy``.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Annotated, Literal, Self

from pydantic import Field, StringConstraints, model_validator

from .base import (
    CheckKind,
    Contract,
    CredentialRef,
    Mode,
    RiskLevel,
    Sensitivity,
    ShortText,
    Slug,
    Usd,
    Version,
    VersionedContract,
    glob_matches,
    is_canonical_path,
    is_relative_glob,
    risk_rank,
    sensitivity_rank,
    unique,
)
from .identity import MAX_LINEAGE_DEPTH

GitRemote = Annotated[
    str,
    StringConstraints(pattern=r"^(https://[^\s@]+|ssh://git@[^\s@]+|git@[^\s@:]+:[^\s@]+)$"),
]
JiraProject = Annotated[str, StringConstraints(pattern=r"^[A-Z][A-Z0-9]{1,15}$")]
VikingRoot = Annotated[str, StringConstraints(pattern=r"^viking://[^\s?#]+$", max_length=500)]


def _within(uri: str, root: str) -> bool:
    """``uri`` is ``root`` or lies below it, compared by whole path segments."""
    if ".." in uri.split("/"):
        return False
    return uri.rstrip("/") == root.rstrip("/") or uri.startswith(root.rstrip("/") + "/")


# --- portable project configuration -----------------------------------------------------------


class CheckDef(Contract):
    """A deterministic check: an argument vector run by the trusted runner, or a CI job.

    The argument vector of a local check is read from the pinned base revision,
    so a patch cannot change it. A CI job is different: the pipeline runs whatever
    the pushed revision defines. ``ci_definition`` therefore names the files that
    define the job; a patch that changes one of them is not accepted on that job's
    evidence (``agent_router.contracts.gate``).
    """

    id: Slug
    kind: CheckKind
    argv: tuple[Annotated[str, StringConstraints(min_length=1, max_length=500)], ...] | None = None
    ci_job: ShortText | None = None
    ci_definition: tuple[str, ...] = ()
    timeout_s: int = Field(ge=1, le=7200, default=900)

    @model_validator(mode="after")
    def _one_runner(self) -> Self:
        if (self.argv is None) == (self.ci_job is None) or self.argv == ():
            raise ValueError(f"check '{self.id}' is either an argument vector or a CI job")
        if (self.ci_job is not None) != bool(self.ci_definition):
            raise ValueError(
                f"check '{self.id}': a CI job names the files that define it, a local one has none"
            )
        if not all(is_relative_glob(pattern) for pattern in self.ci_definition):
            raise ValueError(f"check '{self.id}' has a definition path outside the repository")
        return self

    def defined_by(self, paths: Iterable[str]) -> bool:
        """Whether any of the paths is part of this CI job's definition."""
        return any(glob_matches(glob, path) for path in paths for glob in self.ci_definition)


class RepositoryDef(Contract):
    id: Slug
    default_branch: ShortText
    remote: GitRemote | None = None
    required_checks: tuple[Slug, ...] = ()


class ContextConfig(Contract):
    """Where a project's context comes from. Bounded by the grant in the trusted policy."""

    jira_projects: tuple[JiraProject, ...]
    openviking_roots: tuple[VikingRoot, ...] = ()
    token_budget: int = Field(ge=1000, le=2_000_000, default=60_000)


class ProjectConfig(VersionedContract):
    project: Slug
    version: Version
    repositories: tuple[RepositoryDef, ...] = Field(min_length=1)
    checks: tuple[CheckDef, ...] = ()
    context: ContextConfig

    @model_validator(mode="after")
    def _references(self) -> Self:
        checks = tuple(check.id for check in self.checks)
        if not unique(checks) or not unique(tuple(repo.id for repo in self.repositories)):
            raise ValueError("repository and check ids must be unique")
        for repo in self.repositories:
            missing = set(repo.required_checks) - set(checks)
            if missing:
                raise ValueError(
                    f"repository '{repo.id}' requires undefined checks {sorted(missing)}"
                )
        return self


# --- policy layers ----------------------------------------------------------------------------


class RiskFloorRule(Contract):
    """Deterministic floor: matching paths or keywords raise the minimum risk."""

    id: Slug
    min_risk: RiskLevel
    reason: ShortText
    paths: tuple[str, ...] = ()
    keywords: tuple[Annotated[str, StringConstraints(min_length=2, max_length=80)], ...] = ()

    @model_validator(mode="after")
    def _matches_something(self) -> Self:
        if not self.paths and not self.keywords:
            raise ValueError(f"risk floor '{self.id}' matches nothing")
        if not all(is_relative_glob(pattern) for pattern in self.paths):
            raise ValueError(f"risk floor '{self.id}' has a path outside the repository")
        return self


class Budget(Contract):
    max_cost_usd: Usd
    max_agent_runs: int = Field(ge=1, le=64)
    max_parallel: int = Field(ge=1, le=16)


class DelegationLimits(Contract):
    max_nodes: int = Field(ge=1, le=64)
    max_depth: int = Field(ge=1, le=16)
    max_fan_out: int = Field(ge=1, le=16)
    max_retries: int = Field(ge=0, le=5)
    max_lineage_depth: int = Field(ge=1, le=MAX_LINEAGE_DEPTH)


class ProjectGrant(Contract):
    """Which principals may select a project, and what the project may read.

    Selecting a project grants nothing more. ``jira_projects`` and
    ``openviking_roots`` are the ceiling for the context sources a repository's
    own configuration can name, so two projects behind the same credentials still
    read only what the operator gave each of them.
    """

    project: Slug
    principals: tuple[Slug, ...] = Field(min_length=1)
    jira_projects: tuple[JiraProject, ...] = ()
    openviking_roots: tuple[VikingRoot, ...] = ()


class TrustedPolicy(VersionedContract):
    """Permission ceiling for one tenant, owned by the installation's operator."""

    tenant: Slug
    version: Version
    grants: tuple[ProjectGrant, ...]
    allowed_modes: tuple[Mode, ...] = Field(min_length=1)
    allowed_manufacturers: tuple[Slug, ...] = Field(min_length=1)
    #: Who may serve a model. A reseller of an allowed manufacturer is a separate decision.
    allowed_providers: tuple[Slug, ...] = Field(min_length=1)
    allowed_capabilities: tuple[Slug, ...]
    max_sensitivity: Sensitivity
    budget: Budget
    limits: DelegationLimits
    review_from: RiskLevel
    human_approval_from: RiskLevel
    risk_floors: tuple[RiskFloorRule, ...] = ()

    @model_validator(mode="after")
    def _sound(self) -> Self:
        if not unique(tuple(grant.project for grant in self.grants)):
            raise ValueError("a project is granted once")
        if not unique(tuple(rule.id for rule in self.risk_floors)):
            raise ValueError("risk floor ids must be unique")
        if risk_rank(self.human_approval_from) > risk_rank(RiskLevel.HIGH):
            raise ValueError("human approval starts at high risk or lower")
        if risk_rank(self.review_from) > risk_rank(self.human_approval_from):
            raise ValueError("independent review starts no later than human approval")
        return self


class ProjectPolicy(VersionedContract):
    """Repository-owned policy. Every field can only narrow the trusted policy.

    ``None`` inherits the ceiling; an empty list of capabilities means none at
    all. Risk floors are added to the trusted ones.
    """

    project: Slug
    version: Version
    allowed_modes: tuple[Mode, ...] | None = None
    allowed_manufacturers: tuple[Slug, ...] | None = None
    allowed_providers: tuple[Slug, ...] | None = None
    allowed_capabilities: tuple[Slug, ...] | None = None
    max_sensitivity: Sensitivity | None = None
    budget: Budget | None = None
    review_from: RiskLevel | None = None
    human_approval_from: RiskLevel | None = None
    risk_floors: tuple[RiskFloorRule, ...] = ()


class EffectivePolicy(Contract):
    """Result of narrowing; recorded with the run by the versions of its sources."""

    tenant: Slug
    project: Slug
    trusted_version: Version
    project_version: Version
    config_version: Version
    principals: tuple[Slug, ...]
    allowed_modes: tuple[Mode, ...]
    allowed_manufacturers: tuple[Slug, ...]
    allowed_providers: tuple[Slug, ...]
    allowed_capabilities: tuple[Slug, ...]
    jira_projects: tuple[JiraProject, ...]
    openviking_roots: tuple[VikingRoot, ...]
    max_sensitivity: Sensitivity
    budget: Budget
    limits: DelegationLimits
    review_from: RiskLevel
    human_approval_from: RiskLevel
    risk_floors: tuple[RiskFloorRule, ...]

    @property
    def version(self) -> str:
        """What a decision records as its ``policy_version``."""
        return f"{self.trusted_version}/{self.project_version}"

    def controls(self, risk: RiskLevel) -> tuple[bool, bool]:
        """What a risk level demands: (independent review, human approval).

        One place for the rule, so the assessment that records the two flags and
        the gate that checks them cannot drift apart.
        """
        rank = risk_rank(risk)
        return rank >= risk_rank(self.review_from), rank >= risk_rank(self.human_approval_from)


class PolicyWideningError(ValueError):
    """The project policy asks for more than the trusted policy allows."""

    def __init__(self, violations: list[str]) -> None:
        self.violations = violations
        super().__init__("project policy widens the trusted policy: " + "; ".join(violations))


def effective_policy(
    trusted: TrustedPolicy, project: ProjectPolicy, config: ProjectConfig
) -> EffectivePolicy:
    """Combine the layers, rejecting any attempt to widen the ceiling.

    ``project`` and ``config`` are the repository's own documents, read from the
    run's pinned base revision. A widening document is an error and not silently
    clamped: an unsafe configuration must be noticed, not quietly ignored.
    """
    violations: list[str] = []
    if config.project != project.project:
        violations.append("project configuration and project policy name different projects")
    grant = next((g for g in trusted.grants if g.project == project.project), None)
    if grant is None:
        violations.append(
            f"project '{project.project}' is not granted to tenant '{trusted.tenant}'"
        )

    def subset[T](
        name: str, wanted: tuple[T, ...] | None, ceiling: tuple[T, ...], *, may_be_empty: bool
    ) -> tuple[T, ...]:
        if wanted is None:
            return ceiling
        extra = [str(value) for value in wanted if value not in ceiling]
        if extra:
            violations.append(f"{name} adds {sorted(extra)}")
        if not wanted and not may_be_empty:
            violations.append(f"{name} is empty")
        return tuple(value for value in ceiling if value in wanted)

    modes = subset(
        "allowed_modes", project.allowed_modes, trusted.allowed_modes, may_be_empty=False
    )
    manufacturers = subset(
        "allowed_manufacturers",
        project.allowed_manufacturers,
        trusted.allowed_manufacturers,
        may_be_empty=False,
    )
    providers = subset(
        "allowed_providers",
        project.allowed_providers,
        trusted.allowed_providers,
        may_be_empty=False,
    )
    capabilities = subset(
        "allowed_capabilities",
        project.allowed_capabilities,
        trusted.allowed_capabilities,
        may_be_empty=True,
    )

    granted_jira = grant.jira_projects if grant else ()
    granted_roots = grant.openviking_roots if grant else ()
    extra_jira = sorted(set(config.context.jira_projects) - set(granted_jira))
    if extra_jira:
        violations.append(f"context.jira_projects adds {extra_jira}")
    extra_roots = sorted(
        root
        for root in config.context.openviking_roots
        if not any(_within(root, ceiling) for ceiling in granted_roots)
    )
    if extra_roots:
        violations.append(f"context.openviking_roots adds {extra_roots}")

    sensitivity = project.max_sensitivity or trusted.max_sensitivity
    if sensitivity_rank(sensitivity) > sensitivity_rank(trusted.max_sensitivity):
        violations.append("max_sensitivity is above the ceiling")

    budget = project.budget or trusted.budget
    for name in ("max_cost_usd", "max_agent_runs", "max_parallel"):
        if getattr(budget, name) > getattr(trusted.budget, name):
            violations.append(f"budget.{name} is above the ceiling")

    def earliest(name: str, wanted: RiskLevel | None, ceiling: RiskLevel) -> RiskLevel:
        if wanted is None:
            return ceiling
        if risk_rank(wanted) > risk_rank(ceiling):
            violations.append(f"{name} starts later than the ceiling")
        return wanted

    review_from = earliest("review_from", project.review_from, trusted.review_from)
    human_from = earliest(
        "human_approval_from", project.human_approval_from, trusted.human_approval_from
    )
    if risk_rank(review_from) > risk_rank(human_from):
        violations.append("review_from starts later than human_approval_from")

    trusted_ids = {rule.id for rule in trusted.risk_floors}
    project_ids = tuple(rule.id for rule in project.risk_floors)
    if not unique(project_ids) or trusted_ids & set(project_ids):
        violations.append("risk floor ids repeat or replace a trusted floor")

    if violations:
        raise PolicyWideningError(violations)
    return EffectivePolicy(
        tenant=trusted.tenant,
        project=project.project,
        trusted_version=trusted.version,
        project_version=project.version,
        config_version=config.version,
        principals=grant.principals if grant else (),
        allowed_modes=modes,
        allowed_manufacturers=manufacturers,
        allowed_providers=providers,
        allowed_capabilities=capabilities,
        jira_projects=config.context.jira_projects,
        openviking_roots=config.context.openviking_roots,
        max_sensitivity=sensitivity,
        budget=budget,
        limits=trusted.limits,
        review_from=review_from,
        human_approval_from=human_from,
        risk_floors=trusted.risk_floors + project.risk_floors,
    )


def source_allowed(policy: EffectivePolicy, kind: str, uri: str) -> bool:
    """Whether a context source lies inside what the policy lets this project read.

    Jira and OpenViking are bounded by the grant. The request itself, the
    workspace's own repository and monitoring reads are bounded elsewhere (the
    caller, the workspace binding, the role's tool profile).
    """
    if kind == "jira":
        key = uri.removeprefix("jira:").split("#")[0]
        return uri.startswith("jira:") and key.split("-")[0] in policy.jira_projects
    if kind == "openviking":
        return any(_within(uri, root) for root in policy.openviking_roots)
    return kind in ("user", "repository", "monitoring")


# --- machine-local bindings -------------------------------------------------------------------


class IdentityBinding(Contract):
    """Maps how a caller authenticates to the principal it is.

    ``credential`` is the reference to the secret the caller must present (the
    credential the gateway is configured with, for example). Without one the
    binding applies to the local process owner (stdio).
    """

    principal: Slug
    tenant: Slug
    credential: CredentialRef | None = None


class WorkspaceBinding(Contract):
    repository: Slug
    path: str

    @model_validator(mode="after")
    def _canonical(self) -> Self:
        if not is_canonical_path(self.path):
            raise ValueError("a workspace binding is a canonical absolute path")
        return self


class ProjectBinding(Contract):
    project: Slug
    workspaces: tuple[WorkspaceBinding, ...] = Field(min_length=1)


#: Who may be handed an endpoint: the router itself (context reads), or the child
#: runtimes of a role's tool profile. A classifier gets no tools at all.
ToolProfile = Literal["router", "planner", "reviewer", "worker"]


class EndpointBinding(Contract):
    """An MCP server the router or its child runtimes may reach.

    ``profiles`` says who gets it. Isolation between roles comes from separate
    endpoints with separate credentials, each serving only that role's tools: a
    gateway group or a client label on a shared credential is not a boundary.
    """

    name: Slug
    profiles: tuple[ToolProfile, ...] = Field(min_length=1)
    transport: Literal["stdio", "streamable_http", "sse"]
    url: Annotated[str, StringConstraints(pattern=r"^https?://[^\s@]+$", max_length=500)] | None = (
        None
    )
    command: tuple[Annotated[str, StringConstraints(min_length=1, max_length=500)], ...] | None = (
        None
    )
    credential: CredentialRef | None = None

    @model_validator(mode="after")
    def _transport(self) -> Self:
        if (self.transport == "stdio") != (self.command is not None) or (
            self.transport != "stdio"
        ) != (self.url is not None):
            raise ValueError(f"endpoint '{self.name}': stdio takes a command, HTTP takes a URL")
        return self


class AccountBinding(Contract):
    """A native runtime login. ``native:`` keeps the runtime's own supported auth."""

    name: Slug
    runtime_adapter: Slug
    tenant: Slug
    credential: CredentialRef
    home: str | None = None

    @model_validator(mode="after")
    def _canonical(self) -> Self:
        if self.home is not None and not is_canonical_path(self.home):
            raise ValueError("an account home is a canonical absolute path")
        return self


class LocalBindings(VersionedContract):
    """Machine-local, never committed and never sent to a model."""

    identities: tuple[IdentityBinding, ...] = Field(min_length=1)
    projects: tuple[ProjectBinding, ...] = ()
    endpoints: tuple[EndpointBinding, ...] = ()
    accounts: tuple[AccountBinding, ...] = ()
    state_dir: str

    @model_validator(mode="after")
    def _sound(self) -> Self:
        if not is_canonical_path(self.state_dir):
            raise ValueError("state_dir is a canonical absolute path")
        names = (
            tuple(binding.project for binding in self.projects),
            tuple(endpoint.name for endpoint in self.endpoints),
            tuple(account.name for account in self.accounts),
            tuple(identity.credential for identity in self.identities),
        )
        if not all(unique(group) for group in names):
            raise ValueError("binding names and identity credentials must be unique")
        tools = tuple(e.credential for e in self.endpoints if e.credential is not None)
        callers = {identity.credential for identity in self.identities}
        if not unique(tools) or callers & set(tools):
            raise ValueError(
                "an endpoint credential belongs to one endpoint and is never a caller's credential"
            )
        return self
