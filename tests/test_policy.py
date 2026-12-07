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
    restricted,
    source_allowed,
)
from agent_router.contracts.base import glob_matches
from agent_router.contracts.project import whole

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
    assert policy.budget.max_agent_runs == 14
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
    (
        "forbidden provider",
        {"allowed_manufacturers": ["anthropic", "xai"]},
        "allowed_manufacturers: item 2 is outside the ceiling",
    ),
    (
        "new capability",
        {"allowed_capabilities": ["read-repo", "deploy"]},
        "allowed_capabilities: item 2 is outside the ceiling",
    ),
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
    ("another project", {"project": "shop"}, "the project is not granted to tenant"),
    ("no manufacturers", {"allowed_manufacturers": []}, "allowed_manufacturers is empty"),
    (
        "another provider",
        {"allowed_providers": ["anthropic", "bedrock"]},
        "allowed_providers: item 2 is outside the ceiling",
    ),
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


# --- what is left of an accepted policy under a later trusted policy -----------------------------


def _later(change: Any = None, version: str = "4") -> TrustedPolicy:
    """The trusted policy as the operator has it later, under another version."""
    document = _load("TrustedPolicy", "acme.yaml")
    document["version"] = version
    if change is not None:
        change(document)
    return TrustedPolicy.parse(document)


def _grant(document: dict[str, Any]) -> dict[str, Any]:
    grant: dict[str, Any] = next(g for g in document["grants"] if g["project"] == "infra")
    return grant


def test_a_restricted_policy_is_named_after_both_its_sources() -> None:
    """One name is one policy: a decision can be made again from the name it records."""
    accepted = effective_policy(TRUSTED, _project(), CONFIG)
    medium = RiskLevel.MEDIUM
    assert (accepted.version, accepted.controls(medium)) == ("3/0", (True, False))

    stricter = restricted(
        accepted, _later(lambda policy: policy.update(human_approval_from="medium"))
    )
    assert stricter is not None
    assert (stricter.version, stricter.controls(medium)) == ("3/0/4", (True, True))
    assert (stricter.trusted_version, stricter.project_version) == ("3", "0")
    assert stricter.restricted_by == "4"
    # The same two sources give the same policy, whenever they are asked.
    assert stricter == restricted(
        accepted, _later(lambda policy: policy.update(human_approval_from="medium"))
    )

    # A version names one content: the accepted version restricts nothing.
    assert restricted(accepted, TRUSTED) is accepted
    # A later version that takes nothing from this run leaves it its policy and
    # its name: what the run recorded so far is not made stale by it.
    wider = _later(lambda policy: policy["budget"].update(max_parallel=16))
    assert restricted(accepted, wider) is accepted
    assert restricted(accepted, _later()) is accepted
    # What restricts is applied to what was accepted, never to what was left of it.
    with pytest.raises(ValueError, match="from the one that was accepted"):
        restricted(stricter, _later(version="5"))


def test_a_narrowed_grant_leaves_the_part_inside_it() -> None:
    """Of two roots where one lies inside the other, the inner one is what both allow."""
    accepted = effective_policy(TRUSTED, _project(), CONFIG)
    assert accepted.openviking_roots == ("viking://resources/acme/",)

    def narrow(policy: dict[str, Any]) -> None:
        _grant(policy)["openviking_roots"] = [
            "viking://resources/acme/ops/",
            "viking://resources/elsewhere/",
        ]

    policy = restricted(accepted, _later(narrow))
    assert policy is not None
    assert policy.openviking_roots == ("viking://resources/acme/ops/",)
    assert source_allowed(policy, "openviking", "viking://resources/acme/ops/runbooks/dns.md")
    assert not source_allowed(policy, "openviking", "viking://resources/acme/finance/q3.md")
    assert not source_allowed(policy, "openviking", "viking://resources/elsewhere/notes.md")

    # The other way round: a project that reads a subtree keeps the subtree,
    # whether the grant around it stays or is replaced by a wider one.
    config = _load("ProjectConfig", "infra.yaml")
    config["context"]["openviking_roots"] = ["viking://resources/acme/ops/"]
    inner = effective_policy(TRUSTED, _project(), ProjectConfig.parse(config))

    def widen(policy: dict[str, Any]) -> None:
        _grant(policy)["openviking_roots"] = ["viking://resources/"]

    assert restricted(inner, _later(widen)) is inner

    def away(policy: dict[str, Any]) -> None:
        _grant(policy)["openviking_roots"] = ["viking://resources/acme/finance/"]

    moved = restricted(inner, _later(away))
    assert moved is not None and moved.openviking_roots == ()


