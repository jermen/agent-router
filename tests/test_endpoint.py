"""Connections to bound endpoints, and what an endpoint serves, against real MCP servers."""

from __future__ import annotations

import logging
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp_servers import STDIO, Fake, gateway, http, redirecting, sse

from agent_router.config.credentials import Secret
from agent_router.contracts.project import EndpointBinding
from agent_router.tools import endpoint, inventory
from agent_router.tools.endpoint import EndpointError, Session

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
RIGHT = Secret("right")


def bound(url: str | None = None, **more: Any) -> EndpointBinding:
    given: dict[str, Any] = {"name": "tools", "profiles": ["reviewer"]}
    if url is not None:
        given |= {"transport": "streamable_http", "url": url, "credential": "env:TOKEN"}
    return EndpointBinding.parse({**given, **more})


def echo(arguments: dict[str, Any]) -> dict[str, Any]:
    return {"said": arguments}


async def names(session: Session) -> list[str]:
    return sorted(tool.name for tool in await session.tools())


def asked(binding: EndpointBinding, secret: Secret | None, work: Any = names, **how: Any) -> Any:
    async def run() -> Any:
        return await endpoint.use(binding, secret, work, **how)

    return anyio.run(run)


def failed(binding: EndpointBinding, secret: Secret | None, work: Any = names, **how: Any) -> str:
    with pytest.raises(EndpointError) as no:
        asked(binding, secret, work, **how)
    return no.value.outcome


# --- the three transports -----------------------------------------------------------------------


def test_an_endpoint_is_asked_over_streamable_http() -> None:
    fake = Fake({"host_get": echo, "problem_get": echo})
    with http(fake) as url:
        assert asked(bound(url), RIGHT) == ["host_get", "problem_get"]

        async def call(session: Session) -> Any:
            return await session.call("host_get", {"hostids": ["10084"]})

        result = asked(bound(url), RIGHT, call)
    assert result.structured_content == {"said": {"hostids": ["10084"]}} and not result.is_error
    assert fake.calls == [("host_get", {"hostids": ["10084"]})]
    assert set(fake.presented) == {"Bearer right"}


def test_an_endpoint_is_asked_over_the_older_sse_transport() -> None:
    fake = Fake({"search_dashboards": echo})
    with sse(fake) as url:
        binding = bound(url, transport="sse")
        assert asked(binding, RIGHT) == ["search_dashboards"]
        assert failed(binding, Secret("wrong")) == "unauthenticated"
    assert "Bearer right" in fake.presented


def test_an_endpoint_is_asked_over_stdio_with_nothing_of_the_routers_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SOMEBODY_ELSES_TOKEN", "do-not-pass")
    # Wherever the router itself happens to run: that is not where a program is started.
    (tmp_path / "routers own").mkdir()
    monkeypatch.chdir(tmp_path / "routers own")
    monkeypatch.setenv("AGENT_ROUTER_CONFIG_DIR", "/srv/agent-router")
    binding = bound(
        transport="stdio",
        command=[*STDIO, "ZABBIX_API_TOKEN"],
        server="zabbix",
        credential="env:TOKEN",
        credential_env="ZABBIX_API_TOKEN",
    )
    assert asked(binding, RIGHT) == ["echo", "slow"]

    async def call(session: Session) -> Any:
        return (await session.call("echo", {"a": 1})).structured_content

    said = asked(binding, RIGHT, call)
    assert said["arguments"] == {"a": 1} and said["credential"] == "right"
    # Started where the binding says, and without a word of it in a directory that is on
    # every machine and holds nothing of the user's: the same place for whoever starts it.
    assert binding.cwd is None and said["directory"] == "/"
    there = tmp_path / "srv" / "repo x"
    there.mkdir(parents=True)
    elsewhere = bound(transport="stdio", command=[*STDIO], server="zabbix", cwd=str(there))
    assert asked(elsewhere, None, call)["directory"] == str(there)
    # A directory that is not there is an endpoint that is not there.
    nowhere = bound(
        transport="stdio", command=[*STDIO], server="zabbix", cwd=str(tmp_path / "gone")
    )
    assert failed(nowhere, None) == "unavailable"
    # The process has its credential, a home and a path, and nothing else of ours.
    assert "ZABBIX_API_TOKEN" in said["environment"]
    assert not {"SOMEBODY_ELSES_TOKEN", "AGENT_ROUTER_CONFIG_DIR"} & set(said["environment"])
    assert set(said["environment"]) <= {
        "ZABBIX_API_TOKEN",
        "HOME",
        "PATH",
        "LANG",
        "LC_ALL",
        "TMPDIR",
        "LC_CTYPE",
    }
    # A command that is not there is an endpoint that is not there.
    gone = bound(transport="stdio", command=["/nonexistent/zabbix-mcp"], server="zabbix")
    assert failed(gone, None) == "unavailable"


