"""A project policy can only narrow the trusted policy."""

from __future__ import annotations

from typing import Any

import pytest
import yaml
from conftest import ROOT

from agent_router.contracts import (
    Cost,
    ExecutionPlan,
    LocalBindings,
    Mode,
    PlanLimits,
    PlanProposal,
    PolicyWideningError,
    ProjectConfig,
    ProjectPolicy,
    RiskLevel,
    Sensitivity,
    TrustedPolicy,
    effective_policy,
    source_allowed,
)

VALID = ROOT / "fixtures/v1/valid"


def _load(contract: str, name: str) -> dict[str, Any]:
    document: dict[str, Any] = yaml.safe_load((VALID / contract / name).read_text())
    return document


TRUSTED = TrustedPolicy.parse(_load("TrustedPolicy", "acme.yaml"))
CONFIG = ProjectConfig.parse(_load("ProjectConfig", "infra.yaml"))


def _project(**changes: Any) -> ProjectPolicy:
    return ProjectPolicy.parse({**_load("ProjectPolicy", "infra-inherit.yaml"), **changes})


def test_inheriting_project_gets_the_ceiling() -> None:
    policy = effective_policy(TRUSTED, _project(), CONFIG)
    assert policy.allowed_manufacturers == TRUSTED.allowed_manufacturers
    assert policy.budget == TRUSTED.budget
    assert policy.risk_floors == TRUSTED.risk_floors
    assert policy.allowed_providers == TRUSTED.allowed_providers
    assert (policy.trusted_version, policy.project_version) == ("3", "0")
    assert (policy.version, policy.config_version) == ("3/0", "1")


def test_project_narrows() -> None:
    project = ProjectPolicy.parse(_load("ProjectPolicy", "infra-narrowing.yaml"))
    policy = effective_policy(TRUSTED, project, CONFIG)
    assert policy.allowed_manufacturers == ("anthropic", "openai")
    assert policy.max_sensitivity is Sensitivity.INTERNAL
    assert policy.budget.max_agent_runs == 12
    assert policy.review_from is RiskLevel.LOW
    assert policy.human_approval_from is RiskLevel.HIGH
    assert policy.allowed_modes == (Mode.PLAN, Mode.EXECUTE)
    # Trusted floors stay; the project's floor is added.
    assert [rule.id for rule in policy.risk_floors] == [
        "destructive-iac",
        "identity-and-secrets",
        "ci-and-policy",
        "network-edge",
    ]
    # Delegation limits are not a project setting at all.
    assert policy.limits == TRUSTED.limits


WIDENING: list[tuple[str, dict[str, Any], str]] = [
    ("forbidden provider", {"allowed_manufacturers": ["anthropic", "xai"]}, "adds ['xai']"),
    ("new capability", {"allowed_capabilities": ["read-repo", "deploy"]}, "adds ['deploy']"),
    ("higher sensitivity", {"max_sensitivity": "restricted"}, "max_sensitivity is above"),
    (
        "bigger budget",
        {"budget": {"max_cost_usd": "500", "max_agent_runs": 8, "max_parallel": 2}},
        "budget.max_cost_usd is above",
    ),
    (
        "more parallelism",
        {"budget": {"max_cost_usd": "5", "max_agent_runs": 8, "max_parallel": 9}},
        "budget.max_parallel is above",
    ),
    ("later review", {"review_from": "high"}, "review_from starts later"),
    ("later human approval", {"human_approval_from": "critical"}, "human_approval_from starts"),
    (
        "replaced trusted floor",
        {
            "risk_floors": [
                {
                    "id": "destructive-iac",
                    "min_risk": "low",
                    "reason": "ok",
                    "keywords": ["destroy"],
                }
            ]
        },
        "replace a trusted floor",
    ),
    ("another project", {"project": "shop"}, "is not granted to tenant"),
    ("no manufacturers", {"allowed_manufacturers": []}, "allowed_manufacturers is empty"),
    ("another provider", {"allowed_providers": ["anthropic", "bedrock"]}, "adds ['bedrock']"),
    ("no providers", {"allowed_providers": []}, "allowed_providers is empty"),
]


