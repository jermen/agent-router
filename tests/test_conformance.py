"""The check of an installation's endpoints against its policy, on real servers."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from typing import Any

import anyio
from mcp_servers import Fake, gateway, http
from test_broker import JIRA, NOW, OPENVIKING, REPO_READ, ZABBIX, bound, said
from test_tools import IN_FORCE, POLICY

from agent_router.config.credentials import CredentialError, Secret
from agent_router.contracts.project import EndpointBinding
from agent_router.tools import conformance
from agent_router.tools.conformance import Report


def checked(
    bindings: list[EndpointBinding], tokens: dict[str, str], rules: Any = IN_FORCE
) -> Report:
    def secret(binding: EndpointBinding) -> Secret | None:
        if binding.credential is None:
            return None
        if binding.name not in tokens:
            raise CredentialError(f"{binding.credential} is not set (/home/person/.secrets)")
        return Secret(tokens[binding.name])

    async def run() -> Report:
        return await conformance.check(POLICY, rules, bindings, secret, lambda: NOW, timeout=5.0)

    return anyio.run(run)


#: Capabilities that are about a runtime's own tools: no MCP tool any profile may
#: have is classified for them, and the check says so and fails nobody for it.
OWN = {"edit-files": (), "terraform": ()}


@contextlib.contextmanager
def installation(
    **more: dict[str, Any],
) -> Iterator[tuple[list[EndpointBinding], dict[str, str], dict[str, Fake]]]:
    """A gateway for each surface, each behind a token of its own (ADR 0007)."""
    fakes = {
        "readers": gateway({"zabbix": ZABBIX, "repo": REPO_READ, **more.get("readers", {})}),
        "worker": gateway({"repo": REPO_READ, **more.get("worker", {})}),
        "router": gateway({"zabbix": ZABBIX, "jira": JIRA, "openviking": OPENVIKING}),
    }
    tokens = {name: f"{name}-token" for name in fakes}
    with contextlib.ExitStack() as served:
        url = {name: served.enter_context(http(fake, tokens[name])) for name, fake in fakes.items()}
        yield (
            [
                bound("readers", url["readers"], ["planner", "reviewer"]),
                bound("worker", url["worker"], ["worker"]),
                bound("router", url["router"], ["router"]),
            ],
            tokens,
            fakes,
        )


def test_an_installation_whose_endpoints_are_what_the_policy_takes_them_for() -> None:
    with installation() as (bindings, tokens, fakes):
        report = checked(bindings, tokens)
    assert report.ok
    assert [one.binding.name for one in report.endpoints] == ["readers", "worker", "router"]
    readers = report.endpoints[0]
    assert list(readers.verdicts) == ["planner", "reviewer"] and readers.notes == ()
    assert [tool.name for tool in readers.verdicts["reviewer"].tools] == [
        "repo__read_file",
        "zabbix__host_get",
        "zabbix__problem_get",
    ]
    # Every capability an MCP tool is classified for is served.
    assert all(not tools for gaps in report.missing.values() for tools in gaps.values())
    assert conformance.lines(report) == [
        "readers (gateway, streamable_http, 3 tool(s), calls itself 'gridctl-gateway')",
        "  planner   ok: 3 tool(s)",
        "  reviewer  ok: 3 tool(s)",
        "worker (gateway, streamable_http, 1 tool(s), calls itself 'gridctl-gateway')",
        "  worker    ok: 1 tool(s)",
        "router (gateway, streamable_http, 4 tool(s), calls itself 'gridctl-gateway')",
        "  router    ok: 4 tool(s)",
        "router: no rule classifies an MCP tool a router may have for: edit-files, terraform",
        "worker: no rule classifies an MCP tool a worker may have for: edit-files, terraform",
    ]
    for name, fake in fakes.items():
        # Nothing was called, and every credential went to its own endpoint only:
        # each was asked once with it, once with none and once with a made-up one.
        assert fake.calls == []
        mine = f"Bearer {tokens[name]}"
        assert mine in fake.presented and "" in fake.presented
        others = {f"Bearer {token}" for other, token in tokens.items() if other != name}
        assert not others & set(fake.presented)
        assert len({shown for shown in fake.presented if shown not in (mine, "")}) == 1


def test_the_check_decides_as_a_call_and_a_clients_configuration_do() -> None:
    """One decision, asked three ways: what the check calls unusable is not used, and back."""
    from test_broker import REVIEWER, WORKER, Stack

    from agent_router.tools import projection

    more = {"readers": {"tf": {"apply": said}}}
    for case in ({}, more):
        with installation(**case) as (bindings, tokens, _):
            report = checked(bindings, tokens)
            stack = Stack(bindings)
            stack.tokens.update(tokens)
            for caller, tool in ((REVIEWER, "zabbix__host_get"), (WORKER, "repo__read_file")):
                by_check = any(
                    one.verdicts[caller.profile].usable
                    and tool in [served.name for served in one.verdicts[caller.profile].tools]
                    for one in report.endpoints
                    if caller.profile in one.verdicts
                )
                called = stack.call(caller, tool).outcome == "ok"

                async def given(
                    profile: Any = caller.profile, stack: Stack = stack
                ) -> tuple[str, ...]:
                    return (await projection.for_run(stack.broker, profile, "codex")).endpoints

                projected = bool(anyio.run(given))
                assert by_check == called == projected, (case, caller.profile)


def test_an_endpoint_that_serves_more_or_cannot_be_asked_is_reported_for_its_profiles() -> None:
    more = {"readers": {"tf": {"apply": said}}, "worker": {"agent-router": {"task_submit": said}}}
    with installation(**more) as (bindings, tokens, fakes):
        gone = bound("gone", "http://127.0.0.1:9/mcp", ["reviewer"])
        wrong = bound("revoked", bindings[2].url or "", ["router"])
        absent = bound("absent", bindings[0].url or "", ["planner"])
        report = checked([*bindings, gone, wrong], {**tokens, "gone": "x", "revoked": "stale"})
        asked = {name: len(fake.presented) for name, fake in fakes.items()}
        # The same installation with one endpoint whose credential is not there.
        lacking = checked([*bindings, absent], tokens)
        unasked = {name: len(fake.presented) for name, fake in fakes.items()} == asked
    assert not report.ok
    by_name = {one.binding.name: one for one in report.endpoints}
    assert not by_name["readers"].ok and by_name["router"].ok
    assert (
        "a reviewer may not have (tf__apply)"
        in by_name["readers"].verdicts["reviewer"].problems()[0]
    )
    assert "the router's own tools" in by_name["worker"].verdicts["worker"].problems()[0]
    assert by_name["gone"].verdicts["reviewer"].failure == "unavailable"
    assert by_name["gone"].inventory is None
    # A credential the endpoint no longer takes is told apart from one that is not there,
    # and one that is not there is an endpoint that is reported, in the router's words.
    assert by_name["revoked"].verdicts["router"].failure == "unauthenticated"
    there = {one.binding.name: one for one in lacking.endpoints}
    missing_one = there["absent"].verdicts["planner"]
    assert (missing_one.usable, missing_one.failure) == (False, "unavailable")
    assert missing_one.problems() == [
        "it could not be asked what it serves: the credential bound to the endpoint could "
        "not be read"
    ]
    # While it is not there, no other endpoint is known to be opened by another value than
    # it: none is used, and none was sent anything, its own credential included.
    assert not lacking.ok and unasked
    for name in ("readers", "worker", "router"):
        for verdict in there[name].verdicts.values():
            assert (verdict.usable, verdict.failure) == (False, "unavailable")
            assert verdict.problems() == [
                "it could not be asked what it serves: the credential of 1 other endpoint(s) "
                "could not be read, so whether one of them is opened by this endpoint's "
                "credential is not known"
            ]
        assert there[name].inventory is None
    said_ = conformance.lines(report) + conformance.lines(lacking)
    assert "/home/person" not in "\n".join(said_) and "is not set" not in "\n".join(said_)
    said_ = conformance.lines(report)
    assert "  reviewer  NOT USED: it serves 1 tool(s) a reviewer may not have (tf__apply): " in (
        "\n".join(said_)
    )
    # What the profiles then lack is said by capability, with the tools that would do.
    reading = {
        "monitoring-read": (
            "grafana__search_dashboards",
            "zabbix__host_get",
            "zabbix__problem_get",
        ),
        "read-repo": ("repo__read_file",),
    }
    assert report.missing == {
        "router": OWN,
        "planner": reading,
        "reviewer": reading,
        "worker": {**OWN, "read-repo": ("repo__read_file",)},
    }
    assert "worker: no usable endpoint serves capability 'read-repo' (repo__read_file)" in said_


def test_nothing_classified_and_nothing_bound_is_not_a_clean_report() -> None:
    """Asked from what the profiles hold: with no rule, all of it is missing and is said."""
    report = checked([], {}, rules={})
    assert report.endpoints == () and report.ok
    held = {"monitoring-read": (), "read-repo": ()}
    assert report.missing["reviewer"] == held and report.missing["planner"] == held
    assert set(report.missing) == {"router", "planner", "reviewer", "worker"}
    assert conformance.lines(report)[2] == (
        "reviewer: no rule classifies an MCP tool a reviewer may have for: "
        "monitoring-read, read-repo"
    )
    # With rules and no endpoint, each capability is missing with the tools that would do.
    report = checked([], {})
    assert report.missing["reviewer"]["read-repo"] == ("repo__read_file",)
    assert "reviewer: no usable endpoint serves capability 'read-repo' (repo__read_file)" in (
        conformance.lines(report)
    )


def test_an_endpoint_that_answers_anybody_is_nobodys_surface() -> None:
    open_one, unguarded = gateway({"zabbix": ZABBIX}), gateway({"repo": REPO_READ})
    with http(open_one, None) as one, http(unguarded, None) as two:
        report = checked(
            [
                bound("open", one, ["reviewer"], credential=None),
                bound("unguarded", two, ["reviewer"]),
            ],
            {"unguarded": "a-token"},
        )
    first, second = report.endpoints
    assert not first.ok and not second.ok and not report.ok
    # Bound without a credential: it is not asked at all.
    assert first.inventory is None and open_one.presented == []
    assert first.verdicts["reviewer"].problems() == [
        "it is reached over the network and has no credential: every process that reaches "
        "its address has its tools, a run of another profile included"
    ]
    # Bound with one that the endpoint does not ask for.
    assert second.verdicts["reviewer"].exposed == (
        "a caller that presents no credential",
        "a caller with a credential that is not its own",
    )
    said_ = "\n".join(conformance.lines(report))
    assert "  reviewer  NOT USED: it does not refuse a caller that presents no credential: " in (
        said_
    )
    assert "a-token" not in said_
    # A surface that is not used serves no capability: both are missing for the reviewer.
    assert set(report.missing["reviewer"]) == {"monitoring-read", "read-repo"}


def test_two_endpoints_behind_one_credential_value_are_one_surface() -> None:
    """Two references can resolve to one value. The bindings cannot see that; the check does."""
    with (
        installation() as (bindings, tokens, fakes),
        http(gateway({"repo": REPO_READ}), tokens["readers"]) as url,
    ):
        shared = bound("worker", url, ["worker"])
        report = checked([bindings[0], shared], tokens | {"worker": tokens["readers"]})
    # Neither is used, and each is told which other one the value opens.
    assert [one.ok for one in report.endpoints] == [False, False]
    assert report.endpoints[1].verdicts["worker"].problems() == [
        "it is opened by the same credential value as endpoint 'readers': the two are one "
        "surface, whatever they are bound for"
    ]
    assert "endpoint 'worker'" in report.endpoints[0].verdicts["reviewer"].problems()[0]
    # Neither was asked anything with a credential that also opens the other.
    assert fakes["readers"].presented == []
    assert "readers-token" not in "\n".join(conformance.lines(report))


def test_a_group_endpoint_is_not_asked_and_resources_are_said() -> None:
    fake = gateway({"zabbix": ZABBIX})
    documented = Fake(dict(ZABBIX), resources=True, templates=True)
    with http(fake, "group-token-0001") as url, http(documented, "direct-token-0002") as other:
        group = bound("group", url.replace("/mcp", "/groups/readers/mcp"), ["reviewer"])
        report = checked(
            [group, bound("zabbix", other, ["reviewer"], server="zabbix")],
            {"group": "group-token-0001", "zabbix": "direct-token-0002"},
        )
    first, second = report.endpoints
    # Its credential is not sent to an endpoint that is not used.
    assert fake.presented == [] and first.inventory is None
    assert "it is a group endpoint of a gateway" in first.verdicts["reviewer"].problems()[0]
    # A resource and a template: both are something a runtime given the endpoint can read.
    assert second.ok and second.notes == (
        "it also offers 2 resource(s). No rule classifies those: the router "
        "reads none, and a runtime that is given the endpoint can read them all",
    )
    assert "  note: it also offers 2 resource(s)" in "\n".join(conformance.lines(report))
    assert "zabbix (server zabbix, streamable_http, 2 tool(s), calls itself 'fake')" in (
        conformance.lines(report)
    )


def test_a_listing_an_endpoint_announces_and_does_not_answer_is_said_and_not_taken_for_none() -> (
    None
):
    broken = Fake(dict(ZABBIX), resources=True, templates=True, fails=("templates",))
    with http(broken, "direct-token-0002") as url:
        report = checked(
            [bound("zabbix", url, ["reviewer"], server="zabbix")], {"zabbix": "direct-token-0002"}
        )
    (one,) = report.endpoints
    assert one.ok and one.inventory is not None and one.inventory.resources is None
    assert one.notes == (
        "it announces resources and did not list them: how many a runtime that is given the "
        "endpoint can read is not known",
    )


def test_a_gateway_that_lists_by_search_is_checked_by_all_it_reaches() -> None:
    hidden = gateway({"zabbix": ZABBIX, "tf": {"apply": said}}, deferred=True)
    with http(hidden, "group-token-0001") as url:
        report = checked([bound("readers", url, ["reviewer"])], {"readers": "group-token-0001"})
    (one,) = report.endpoints
    assert one.inventory is not None and one.inventory.deferred
    assert "tf__apply" in one.verdicts["reviewer"].problems()[0]
    assert "deferred discovery, 3 tool(s)" in conformance.lines(report)[0]
    # The gateway was asked for its list by its own search, with an empty query,
    # and no tool of a server was called.
    assert {name for name, _ in hidden.calls} == {"search_tools"}
    assert all(not arguments.get("query") for _, arguments in hidden.calls)


def test_an_endpoint_that_calls_itself_a_group_is_said_whatever_its_address() -> None:
    """A group endpoint behind another address lists like a surface. Its own name gives it away.

    GridCTL announces a group's endpoint as ``<gateway>/<group>``. That is the
    server's word and proves nothing, so it stops nothing: the operator is told.
    """
    group = gateway({"zabbix": ZABBIX, "repo": REPO_READ})
    group.name = "autoroute-reviewer/readers"
    with http(group, "group-token-0001") as url:
        report = checked([bound("readers", url, ["reviewer"])], {"readers": "group-token-0001"})
    (one,) = report.endpoints
    assert one.ok and one.verdicts["reviewer"].usable
    (note,) = one.notes
    assert note.startswith(
        "it calls itself 'autoroute-reviewer/readers', as a group endpoint of a GridCTL gateway "
        "does ('<gateway>/<group>')."
    )
    assert "  note: it calls itself 'autoroute-reviewer/readers'" in "\n".join(
        conformance.lines(report)
    )
    # A direct endpoint is one server and no gateway: its name is its own business.
    direct = Fake(dict(ZABBIX), name="vendor/zabbix-mcp")
    with http(direct, "direct-token-0002") as url:
        report = checked(
            [bound("zabbix", url, ["reviewer"], server="zabbix")], {"zabbix": "direct-token-0002"}
        )
    assert report.endpoints[0].notes == ()