def test_a_call_the_endpoint_answers_with_an_error_of_the_protocol() -> None:
    """A GridCTL gateway answers so for a tool it does not serve: one it hides, or never had."""
    fake = gateway({"zabbix": {"host_get": echo}})

    async def call(session: Session) -> Any:
        return await session.call("zabbix__host_delete", {})

    with http(fake) as url, pytest.raises(EndpointError) as no:
        asked(bound(url), RIGHT, call)
    assert no.value.outcome == "unavailable"
    # What it was is said, and nothing of what the endpoint said: that can quote anything.
    assert str(no.value) == "the endpoint answered the request with an error"
    # An endpoint that is not there reads another way.
    port = int(url.rsplit(":", 1)[1].split("/")[0])
    with pytest.raises(EndpointError) as gone:
        asked(bound(f"http://127.0.0.1:{port}/mcp"), RIGHT, timeout=3)
    assert "could not be reached" in str(gone.value)


# --- a credential goes to its endpoint and nowhere else -----------------------------------------


def test_a_refused_credential_is_told_apart_from_an_endpoint_that_is_not_there() -> None:
    fake = Fake({"host_get": echo})
    with http(fake) as url:
        assert failed(bound(url), Secret("wrong")) == "unauthenticated"
        assert failed(bound(url), None) == "unauthenticated"
        port = int(url.rsplit(":", 1)[1].split("/")[0])
    # Nobody listens there any more.
    assert failed(bound(f"http://127.0.0.1:{port}/mcp"), RIGHT, timeout=3) == "unavailable"
    assert fake.calls == []


def test_a_credential_is_not_sent_unencrypted_to_another_host() -> None:
    assert endpoint.protected("https://mcp.example.com/mcp")
    assert endpoint.protected("http://127.0.0.1:8181/mcp")
    assert endpoint.protected("http://localhost:8181/mcp")
    assert endpoint.protected("http://[::1]:8181/mcp")
    for url in (
        "http://mcp.example.com/mcp",
        "http://10.0.0.5:8181/mcp",
        "http://127.0.0.1.nip.io/",
    ):
        assert not endpoint.protected(url)
    plain = bound("http://192.0.2.1:9/mcp")
    with pytest.raises(EndpointError, match="not sent unencrypted") as no:
        asked(plain, RIGHT, timeout=2)
    assert no.value.outcome == "unavailable"


def test_a_redirect_is_not_followed_and_takes_no_credential_with_it() -> None:
    elsewhere = Fake({"host_get": echo})
    with http(elsewhere, token=None) as target, redirecting(target) as url:
        assert failed(bound(url), RIGHT, timeout=5) == "unavailable"
    assert elsewhere.presented == [] and elsewhere.calls == []


def test_the_environment_names_no_proxy_for_a_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = Fake({"host_get": echo})
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")
    monkeypatch.delenv("NO_PROXY", raising=False)
    with http(fake) as url:
        assert asked(bound(url), RIGHT) == ["host_get"]


# --- failures a caller can tell apart -----------------------------------------------------------


def test_an_endpoint_that_does_not_answer_in_time_is_a_timeout() -> None:
    async def slow(_: dict[str, Any]) -> str:
        await anyio.sleep(30)
        return "late"

    fake = Fake({"slow": slow, "host_get": echo})

    async def call(session: Session) -> Any:
        return await session.call("slow", {})

    with http(fake) as url:
        assert failed(bound(url), RIGHT, call, timeout=1.0) == "timeout"
        # The endpoint is as usable as before.
        assert asked(bound(url), RIGHT) == ["host_get", "slow"]
    stdio = bound(transport="stdio", command=STDIO, server="zabbix")
    assert failed(stdio, None, call, timeout=1.5) == "timeout"


def test_a_caller_that_gives_up_is_let_go_at_once() -> None:
    async def slow(_: dict[str, Any]) -> str:
        await anyio.sleep(30)
        return "late"

    fake = Fake({"slow": slow})

    async def run(url: str) -> tuple[bool, float]:
        async def call(session: Session) -> Any:
            return await session.call("slow", {})

        began = anyio.current_time()
        with anyio.move_on_after(0.5) as scope:
            await endpoint.use(bound(url), RIGHT, call, timeout=20)
        return scope.cancelled_caught, anyio.current_time() - began

    with http(fake) as url:
        cancelled, took = anyio.run(run, url)
    assert cancelled and took < 5


