"""Which tools a profile may be given, and whether an endpoint may be used for it."""

from __future__ import annotations

from typing import Any

import pytest
import yaml
from conftest import ROOT
from pydantic import ValidationError

from agent_router.contracts import ProjectConfig, ProjectPolicy, TrustedPolicy, effective_policy
from agent_router.contracts.project import PROFILE_EFFECTS, EndpointBinding, restricted
from agent_router.contracts.tools import RESERVED_SERVER, ToolRule, canonical
from agent_router.tools import rules, surface

VALID = ROOT / "fixtures/v1/valid"


def _load(contract: str, name: str) -> dict[str, Any]:
    document: dict[str, Any] = yaml.safe_load((VALID / contract / name).read_text())
    return document


#: What an operator would write for the reference integrations: the rules of a fixture.
RULES: list[dict[str, Any]] = _load("TrustedPolicy", "acme-with-tools.yaml")["tools"]


def trusted(**changes: Any) -> TrustedPolicy:
    return TrustedPolicy.parse({**_load("TrustedPolicy", "acme.yaml"), "tools": RULES, **changes})


CONFIG = ProjectConfig.parse(_load("ProjectConfig", "infra.yaml"))
PROJECT = ProjectPolicy.parse(_load("ProjectPolicy", "infra-inherit.yaml"))
TRUSTED = trusted()
POLICY = effective_policy(TRUSTED, PROJECT, CONFIG)
IN_FORCE = rules.in_force(TRUSTED)


def endpoint(name: str = "tools", **more: Any) -> EndpointBinding:
    given = {
        "name": name,
        "profiles": ["reviewer"],
        "transport": "streamable_http",
        "url": "http://127.0.0.1:8182/mcp",
        # An address without a credential is everybody's and is not used.
        "credential": "env:TOOLS_TOKEN",
    }
    if more.get("transport") == "stdio":
        # A process of the router's own is reached by nobody else.
        given.pop("credential")
    return EndpointBinding.parse({**given, **more})


# --- the contracts ------------------------------------------------------------------------------


def test_a_rule_names_tools_of_one_server_and_what_they_do() -> None:
    rule = ToolRule.parse(RULES[0])
    assert canonical(rule.server, rule.tools[0]) == "zabbix__host_get"
    for wrong, why in (
        ({"tools": []}, "tools"),
        ({"tools": ["host_get", "host_get"]}, "lists a tool twice"),
        ({"server": "za__bbix"}, "no '__'"),
        ({"server": "zabbix_"}, "does not end in '_'"),
        ({"server": RESERVED_SERVER}, "the router's own tools are given to no profile"),
        ({"effect": "harmless"}, "effect"),
        ({"effect": "write_external", "scope": {"kind": "jira", "argument": "key"}}, "a scope"),
        ({"scope": {"kind": "gitlab", "argument": "project"}}, "kind"),
    ):
        with pytest.raises(ValidationError, match=why):
            ToolRule.parse({**RULES[0], **wrong})


def test_the_trusted_policy_classifies_a_tool_once_and_under_a_capability_it_allows() -> None:
    assert len(TRUSTED.tools) == len(RULES)
    # No rules at all is the policy every existing installation has.
    assert TrustedPolicy.parse(_load("TrustedPolicy", "acme.yaml")).tools == ()
    twice = [*RULES, {**RULES[0], "capability": "read-repo", "tools": ["problem_get"]}]
    with pytest.raises(ValidationError, match="zabbix__problem_get"):
        trusted(tools=twice)
    with pytest.raises(ValidationError, match="allowed_capabilities"):
        trusted(tools=[{**RULES[0], "capability": "send-mail"}])


def test_rules_are_no_part_of_a_policy_that_has_none() -> None:
    """Existing installations keep the digests their version logs hold."""
    plain = TrustedPolicy.parse(_load("TrustedPolicy", "acme.yaml"))
    assert "tools" not in plain.model_dump(mode="json", exclude_defaults=True)
    assert plain.content_digest() != TRUSTED.content_digest()