def test_a_grant_that_is_only_listed_differently_restricts_nothing() -> None:
    """Roots are compared by what they cover. Saying the same another way takes nothing.

    A restricted policy has another name, and what a run recorded under the
    accepted name would be stale under it. That is for a restriction, not for
    a list the operator rearranged.
    """
    accepted = effective_policy(TRUSTED, _project(), CONFIG)
    acme = "viking://resources/acme/"

    def listed(*roots: str) -> TrustedPolicy:
        return _later(lambda policy: _grant(policy).update(openviking_roots=list(roots)))

    for same in (
        listed(acme, "viking://resources/acme/ops/"),
        listed("viking://resources/acme/ops/", acme),
        listed(acme, acme.rstrip("/")),
        listed("viking://resources/elsewhere/", acme),
        listed("viking://resources/"),
    ):
        assert restricted(accepted, same) is accepted

    # A project that reads two subtrees, one inside the other, has said one thing twice.
    config = _load("ProjectConfig", "infra.yaml")
    config["context"]["openviking_roots"] = [acme + "ops/", acme + "ops/runbooks/"]
    twice = effective_policy(TRUSTED, _project(), ProjectConfig.parse(config))
    assert restricted(twice, listed(acme)) is twice
    narrowed = restricted(twice, listed(acme + "ops/runbooks/"))
    assert narrowed is not None and narrowed.version == "3/0/4"
    assert narrowed.openviking_roots == (acme + "ops/runbooks/",)


def test_a_floor_the_operator_changed_applies_beside_what_it_was() -> None:
    """A rule under the id it had is not merged with what it was.

    A merged rule gives a path a level and a reason that neither version of the
    rule gave it. Both rules stay, and each matches for itself.
    """
    accepted = effective_policy(TRUSTED, _project(), CONFIG)

    def rewrite(policy: dict[str, Any]) -> None:
        rule = next(rule for rule in policy["risk_floors"] if rule["id"] == "ci-and-policy")
        rule.clear()
        rule.update(
            id="ci-and-policy", min_risk="medium", reason="Documentation", paths=["docs/**"]
        )
        policy["risk_floors"].append(
            {"id": "dns", "min_risk": "high", "reason": "DNS", "paths": ["dns/**"]}
        )

    policy = restricted(accepted, _later(rewrite))
    assert policy is not None and policy.version == "3/0/4"
    assert policy.risk_floors == accepted.risk_floors
    assert [(rule.id, revision) for rule, revision in policy.floors()] == [
        ("destructive-iac", None),
        ("identity-and-secrets", None),
        ("ci-and-policy", None),
        ("ci-and-policy", "4"),
        ("dns", "4"),
    ]

    def matching(path: str) -> list[tuple[str, str, str | None]]:
        return [
            (rule.min_risk.value, rule.reason, revision)
            for rule, revision in policy.floors()
            if any(glob_matches(glob, path) for glob in rule.paths)
        ]

    ci = "Pipeline definitions and router policy decide what the gate checks"
    assert matching("docs/new/guide.md") == [("medium", "Documentation", "4")]
    assert matching("ci/deploy.yml") == [("high", ci, None)]
    assert matching("dns/zone.tf") == [("high", "DNS", "4")]
    assert matching("README.md") == []


# --- a grant of every Jira project and every OpenViking root (ADR 0026) --------------------------