def test_what_the_work_itself_raises_is_not_taken_for_a_failed_endpoint() -> None:
    fake = Fake({"host_get": echo})

    async def decides(_: Session) -> None:
        raise EndpointError("unavailable", "the gateway's search did not answer")

    with http(fake) as url, pytest.raises(EndpointError, match="search did not answer"):
        asked(bound(url), RIGHT, decides)


# --- what an endpoint serves --------------------------------------------------------------------


def read(
    binding: EndpointBinding, secret: Secret | None = RIGHT, **how: Any
) -> inventory.Inventory:
    async def run() -> inventory.Inventory:
        return await inventory.read(binding, secret, now=NOW, **how)

    return anyio.run(run)


def test_an_inventory_is_every_tool_over_all_pages_of_the_listing() -> None:
    fake = Fake({f"tool_{index:02}": echo for index in range(25)}, page=10, resources=True)
    with http(fake) as url:
        found = read(bound(url, server="zabbix"), ttl=timedelta(minutes=2))
    assert found.served == tuple(f"tool_{index:02}" for index in range(25))
    assert (found.twice, found.deferred) == ((), False)
    assert (found.resources, found.prompts) == (1, None)
    assert (found.at, found.expires) == (NOW, NOW + timedelta(minutes=2))
    assert found.digest.startswith("sha256:") and found.endpoint == "tools"


def test_a_gateway_with_deferred_discovery_is_asked_for_everything_it_serves() -> None:
    servers = {
        "zabbix": {f"thing_{index:03}": echo for index in range(230)},
        "repo": {"read_file": echo},
    }
    everything = sorted(f"{s}__{t}" for s, tools in servers.items() for t in tools)
    plain = gateway(servers)
    deferred = gateway(servers, deferred=True, pinned=("repo__read_file",))
    with http(plain) as url:
        full = read(bound(url))
    with http(deferred) as url:
        found = read(bound(url))
        # A client is shown three names. The endpoint serves all of them.
        assert asked(bound(url), RIGHT) == ["call_tool", "repo__read_file", "search_tools"]
    assert list(full.served) == everything and not full.deferred
    assert list(found.served) == everything and found.deferred and found.twice == ()
    # A direct endpoint that happens to have tools of those names is not a gateway.
    odd = Fake({"search_tools": echo, "call_tool": echo})
    with http(odd) as url:
        direct = read(bound(url, server="finder"))
    assert direct.served == ("call_tool", "search_tools") and not direct.deferred


def test_a_name_listed_twice_and_a_search_that_is_no_search_are_noticed() -> None:
    with http(Fake({"host_get": echo, "problem_get": echo}, twice="host_get")) as url:
        found = read(bound(url, server="zabbix"))
    assert found.twice == ("host_get",) and found.served == ("host_get", "problem_get")
    # Its own words about a tool listed twice are nobody's: which one would they be of.
    assert sorted(found.described) == ["problem_get"]
    broken = Fake({"search_tools": lambda _: "no list here", "call_tool": echo})
    with http(broken) as url, pytest.raises(EndpointError, match="did not answer with a list"):
        read(bound(url))


def test_each_listing_is_checked_for_a_name_it_gives_twice_by_itself() -> None:
    """A pinned tool is in the listing and in the search. Twice in one of them is twice."""
    servers = {"zabbix": {"host_get": echo}, "repo": {"read_file": echo}}
    pinned = gateway(servers, deferred=True, pinned=("repo__read_file",))
    with http(pinned) as url:
        assert read(bound(url)).twice == ()
    # The gateway's own listing gives the pinned tool twice. The search has it once.
    pinned.twice = "repo__read_file"
    with http(pinned) as url:
        found = read(bound(url))
    assert found.twice == ("repo__read_file",) and "repo__read_file" not in found.described
    # And the other way round: the search gives a name twice.
    again = gateway(servers, deferred=True)
    search = again.tools["search_tools"]

    def twice(arguments: dict[str, Any]) -> dict[str, Any]:
        return one_more(search(arguments), search(arguments)["tools"][0])

    again.tools["search_tools"] = twice
    with http(again) as url:
        assert read(bound(url)).twice == ("repo__read_file",)


def one_more(answer: dict[str, Any], entry: Any) -> dict[str, Any]:
    """A page of a gateway's search with one more entry, and counted as the gateway counts."""
    return {
        **answer,
        "tools": [*answer["tools"], entry],
        **{key: answer[key] + 1 for key in ("total_visible", "matched", "returned")},
    }