def test_an_endpoint_says_which_server_it_is_or_is_a_gateway() -> None:
    assert endpoint().server is None
    assert endpoint(server="zabbix").server == "zabbix"
    stdio = {"transport": "stdio", "url": None, "command": ["/usr/bin/zabbix-mcp"]}
    assert endpoint(server="zabbix", **stdio).credential_env is None
    with_secret = endpoint(
        server="zabbix", credential="env:ZABBIX_TOKEN", credential_env="ZABBIX_API_TOKEN", **stdio
    )
    assert with_secret.credential_env == "ZABBIX_API_TOKEN"
    for wrong, why in (
        ({"server": RESERVED_SERVER}, "bound for no profile"),
        ({"server": "a__b"}, "no '__'"),
        ({"credential_env": "TOKEN"}, "credential_env"),
        ({"credential": "env:T", "credential_env": "TOKEN"}, "credential_env"),
        ({**stdio, "credential": "env:T"}, "credential_env"),
        ({**stdio, "credential": "env:T", "credential_env": "lower"}, "credential_env"),
    ):
        with pytest.raises(ValidationError, match=why):
            endpoint(**wrong)


def test_a_stdio_endpoint_says_which_program_it_is_and_where_it_starts() -> None:
    """A name that is looked up, and a directory that is whoever's, are not one endpoint."""
    stdio = {"transport": "stdio", "url": None, "server": "zabbix"}
    plain = endpoint(command=["/usr/bin/zabbix-mcp", "--config", "zabbix.yaml"], **stdio)
    assert (plain.cwd, plain.directory) == (None, "/")
    there = endpoint(command=["/usr/bin/zabbix-mcp"], cwd="/srv/zabbix mcp", **stdio)
    assert there.directory == "/srv/zabbix mcp"
    # Where it starts is part of what the endpoint is: bound another way, it is another.
    assert there.content_digest() != plain.content_digest()
    assert "cwd" not in plain.model_dump(mode="json", exclude_defaults=True)
    for command in (
        ["zabbix-mcp"],
        ["./zabbix-mcp"],
        ["bin/zabbix-mcp"],
        ["~/bin/zabbix-mcp"],
        ["/usr/bin/../bin/zabbix-mcp"],
        ["/usr//bin/zabbix-mcp"],
        ["npx", "-y", "zabbix-mcp"],
    ):
        with pytest.raises(ValidationError, match="names its program by its whole path"):
            endpoint(command=command, **stdio)
    for cwd in ("srv", "./srv", "~", "/srv/../etc", "/srv/", ""):
        with pytest.raises(ValidationError):
            endpoint(command=["/usr/bin/zabbix-mcp"], cwd=cwd, **stdio)
    # An address is not started anywhere.
    with pytest.raises(ValidationError, match="cwd is the directory a stdio endpoint"):
        endpoint(cwd="/srv")
    # A credential is put where the program reads it, never where an interpreter does.
    for name in (
        "PYTHONPATH",
        "PYTHONSTARTUP",
        "NODE_OPTIONS",
        "NODE_EXTRA_CA_CERTS",
        "RUBYOPT",
        "PERL5LIB",
        "JAVA_TOOL_OPTIONS",
        "CLASSPATH",
        "LD_PRELOAD",
        "HOME",
        "PATH",
    ):
        with pytest.raises(ValidationError, match="is not this endpoint's alone"):
            endpoint(
                command=["/usr/bin/zabbix-mcp"], credential="env:T", credential_env=name, **stdio
            )


# --- which tools a profile may be given -----------------------------------------------------


def test_every_tool_is_classified_under_its_canonical_name() -> None:
    assert sorted(IN_FORCE) == [
        "grafana__search_dashboards",
        "jira__addCommentToJiraIssue",
        "jira__getJiraIssue",
        "openviking__read",
        "repo__read_file",
        "repo__write_file",
        "tf__apply",
        "zabbix__host_get",
        "zabbix__problem_get",
    ]
    found = IN_FORCE["jira__getJiraIssue"]
    assert (found.server, found.tool, found.capability, found.effect) == (
        "jira",
        "getJiraIssue",
        "read-repo",
        "read",
    )
    assert found.scope is not None and found.scope.argument == "issueIdOrKey"
    assert rules.split("zabbix__host__get") == ("zabbix", "host__get")
    for name in ("host_get", "__host_get", "zabbix__", ""):
        assert rules.split(name) is None