def _every(document: dict[str, Any]) -> None:
    _grant(document).update(jira_projects=["*"], openviking_roots=["*"])


def test_a_grant_of_every_project_and_root_lets_a_project_read_whatever_it_lists() -> None:
    granted = _later(_every)
    listed = effective_policy(
        granted,
        _project(),
        _config(jira_projects=["OPS", "SEC"], openviking_roots=["viking://user/alice/memories/"]),
    )
    # What the project lists is what it reads: the grant's '*' does not widen the list.
    assert source_allowed(listed, "jira", "jira:SEC-4")
    assert not source_allowed(listed, "jira", "jira:HR-7")
    assert source_allowed(listed, "openviking", "viking://user/alice/memories/profile.md")
    assert not source_allowed(listed, "openviking", "viking://resources/acme/notes.md")
    # A project that says '*' itself reads everything the person's session reads.
    every = effective_policy(
        granted, _project(), _config(jira_projects=["*"], openviking_roots=["*"])
    )
    assert every.jira_projects == ("*",) and every.openviking_roots == ("*",)
    assert source_allowed(every, "jira", "jira:HR-7")
    assert source_allowed(every, "openviking", "viking://user/alice/memories/profile.md")
    assert not source_allowed(every, "openviking", "viking://resources/acme/../x/secrets.md")
    # A read that names no source reads in all of them: only '*' lets it, of its own kind.
    assert whole(every, "jira") and whole(every, "openviking") and not whole(every, "repo")
    assert not whole(listed, "jira") and not whole(listed, "openviking")
    # Above the project's ceiling nothing of the sources is read, '*' or not.
    above = every.model_copy(
        update={"max_sensitivity": Sensitivity.PUBLIC, "source_sensitivity": Sensitivity.INTERNAL}
    )
    assert not whole(above, "jira") and not whole(above, "openviking")
    assert not source_allowed(above, "jira", "jira:HR-7")
    # Nothing but the grant gives '*': a project under a listed grant may not say it.
    with pytest.raises(PolicyWideningError, match="jira_projects"):
        effective_policy(TRUSTED, _project(), _config(jira_projects=["*"]))
    with pytest.raises(PolicyWideningError, match="openviking_roots"):
        effective_policy(TRUSTED, _project(), _config(openviking_roots=["*"]))


def test_the_default_project_granted_everything_reads_everything() -> None:
    from agent_router.config.resolve import default_definition

    def default(document: dict[str, Any]) -> None:
        _every(document)
        document["default_project"] = "infra"

    granted = _later(default)
    made = default_definition(granted, "r" * 40)
    policy = effective_policy(granted, made.policy, made.config)
    assert source_allowed(policy, "jira", "jira:ANY-1")
    assert source_allowed(policy, "openviking", "viking://resources/any/where.md")


@pytest.mark.parametrize(
    "document",
    [
        {"jira_projects": ["*", "OPS"]},
        {"openviking_roots": ["viking://resources/acme/", "*"]},
    ],
)
def test_every_stands_alone_in_its_list(document: dict[str, Any]) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="stands alone"):
        _config(**document)
    with pytest.raises(ValidationError, match="stands alone"):
        _later(lambda policy: _grant(policy).update(document))


def test_a_grant_of_everything_narrowed_later_leaves_what_both_grant() -> None:
    granted = _later(_every)
    every = effective_policy(
        granted, _project(), _config(jira_projects=["*"], openviking_roots=["*"])
    )
    narrowed = restricted(every, _later(version="5"))
    assert narrowed is not None
    assert narrowed.jira_projects == ("OPS",)
    assert narrowed.openviking_roots == ("viking://resources/acme/",)
    assert not source_allowed(narrowed, "jira", "jira:HR-7")
    # The other way round: a listed project granted everything later keeps its list.
    accepted = effective_policy(TRUSTED, _project(), CONFIG)
    assert restricted(accepted, _later(_every)) is accepted