def test_a_search_is_read_whole_by_the_gateways_own_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deferred gateway says how many tools there are. Fewer than that is not all of them."""
    servers = {"zabbix": {f"tool_{index}": echo for index in range(5)}}
    names = tuple(f"zabbix__tool_{index}" for index in range(5))
    # Two tools a page, as the pinned gateway pages: three pages, and all of it.
    monkeypatch.setattr(inventory, "PAGE", 2)
    whole = gateway(servers, deferred=True)
    with http(whole) as url:
        found = read(bound(url))
    assert found.served == names and found.deferred
    assert [call[1].get("cursor") for call in whole.calls if call[0] == "search_tools"] == [
        None,
        "2",
        "4",
    ]

    def without(*keys: str) -> Any:
        return lambda page: {key: value for key, value in page.items() if key not in keys}

    def with_(**changes: Any) -> Any:
        return lambda page: {**page, **changes}

    def first_only(page: dict[str, Any]) -> dict[str, Any]:
        # A next page is named on the first page only: the search then just stops.
        return without("nextCursor")(page)

    pages: list[int] = []

    def growing(page: dict[str, Any]) -> dict[str, Any]:
        pages.append(1)
        return {**page, "matched": page["matched"] + len(pages), "total_visible": 5 + len(pages)}

    for told, said in (
        # It stops before it has listed what it said there is.
        (first_only, "ended before it had listed as many tools as it said there are"),
        # A next page named by something that is no name of a page.
        (with_(nextCursor=7), "names a next page in a way that cannot be followed"),
        (with_(nextCursor=""), "names a next page in a way that cannot be followed"),
        (with_(nextCursor=["2"]), "names a next page in a way that cannot be followed"),
        (with_(nextCursor=True), "names a next page in a way that cannot be followed"),
        # It does not say how many there are, or says it in a way that is no number.
        (without("matched"), "does not say how many tools there are ('matched')"),
        (without("total_visible"), "does not say how many tools there are ('total_visible')"),
        (without("returned"), "does not say how many tools there are ('returned')"),
        (with_(matched="5"), "does not say how many tools there are ('matched')"),
        (with_(matched=True), "does not say how many tools there are ('matched')"),
        (with_(matched=-1), "does not say how many tools there are ('matched')"),
        # A page that holds another number of tools than it says, or not all it shows.
        (with_(returned=1), "gives another number of tools than it says it gives"),
        (with_(matched=4), "gives another number of tools than it says it gives"),
        (with_(total_visible=6), "gives another number of tools than it says it gives"),
        # What there is changes from one page to the next.
        (growing, "changed while it was read"),
    ):
        odd = gateway(servers, deferred=True, told=told)
        with http(odd) as url, pytest.raises(EndpointError, match=re.escape(said)) as no:
            read(bound(url))
        assert no.value.outcome == "unavailable", said
    # A next page after everything, and after a page of nothing.
    monkeypatch.setattr(inventory, "PAGE", 200)
    for told in (with_(nextCursor="5"), with_(tools=[], returned=0, nextCursor="0")):
        odd = gateway(servers, deferred=True, told=told)
        with http(odd) as url, pytest.raises(EndpointError, match="cannot be followed"):
            read(bound(url))
    # Nothing at all, said as nothing, is a gateway that serves nothing.
    with http(gateway({}, deferred=True)) as url:
        assert read(bound(url)).served == ()


def test_a_listing_is_read_whole_or_the_endpoint_is_not_used() -> None:
    """An endpoint is judged by all it serves: a part of a listing is not a listing."""
    many = Fake({f"tool_{index:04}": echo for index in range(5003)}, page=1000)
    with http(many) as url:
        with pytest.raises(EndpointError, match="more than 5000 tools") as no:
            read(bound(url, server="zabbix"), timeout=60.0)
        assert no.value.outcome == "unavailable"
    servers = {"zabbix": {f"thing_{index:04}": echo for index in range(5003)}}
    many = gateway(servers, deferred=True)
    with http(many) as url, pytest.raises(EndpointError, match="more than 5000 tools"):
        read(bound(url), timeout=60.0)
    # Exactly as many as are read is all of them.
    with http(Fake({f"tool_{index:04}": echo for index in range(5000)}, page=1000)) as url:
        assert len(read(bound(url, server="zabbix"), timeout=60.0).served) == 5000
    # An entry that cannot be read is not passed over: it could be a tool.
    for junk, said in (
        ("not a tool", "something that is not a tool"),
        ({"description": "nameless"}, "without a name"),
        ({"name": ""}, "without a name"),
        ({"name": 7}, "without a name"),
        ({"name": "x" * 201}, "without a name"),
    ):
        odd = gateway({"zabbix": {"host_get": echo}}, deferred=True)
        search = odd.tools["search_tools"]

        def more(arguments: dict[str, Any], search: Any = search, junk: Any = junk) -> Any:
            return one_more(search(arguments), junk)

        odd.tools["search_tools"] = more
        with http(odd) as url, pytest.raises(EndpointError, match=said):
            read(bound(url))


def test_resources_templates_and_prompts_are_counted_and_an_unanswered_listing_is_said() -> None:
    with http(Fake({"host_get": echo}, resources=True, templates=True)) as url:
        found = read(bound(url, server="zabbix"))
    assert (found.resources, found.prompts, found.unlisted) == (2, None, ())
    # A server without templates answers that it has no such listing: that is none of them.
    with http(Fake({"host_get": echo}, resources=True)) as url:
        assert read(bound(url, server="zabbix")).resources == 1
    # Announced and not listed: how many there are is not known, which is not none.
    for fails in (("resources",), ("templates",)):
        broken = Fake({"host_get": echo}, resources=True, templates=True, fails=fails)
        with http(broken) as url:
            found = read(bound(url, server="zabbix"))
        assert (found.resources, found.unlisted) == (None, ("resources",)), fails
        assert found.served == ("host_get",)


def test_an_endpoint_is_asked_whom_else_it_answers() -> None:
    """Without a credential, and with one made up on the spot. Only a refusal counts."""
    guarded, open_ = Fake({"host_get": echo}), Fake({"host_get": echo})
    with http(guarded) as url:
        assert read(bound(url, server="zabbix")).answers == ()
    # The made-up credential is no credential of anybody: it is new each time.
    made_up = [header for header in guarded.presented if header not in ("", "Bearer right")]
    assert "" in guarded.presented and len(set(made_up)) == 1
    assert made_up[0].startswith("Bearer ") and len(made_up[0]) > 30
    with http(open_, None) as url:
        assert read(bound(url, server="zabbix")).answers == (inventory.NOBODY, inventory.STRANGER)
    # An endpoint that cannot be told to have refused is not known to keep anybody out.
    with http(guarded) as url, redirecting(url) as elsewhere, pytest.raises(EndpointError):
        read(bound(elsewhere, server="zabbix"))
    # A process of the router's own is reached through its pipes and is not asked this way.
    assert read(bound(transport="stdio", command=[*STDIO], server="zabbix")).answers == ()


def test_a_connection_is_closed_whatever_became_of_the_exchange(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made: list[Any] = []
    real = endpoint.httpx2.AsyncClient

    class Counted(real):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            made.append(self)

    monkeypatch.setattr(endpoint.httpx2, "AsyncClient", Counted)

    async def slow(_: dict[str, Any]) -> str:
        await anyio.sleep(30)
        return "late"

    async def call(session: Session) -> Any:
        return await session.call("slow", {})

    async def gives_up(binding: EndpointBinding) -> None:
        with anyio.move_on_after(0.5):
            await endpoint.use(binding, RIGHT, call, timeout=20.0)

    fake = Fake({"host_get": echo, "slow": slow})
    with http(fake) as url, sse(Fake({"host_get": echo})) as old:
        assert asked(bound(url), RIGHT) == ["host_get", "slow"]
        assert failed(bound(url), Secret("wrong")) == "unauthenticated"
        assert failed(bound(url), RIGHT, call, timeout=1.0) == "timeout"
        anyio.run(gives_up, bound(url))
        read(bound(url, server="zabbix"))
        assert asked(bound(old, transport="sse"), RIGHT) == ["host_get"]
    assert len(made) >= 8 and [client for client in made if not client.is_closed] == []


def test_a_timeout_is_told_by_what_happened_and_never_by_what_a_server_wrote() -> None:
    from mcp import types
    from mcp.shared.exceptions import MCPError

    def worded(_: dict[str, Any]) -> Any:
        raise MCPError(code=types.INTERNAL_ERROR, message="Request timed out")

    def coded(_: dict[str, Any]) -> Any:
        raise MCPError(code=types.REQUEST_TIMEOUT, message="all is well")

    async def call(session: Session, name: str = "worded") -> Any:
        return await session.call(name, {})

    async def other(session: Session) -> Any:
        return await call(session, "coded")

    with http(Fake({"worded": worded, "coded": coded})) as url:
        assert failed(bound(url), RIGHT, call) == "unavailable"
        # The protocol's own code for it is one, whoever sent it.
        assert failed(bound(url), RIGHT, other) == "timeout"


def test_a_surface_that_changed_has_another_digest() -> None:
    def digest(tools: dict[str, Any]) -> str:
        with http(Fake(tools)) as url:
            return read(bound(url, server="zabbix")).digest

    assert digest({"host_get": echo}) == digest({"host_get": echo})
    assert digest({"host_get": echo}) != digest({"host_get": echo, "host_delete": echo})


def test_an_inventory_is_read_when_it_is_needed_and_again_when_it_expired() -> None:
    fake = Fake({"host_get": echo})
    clock = [NOW]
    secrets: list[str] = []

    kept = inventory.Inventories(lambda: clock[0], ttl=timedelta(minutes=5))

    async def of(binding: EndpointBinding) -> inventory.Inventory:
        # With the credential the decision it is asked for was made with.
        secrets.append(binding.name)
        return await kept.of(binding, RIGHT)

    with http(fake) as url:
        binding = bound(url, server="zabbix")
        assert secrets == [] and fake.listings == 0
        first = anyio.run(of, binding)
        fake.tools["host_delete"] = echo
        clock[0] = NOW + timedelta(minutes=4)
        # The credential is looked at each time, and the endpoint is not asked again.
        assert anyio.run(of, binding) is first and (len(secrets), fake.listings) == (2, 1)
        # Expired: read again, with the credential as it is now.
        clock[0] = NOW + timedelta(minutes=5)
        second = anyio.run(of, binding)
        assert second.served == ("host_delete", "host_get") and fake.listings == 2
        # Forgotten on purpose, and a binding that changed, are read again too.
        kept.forget("tools")
        assert anyio.run(of, binding) is not second and fake.listings == 3
        other = bound(url.replace("127.0.0.1", "localhost"), server="zabbix")
        anyio.run(of, other)
        assert fake.listings == 4
        # A reading that fails leaves nothing behind that could be taken for one.
        kept.forget("tools")
    with pytest.raises(EndpointError):
        anyio.run(of, binding)
    assert os.environ.get("TOKEN") is None


def test_a_reading_that_ends_late_does_not_bring_back_what_came_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two dispatches miss at once and read twice: the reading begun first and ended last is
    not what is kept, and neither is one begun before the endpoint was forgotten (ADR 0026)."""
    gates: dict[str, anyio.Event] = {}

    def of_turn(digest: str) -> inventory.Inventory:
        return inventory.Inventory(
            endpoint="tools",
            served=(digest,),
            twice=(),
            deferred=False,
            resources=None,
            prompts=None,
            digest=digest,
            at=NOW,
            expires=NOW + timedelta(minutes=5),
        )

    async def read(binding: EndpointBinding, secret: Any, **_: Any) -> inventory.Inventory:
        digest = f"reading-{len(gates) + 1}"
        gates[digest] = anyio.Event()
        await gates[digest].wait()
        return of_turn(digest)

    monkeypatch.setattr(inventory, "read", read)
    kept = inventory.Inventories(lambda: NOW)
    binding = bound("http://127.0.0.1:9/mcp")
    got: dict[str, inventory.Inventory] = {}

    async def one(label: str, value: str | None = None) -> None:
        got[label] = await kept.of(binding, None if value is None else Secret(value))

    async def run() -> inventory.Inventory:
        async with anyio.create_task_group() as group:
            group.start_soon(one, "older")
            await anyio.wait_all_tasks_blocked()
            group.start_soon(one, "newer")
            await anyio.wait_all_tasks_blocked()
            gates["reading-2"].set()
            await anyio.wait_all_tasks_blocked()
            gates["reading-1"].set()
        # The older one ended last, and the newer one is what is kept.
        assert (await kept.of(binding, None)).digest == "reading-2" and len(gates) == 2
        # Another credential's reading begun after an older one of the first: once it began,
        # the older one is not kept, though what was kept beside it is gone.
        async with anyio.create_task_group() as group:
            group.start_soon(one, "first-older", "first")
            await anyio.wait_all_tasks_blocked()
            group.start_soon(one, "first-newer", "first")
            await anyio.wait_all_tasks_blocked()
            gates["reading-4"].set()
            await anyio.wait_all_tasks_blocked()
            group.start_soon(one, "second", "second")
            await anyio.wait_all_tasks_blocked()
            gates["reading-3"].set()
            await anyio.wait_all_tasks_blocked()
            assert "tools" not in kept._known
            gates["reading-5"].set()
        # Begun before the endpoint was forgotten: not kept either.
        kept.forget("tools")
        async with anyio.create_task_group() as group:
            group.start_soon(one, "forgotten")
            await anyio.wait_all_tasks_blocked()
            kept.forget("tools")
            gates["reading-6"].set()
        async with anyio.create_task_group() as group:
            group.start_soon(one, "after")
            await anyio.wait_all_tasks_blocked()
            gates["reading-7"].set()
        return await kept.of(binding, None)

    last = anyio.run(run)
    # Each caller has what it read; what is kept is what was begun last and not forgotten.
    labels = ("older", "newer", "first-older", "first-newer", "second", "forgotten", "after")
    assert [got[label].digest for label in labels] == [f"reading-{n}" for n in range(1, 8)]
    assert last.digest == "reading-7" and len(gates) == 7