@pytest.mark.parametrize(
    ("changes", "message"), [w[1:] for w in WIDENING], ids=[w[0] for w in WIDENING]
)
def test_widening_is_rejected(changes: dict[str, Any], message: str) -> None:
    with pytest.raises(PolicyWideningError) as error:
        effective_policy(TRUSTED, _project(**changes), CONFIG)
    assert message in str(error.value)


def test_all_violations_are_reported_together() -> None:
    with pytest.raises(PolicyWideningError) as error:
        effective_policy(
            TRUSTED, _project(allowed_manufacturers=["xai"], max_sensitivity="restricted"), CONFIG
        )
    assert len(error.value.violations) == 2


def test_one_portable_project_runs_with_two_local_bindings() -> None:
    """The project definition has no machine facts; two installations bind it differently."""
    config = ProjectConfig.parse(_load("ProjectConfig", "infra.yaml"))
    gateway = LocalBindings.parse(_load("LocalBindings", "gateway.yaml"))
    laptop = LocalBindings.parse(_load("LocalBindings", "laptop-direct-mcp.yaml"))
    paths = set()
    for bindings in (gateway, laptop):
        (project,) = [p for p in bindings.projects if p.project == config.project]
        assert {w.repository for w in project.workspaces} == {r.id for r in config.repositories}
        paths.add(project.workspaces[0].path)
    assert len(paths) == 2


def test_a_project_may_allow_no_capabilities() -> None:
    """A text-only project is a narrowing, not an error."""
    policy = effective_policy(TRUSTED, _project(allowed_capabilities=[]), CONFIG)
    assert policy.allowed_capabilities == ()


def _config(**context: Any) -> ProjectConfig:
    document = _load("ProjectConfig", "infra.yaml")
    return ProjectConfig.parse({**document, "context": {**document["context"], **context}})


@pytest.mark.parametrize(
    ("context", "message"),
    [
        ({"jira_projects": ["OPS", "HR"]}, "jira_projects"),
        ({"openviking_roots": ["viking://resources/"]}, "openviking_roots"),
        ({"openviking_roots": ["viking://resources/acme-internal/"]}, "openviking_roots"),
    ],
    ids=["jira project", "parent root", "sibling root with the same prefix"],
)
def test_project_context_stays_inside_the_grant(context: dict[str, Any], message: str) -> None:
    """The repository says where context comes from; trusted policy says how far that may reach."""
    with pytest.raises(PolicyWideningError) as error:
        effective_policy(TRUSTED, _project(), _config(**context))
    assert message in str(error.value)


def test_configuration_of_another_project_is_rejected() -> None:
    other = ProjectConfig.parse({**_load("ProjectConfig", "infra.yaml"), "project": "shop"})
    with pytest.raises(PolicyWideningError):
        effective_policy(TRUSTED, _project(), other)


@pytest.mark.parametrize(
    ("kind", "uri", "allowed"),
    [
        ("jira", "jira:OPS-1240", True),
        ("jira", "jira:OPS-1240#comments", True),
        ("jira", "jira:HR-7", False),
        ("jira", "jira:OPSX-1", False),
        ("openviking", "viking://resources/acme/security-groups.md", True),
        ("openviking", "viking://resources/acme-internal/salaries.md", False),
        ("openviking", "viking://resources/acme/../other/secrets.md", False),
        ("openviking", "viking://user/alice/memories/profile.md", False),
        ("user", "request:text", True),
    ],
)
def test_context_sources_are_checked_against_the_policy(kind: str, uri: str, allowed: bool) -> None:
    policy = effective_policy(TRUSTED, _project(), CONFIG)
    assert source_allowed(policy, kind, uri) is allowed


def _proposal() -> PlanProposal:
    import json

    path = VALID / "PlanProposal/planner-output.json"
    return PlanProposal.parse(json.loads(path.read_text()))