def test_a_profile_is_given_what_its_capabilities_and_its_effects_allow() -> None:
    def names(profile: Any) -> list[str]:
        return sorted(rules.granted(IN_FORCE, POLICY, profile))

    monitoring = ["grafana__search_dashboards", "zabbix__host_get", "zabbix__problem_get"]
    assert names("planner") == [*monitoring[:1], "repo__read_file", *monitoring[1:]]
    assert names("reviewer") == names("planner")
    # A worker has no monitoring in this policy. It changes its worktree with its
    # runtime's own file tools: no MCP tool that writes is given to any profile,
    # because nothing binds such a write to one run's worktree (ADR 0012).
    assert names("worker") == ["repo__read_file"]
    assert {effects for effects in PROFILE_EFFECTS.values()} == {("read",)}
    # The router reads for the context, the scoped sources included. It writes nothing.
    assert names("router") == [
        "grafana__search_dashboards",
        "jira__getJiraIssue",
        "openviking__read",
        "repo__read_file",
        "zabbix__host_get",
        "zabbix__problem_get",
    ]
    # No profile changes what others see or a running system, whatever a rule says.
    for profile in PROFILE_EFFECTS:
        given = rules.granted(IN_FORCE, POLICY, profile)  # type: ignore[arg-type]
        assert not {"tf__apply", "jira__addCommentToJiraIssue"} & set(given)
        assert all(rule.effect in PROFILE_EFFECTS[profile] for rule in given.values())


def test_why_a_tool_is_not_a_profiles_is_said() -> None:
    def why(name: str, profile: Any) -> str | None:
        return rules.refusal(IN_FORCE[name], POLICY, profile)

    assert why("zabbix__host_get", "reviewer") is None
    assert why("tf__apply", "worker") == "a worker is given no tool that is 'deploy'"
    assert why("repo__write_file", "reviewer") == (
        "a reviewer is given no tool that is 'write_workspace'"
    )
    assert why("repo__write_file", "worker") == (
        "a worker is given no tool that is 'write_workspace'"
    )
    assert why("zabbix__host_get", "worker") == (
        "the worker of this project does not have capability 'monitoring-read'"
    )
    assert why("jira__getJiraIssue", "planner") == (
        "a tool that reads by the project's grant is called by the router only"
    )
    assert why("jira__getJiraIssue", "router") is None


def test_a_repository_narrows_what_its_profiles_are_given() -> None:
    narrowed = ProjectPolicy.parse(
        {
            **_load("ProjectPolicy", "infra-inherit.yaml"),
            "version": "7",
            "profiles": [{"profile": "reviewer", "capabilities": ["read-repo"]}],
        }
    )
    policy = effective_policy(TRUSTED, narrowed, CONFIG)
    assert sorted(rules.granted(IN_FORCE, policy, "reviewer")) == ["repo__read_file"]
    assert "zabbix__host_get" in rules.granted(IN_FORCE, policy, "planner")


def test_todays_policy_takes_from_a_runs_rules_and_never_gives() -> None:
    """A run is pinned to the rules it was accepted under, as far as the operator stands by them."""
    without = [rule for rule in RULES if rule["server"] != "grafana"]
    # Reclassified: what was a read is now a change others see.
    reclassified = [
        {**rule, "effect": "write_external"} if rule["server"] == "zabbix" else rule
        for rule in without
    ]
    more = [
        *RULES,
        {"capability": "monitoring-read", "server": "loki", "tools": ["query"], "effect": "read"},
    ]
    assert sorted(set(IN_FORCE) - set(rules.in_force(TRUSTED, trusted(tools=without)))) == [
        "grafana__search_dashboards"
    ]
    today = rules.in_force(TRUSTED, trusted(tools=reclassified, version="4"))
    assert not {name for name in today if name.startswith(("zabbix__", "grafana__"))}
    assert "repo__read_file" in today
    # A tool the operator classified after the run was accepted is not the run's.
    assert rules.in_force(TRUSTED, trusted(tools=more, version="4")) == IN_FORCE
    # The same holds for the capabilities: the restricted policy is what is asked.
    later = trusted(
        version="4",
        profiles=[
            {"profile": "planner", "capabilities": ["read-repo"]},
            {"profile": "reviewer", "capabilities": ["read-repo", "monitoring-read"]},
            {"profile": "worker", "capabilities": ["read-repo", "edit-files", "terraform"]},
        ],
    )
    left = restricted(POLICY, later)
    assert left is not None
    assert sorted(rules.granted(IN_FORCE, left, "planner")) == ["repo__read_file"]