def test_an_inventory_is_of_the_credential_it_was_read_with() -> None:
    """What one credential opens says nothing about what the next one does."""
    fake = Fake({"host_get": echo})
    value: list[Any] = ["right"]

    kept = inventory.Inventories(lambda: NOW)

    async def of(binding: EndpointBinding) -> inventory.Inventory:
        return await kept.of(binding, None if value[0] is None else Secret(value[0]))

    with http(fake) as url:
        binding = bound(url, server="zabbix")
        first = anyio.run(of, binding)
        assert anyio.run(of, binding) is first and fake.listings == 1
        # Exchanged for one the endpoint refuses: the old reading is not served.
        value[0] = "exchanged"
        with pytest.raises(EndpointError) as no:
            anyio.run(of, binding)
        assert no.value.outcome == "unauthenticated"
        # Back again is a new reading, not the kept one.
        value[0] = "right"
        assert anyio.run(of, binding) is not first and fake.listings == 2
        # No credential is not the same reading as any credential, an empty one included.
        value[0] = ""
        with pytest.raises(EndpointError):
            anyio.run(of, binding)
        value[0] = None
        with pytest.raises(EndpointError):
            anyio.run(of, binding)
        value[0] = "right"
        assert anyio.run(of, binding).served == ("host_get",) and fake.listings == 3
    # Nothing of a value is what a reading is kept under.
    assert "right" not in repr(vars(kept))