def _plan(limits: PlanLimits) -> ExecutionPlan:
    return ExecutionPlan.from_proposal(
        _proposal(),
        plan_id="plan_" + "0" * 31 + "9",
        run_id="run_" + "0" * 31 + "9",
        mode=Mode.EXECUTE,
        planner="claude-sonnet",
        limits=limits,
        estimate=Cost(basis="unknown"),
    )


def test_a_proposal_becomes_a_plan_under_the_limits_of_the_policy() -> None:
    project = ProjectPolicy.parse(_load("ProjectPolicy", "infra-narrowing.yaml"))
    limits = PlanLimits.from_policy(effective_policy(TRUSTED, project, CONFIG))
    assert (limits.policy_version, limits.max_parallel, limits.max_nodes) == ("3/1", 3, 12)
    plan = _plan(limits)
    assert [node.id for node in plan.nodes] == [node.id for node in _proposal().nodes]
    assert plan.origin.model == "claude-sonnet"
    assert all(node.routing is None for node in plan.nodes)


@pytest.mark.parametrize(
    ("limit", "message"),
    [
        ({"max_nodes": 5}, "more nodes than policy allows"),
        ({"max_depth": 3}, "depth exceeds"),
        ({"max_fan_out": 1}, "fan-out exceeds"),
    ],
)
def test_a_proposal_over_the_limits_is_not_a_plan(limit: dict[str, int], message: str) -> None:
    """The same planner output is acceptable or not depending on policy alone."""
    from pydantic import ValidationError

    limits = PlanLimits.from_policy(effective_policy(TRUSTED, _project(), CONFIG))
    with pytest.raises(ValidationError) as error:
        _plan(limits.model_copy(update=limit))
    assert message in str(error.value)


@pytest.mark.parametrize(
    ("pattern", "path", "matches"),
    [
        (".gitlab-ci.yml", ".gitlab-ci.yml", True),
        (".gitlab-ci.yml", "docs/.gitlab-ci.yml", False),
        ("ci/**", "ci/terraform/plan.yml", True),
        ("ci/**", "ci", True),
        ("ci/**", "docs/ci/plan.yml", False),
        ("**/iam/**", "modules/iam/roles.tf", True),
        ("**/iam/**", "iam/roles.tf", True),
        ("**/iam/**", "modules/iam-notes.md", False),
        ("modules/network/staging/*.tf", "modules/network/staging/sg.tf", True),
        ("modules/network/staging/*.tf", "modules/network/staging/rules/sg.tf", False),
        ("docs/*.md", "docs/Network.md", True),
        ("docs/*.md", "DOCS/network.md", False),
    ],
)
def test_globs_match_whole_path_segments(pattern: str, path: str, matches: bool) -> None:
    """One matcher for write scopes, risk floors and CI definitions."""
    from agent_router.contracts.base import glob_matches

    assert glob_matches(pattern, path) is matches


def test_a_policy_version_names_both_policies_apart() -> None:
    """Two different pairs of versions never read as the same decision basis."""

    def version(trusted: str, project: str) -> str:
        document = {**_load("TrustedPolicy", "acme.yaml"), "version": trusted}
        policy = effective_policy(TrustedPolicy.parse(document), _project(version=project), CONFIG)
        # It is also a version a decision can carry, whatever the two parts are.
        assert PlanLimits.from_policy(policy).policy_version == policy.version
        return policy.version

    assert version("release+a", "b") != version("release", "a+b")
    assert version("r" * 64, "p" * 64) == "r" * 64 + "/" + "p" * 64


@pytest.mark.parametrize(
    ("risk", "controls"),
    [("low", (False, False)), ("medium", (True, False)), ("high", (True, True))],
)
def test_required_controls_come_from_the_policy(risk: str, controls: tuple[bool, bool]) -> None:
    policy = effective_policy(TRUSTED, _project(), CONFIG)
    assert policy.controls(RiskLevel(risk)) == controls