# --- whether an endpoint may be used for a profile ------------------------------------------


def judged(binding: EndpointBinding, served: list[str], profile: Any) -> surface.Verdict:
    return surface.judge(binding, served, IN_FORCE, POLICY, profile)


def test_an_endpoint_that_serves_what_its_profile_may_have_is_used() -> None:
    gateway = endpoint("reviewer-tools")
    served = ["zabbix__host_get", "zabbix__problem_get", "repo__read_file"]
    verdict = judged(gateway, served, "reviewer")
    assert verdict.usable and verdict.problems() == []
    assert [tool.name for tool in verdict.tools] == sorted(served)
    # A direct endpoint is one server: its tools are named as that server names them.
    direct = endpoint("zabbix", server="zabbix")
    verdict = judged(direct, ["host_get", "problem_get"], "reviewer")
    assert verdict.usable
    assert [tool.name for tool in verdict.tools] == ["zabbix__host_get", "zabbix__problem_get"]
    assert surface.names_of(direct, ["host_get"]) == {"host_get": "zabbix__host_get"}
    # Nothing at all is a surface nobody objects to.
    assert judged(gateway, [], "reviewer").usable


def test_an_endpoint_that_serves_more_than_its_profile_may_have_is_not_used() -> None:
    """One rule. The endpoint and its credential reach everything it serves."""
    gateway = endpoint("reviewer-tools")
    fine = ["zabbix__host_get", "repo__read_file"]
    for extra, where, said in (
        ("zabbix__host_delete", "unclassified", "no rule classifies (zabbix__host_delete)"),
        ("mail__send", "unclassified", "no rule classifies (mail__send)"),
        ("search_tools", "operations", "a gateway's own operations"),
        ("repo__write_file", "beyond", "a reviewer is given no tool that is 'write_workspace'"),
        ("tf__apply", "beyond", "a reviewer is given no tool that is 'deploy'"),
        ("jira__getJiraIssue", "beyond", "is called by the router only"),
        ("agent-router__task_submit", "reserved", "cancel or start tasks through it"),
        ("agent-router__task_status", "reserved", "the router's own tools"),
    ):
        verdict = judged(gateway, [*fine, extra], "reviewer")
        assert not verdict.usable and verdict.tools == (), extra
        found = getattr(verdict, where)
        assert [item if isinstance(item, str) else item[0] for item in found] == [extra]
        (problem,) = verdict.problems()
        assert said in problem, problem
    # What is fine for one profile is too much for another.
    assert judged(gateway, ["repo__read_file"], "worker").usable
    assert not judged(gateway, ["zabbix__host_get"], "worker").usable
    # A tool that writes makes an endpoint nobody's, a worker's included.
    assert not judged(gateway, ["repo__read_file", "repo__write_file"], "worker").usable
    # A direct endpoint is judged the same way, by the server it says it is.
    direct = endpoint("zabbix", server="zabbix")
    verdict = judged(direct, ["host_get", "host_delete"], "reviewer")
    assert verdict.unclassified == ("host_delete",) and not verdict.usable
    # And it cannot be the router's own server.
    assert not judged(endpoint("r", server="repo"), ["task_submit"], "reviewer").usable