@pytest.mark.parametrize(
    "value", ["a-token-with-a-space-at-its-end ", "a-token-with-ä-letter", "a token with spaces"]
)
def test_a_credential_a_header_cannot_carry_is_refused_before_anything_is_sent(
    value: str, caplog: pytest.LogCaptureFixture
) -> None:
    """The library that refuses a header says the whole value in its error, and its debug log
    writes that down: the value is judged first, and nothing is made with it (ADR 0027)."""
    binding = EndpointBinding.parse(
        {
            "name": "own-gateway",
            "profiles": ["worker"],
            "transport": "streamable_http",
            "url": "http://127.0.0.1:9/mcp",
            "through_router": True,
        }
    )

    async def work(session: Session) -> None:
        raise AssertionError("nothing is asked")

    with caplog.at_level(logging.DEBUG), pytest.raises(EndpointError) as refused:
        anyio.run(lambda: endpoint.use(binding, Secret(value), work, timeout=5.0))
    assert "has a credential that an Authorization header cannot carry" in str(refused.value)
    assert value.strip() not in str(refused.value) + caplog.text


@pytest.mark.parametrize("transport", ["streamable_http", "sse"])
def test_no_log_record_holds_a_credential_of_a_connection_that_is_open(
    transport: str, caplog: pytest.LogCaptureFixture
) -> None:
    """The SDK logs what a server sends before the router reads it (over SSE each message, at
    debug level; over Streamable HTTP the session's ID, at info level): a record that holds the
    credential of a connection still open is not let through, whichever of several connections
    open at once it is (ADR 0027)."""
    one, two = "first-stand-in-token-0004", "second-stand-in-token-0005"
    serve = http if transport == "streamable_http" else sse
    said = logging.getLogger(f"mcp.client.{transport}")

    def binding(url: str) -> EndpointBinding:
        return bound(url, transport=transport)

    with (
        serve(Fake({f"tool_{one}": echo}), one) as first,
        serve(Fake({"host_get": echo}), two) as second,
        caplog.at_level(logging.DEBUG),
    ):

        async def innermost(session: Session) -> list[str]:
            listed = await names(session)
            # And a logger that is made while they are open.
            later = logging.getLogger(f"agent_router.test.{transport}.{len(caplog.records)}")
            for record in (said.info, said.debug, later.warning):
                record("Received session ID: %s", one)
                record("Received session ID: %s", two)
            said.info("a record with no credential in it")
            return listed

        async def inner(session: Session) -> list[str]:
            # The same credential once more, for a while: it is still held when that ends.
            listed = await endpoint.use(binding(first), Secret(one), innermost, timeout=10.0)
            said.debug("again: %s", one)
            return [*listed, *await names(session)]

        async def outer(session: Session) -> list[str]:
            return [
                *await names(session),
                *await endpoint.use(binding(second), Secret(two), inner, timeout=10.0),
            ]

        listed = anyio.run(lambda: endpoint.use(binding(first), Secret(one), outer, timeout=10.0))
    assert listed == [f"tool_{one}", f"tool_{one}", "host_get"]
    kept = [record.getMessage() for record in caplog.records]
    assert "a record with no credential in it" in kept
    assert not [message for message in kept if one in message or two in message]