def test_an_address_without_a_credential_is_nobodys_surface() -> None:
    """Whatever it serves: every process that reaches the address has its tools."""
    for transport, url in (
        ("streamable_http", "http://127.0.0.1:8182/mcp"),
        ("sse", "http://h/sse"),
    ):
        open_ = endpoint("open", transport=transport, url=url, credential=None)
        verdict = judged(open_, ["zabbix__host_get"], "reviewer")
        assert not verdict.usable and verdict.tools == ()
        assert "has no credential" in (surface.misbound(open_) or "")
        assert verdict.problems() == [surface.misbound(open_)]
    # A process the router starts itself is reached through its own pipes.
    local = endpoint(
        "local", transport="stdio", url=None, command=["/usr/bin/zabbix-mcp"], server="zabbix"
    )
    assert surface.misbound(local) is None and judged(local, ["host_get"], "reviewer").usable


def test_a_source_reached_through_the_router_is_judged_tool_by_tool() -> None:
    """The person's own gateway (ADR 0026): it serves everything of theirs, and is never handed
    to anybody, so what a profile may not have is only left out."""
    own = endpoint("own", credential=None, through_router=True, profiles=["worker", "reviewer"])
    served = [
        "jira__getJiraIssue",
        "jira__addCommentToJiraIssue",
        "repo__write_file",
        "zabbix__host_delete",
        "search_tools",
        "call_tool",
        "inner__call_tool",
        "agent-router__task_submit",
        "zabbix__host_get",
    ]
    verdict = judged(own, served, "reviewer")
    assert verdict.usable and verdict.problems() == []
    # A scoped read is a child's too: every call of it is held to the grant by the broker.
    assert [tool.name for tool in verdict.tools] == ["jira__getJiraIssue", "zabbix__host_get"]
    assert sorted(verdict.unclassified) == ["zabbix__host_delete"]
    # A gateway's own operations, its own or a gateway's behind it: no rule can classify them.
    assert verdict.operations == ("call_tool", "inner__call_tool", "search_tools")
    assert sorted(name for name, _ in verdict.beyond) == [
        "jira__addCommentToJiraIssue",
        "repo__write_file",
    ]
    assert verdict.reserved == ("agent-router__task_submit",)
    # No profile is given a write through it, a worker's included.
    assert [tool.name for tool in judged(own, served, "worker").tools] == ["jira__getJiraIssue"]
    # The same endpoint handed to a client is nobody's.
    handed = judged(endpoint("handed", profiles=["reviewer"]), served, "reviewer")
    assert not handed.usable
    assert any("a gateway's own operations" in why for why in handed.problems())
    # What it gives a profile is not reported missing: a scoped read through the broker
    # realizes its capability as any other read does, however the verdicts are handed over.
    assert surface.missing([verdict], IN_FORCE, POLICY, "reviewer") == {}
    assert surface.missing(iter([verdict]), IN_FORCE, POLICY, "reviewer") == {}
    # A read its server says changes something is not given, through the router or not.
    says = frozenset({"zabbix__host_get"})
    vetoed = surface.judge(own, served, IN_FORCE, POLICY, "reviewer", changes=says)
    assert vetoed.usable and vetoed.contradicted == ("zabbix__host_get",)
    assert [tool.name for tool in vetoed.tools] == ["jira__getJiraIssue"]
    # Its scoped read vetoed, its capability is missing; the rule that would give it through
    # the router is named, not said to be none.
    reader = frozenset({"jira__getJiraIssue"})
    lost = surface.judge(own, served, IN_FORCE, POLICY, "reviewer", changes=reader)
    gap = surface.missing([lost], IN_FORCE, POLICY, "reviewer")
    assert "jira__getJiraIssue" in gap[IN_FORCE["jira__getJiraIssue"].capability]
    direct = endpoint("handed", profiles=["reviewer"])
    fine = ["zabbix__host_get", "zabbix__problem_get"]
    assert judged(direct, fine, "reviewer").usable
    handed_vetoed = surface.judge(direct, fine, IN_FORCE, POLICY, "reviewer", changes=says)
    assert not handed_vetoed.usable and handed_vetoed.tools == ()


@pytest.mark.parametrize(
    ("url", "fine"),
    [
        ("http://127.0.0.1:8180/mcp", True),
        ("http://localhost:8180/mcp", True),
        ("https://ov.example/mcp", True),
        ("http://ov.example/mcp", False),
    ],
)
def test_a_source_reached_through_the_router_is_reached_on_this_machine_or_over_tls(
    url: str, fine: bool
) -> None:
    for credential in (None, "env:OV_KEY"):
        own = endpoint("own", url=url, credential=credential, through_router=True)
        assert (surface.misbound(own) is None) is fine, (url, credential)
        assert judged(own, ["zabbix__host_get"], "reviewer").usable is fine


def test_a_long_list_of_what_is_too_much_is_cut_for_the_reader() -> None:
    served = [f"zabbix__thing_{index}" for index in range(12)]
    (problem,) = judged(endpoint(), served, "reviewer").problems()
    assert problem.startswith("it serves 12 tool(s) no rule classifies (")
    assert problem.endswith("and 7 more)") and problem.count("zabbix__thing_") == 5


def test_a_capability_no_usable_endpoint_serves_is_missing() -> None:
    gateway = endpoint("reviewer-tools")
    verdicts = [judged(gateway, ["zabbix__host_get"], "reviewer")]
    assert surface.missing(verdicts, IN_FORCE, POLICY, "reviewer") == {
        "read-repo": ("repo__read_file",)
    }
    # An endpoint that is not used serves nothing.
    verdicts = [judged(gateway, ["zabbix__host_get", "repo__read_file", "mail__send"], "reviewer")]
    assert sorted(surface.missing(verdicts, IN_FORCE, POLICY, "reviewer")) == [
        "monitoring-read",
        "read-repo",
    ]
    both = [
        judged(gateway, ["zabbix__host_get"], "reviewer"),
        judged(endpoint("repo", server="repo"), ["read_file"], "reviewer"),
    ]
    assert surface.missing(both, IN_FORCE, POLICY, "reviewer") == {}


def test_what_is_missing_is_asked_from_the_capabilities_and_not_from_the_rules() -> None:
    """No rule and no endpoint is not a clean report: it is everything missing."""
    held = sorted(rules.capabilities(POLICY, "reviewer"))
    assert held == ["monitoring-read", "read-repo"]
    # A capability with no tools beside it is one no rule classifies a tool for.
    assert surface.missing([], {}, POLICY, "reviewer") == {"monitoring-read": (), "read-repo": ()}
    assert surface.missing([], IN_FORCE, POLICY, "reviewer") == {
        "monitoring-read": (
            "grafana__search_dashboards",
            "zabbix__host_get",
            "zabbix__problem_get",
        ),
        "read-repo": ("repo__read_file",),
    }
    # A worker holds capabilities whose only tools write: nothing can serve those.
    lacking = surface.missing([], IN_FORCE, POLICY, "worker")
    assert lacking["read-repo"] == ("repo__read_file",)
    assert {capability for capability, tools in lacking.items() if not tools} >= {"edit-files"}
    # What a task needs narrows the question, and a need nobody holds is missing too.
    gateway = endpoint("reviewer-tools")
    verdicts = [judged(gateway, ["zabbix__host_get"], "reviewer")]
    assert surface.missing(verdicts, IN_FORCE, POLICY, "reviewer", {"monitoring-read"}) == {}
    assert surface.missing(verdicts, IN_FORCE, POLICY, "reviewer", {"read-repo", "terraform"}) == {
        "read-repo": ("repo__read_file",),
        "terraform": (),
    }


@pytest.mark.parametrize(
    ("name", "kept"),
    [
        ("call_tool", True),
        ("search_tools", True),
        ("inner__call_tool", True),
        ("outer__inner__search_tools", True),
        ("agent-router__task_status", True),
        ("jira__getJiraIssue", False),
        ("jira__call_tools", False),
        ("agent-routerx__task_status", False),
    ],
)
def test_the_router_s_own_tools_and_a_gateway_s_own_operations_are_nobody_s(
    name: str, kept: bool
) -> None:
    from agent_router.contracts.tools import reserved

    assert reserved(name) is kept


@pytest.mark.parametrize("tool", ["call_tool", "search_tools"])
def test_no_rule_classifies_a_gateway_s_own_operation(tool: str) -> None:
    with pytest.raises(ValidationError, match="a gateway's own operation"):
        ToolRule.parse(
            {"capability": "read-repo", "server": "inner", "tools": [tool], "effect": "read"}
        )