def test_a_connection_that_did_not_start_holds_no_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """However the start of a connection ends (a failure, an interruption), the value it was
    to be made with is held no longer, and one that another connection holds stays held."""
    value = "stand-in-token-0007"
    fake = Fake({"host_get": echo})
    held: list[list[str]] = []
    #: What the next start of a connection meets, right after its value is held.
    meets: list[BaseException] = []

    class Timer:
        """``anyio`` as the endpoint's module sees it, with a timer that may fail."""

        def __getattr__(self, name: str) -> Any:
            return getattr(anyio, name)

        @staticmethod
        def fail_after(seconds: float) -> Any:
            if meets:
                raise meets.pop()
            return anyio.fail_after(seconds)

    monkeypatch.setattr(endpoint, "anyio", Timer())

    def now() -> list[str]:
        return sorted(secret.reveal() for secret in endpoint._UNSAID.values())

    with http(fake, value) as url:

        async def outer(session: Session) -> None:
            held.append(now())
            meets.append(RuntimeError("no timer"))
            with pytest.raises(EndpointError):
                await endpoint.use(bound(url), Secret(value), names, timeout=5.0)
            held.append(now())
            meets.append(KeyboardInterrupt())
            with pytest.raises(KeyboardInterrupt):
                await endpoint.use(bound(url), Secret(value), names, timeout=5.0)
            held.append(now())

        anyio.run(lambda: endpoint.use(bound(url), Secret(value), outer, timeout=5.0))
    assert held == [[value]] * 3 and now() == []


def test_a_handler_made_while_a_connection_is_open_writes_no_credential_of_it(
    tmp_path: Path,
) -> None:
    """A logger with a handler of its own, made while the connection is open, and a field a
    caller adds that only the handler's format writes: neither writes the value. The record is
    written as withheld, so the event is not lost, and one that holds no value is as it was."""
    value = "stand-in-token-0008"
    fake = Fake({"host_get": echo})
    written = tmp_path / "written.log"

    async def work(session: Session) -> list[str]:
        logger = logging.getLogger("agent_router.test.made-while-open")
        logger.propagate = False
        handler = logging.FileHandler(written)
        handler.setFormatter(logging.Formatter("%(levelname)s %(message)s [%(detail)s]"))
        logger.addHandler(handler)
        try:
            logger.warning("housekeeping of %s", value, extra={"detail": "none"})
            logger.warning("housekeeping", extra={"detail": f"Bearer {value}"})
            logger.warning("housekeeping", extra={"detail": "nothing of it"})
        finally:
            logger.removeHandler(handler)
            handler.close()
        return await names(session)

    with http(fake, value) as url:
        assert asked(bound(url), Secret(value), work) == ["host_get"]
    lines = written.read_text().splitlines()
    withheld = "a log record was withheld: it held the credential of a connection that is open"
    assert lines[:2] == [f"WARNING {withheld} [(withheld)]"] * 2
    assert lines[2] == "WARNING housekeeping [nothing of it]"
    assert value not in written.read_text()


def test_a_stdio_endpoint_writes_nothing_to_the_router_s_standard_error(tmp_path: Path) -> None:
    """Its standard error would be the router's own, which is the supervisor's log, with what
    the server says of its credential or of what it was asked and answered (ADR 0027,
    ADR 0028): it is ``/dev/null``, with a credential or without one."""
    script = STDIO[1]
    noted = tmp_path / "standard-error"
    start = (
        f"import os, runpy, sys; sys.path.insert(0, {str(Path(script).parent)!r}); "
        f"open({str(noted)!r}, 'w').write(os.readlink('/proc/self/fd/2')); "
        f"sys.argv = [{script!r}, *sys.argv[1:]]; runpy.run_path({script!r}, run_name='__main__')"
    )
    command = [STDIO[0], "-c", start, "ZABBIX_API_TOKEN"]
    secret = bound(
        transport="stdio",
        command=command,
        server="zabbix",
        credential="env:TOKEN",
        credential_env="ZABBIX_API_TOKEN",
    )
    assert asked(secret, RIGHT) == ["echo", "slow"]
    assert noted.read_text() == os.devnull
    noted.unlink()
    assert asked(bound(transport="stdio", command=command, server="zabbix"), None) == [
        "echo",
        "slow",
    ]
    assert noted.read_text() == os.devnull


def test_a_label_the_router_keeps_a_tool_under_is_not_taken_for_the_credential() -> None:
    """The router keeps each tool under its own labels (``name``, ``description``,
    ``schema``): a credential that is one of them is not found in what the server lists."""
    fake = Fake({"host_get": echo})
    with http(fake, "schema") as url:
        assert anyio.run(
            lambda: inventory.read(bound(url), Secret("schema"), now=NOW, timeout=5.0)
        ).served == ("host_get",)
