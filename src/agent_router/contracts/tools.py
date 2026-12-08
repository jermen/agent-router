"""Tools of MCP servers as the operator classifies them, and the record of a call.

A capability is a word of the policy (``monitoring-read``). A rule says which
tools of which server realize it and what a call to one of them does. The rules
are part of the trusted policy, so they have a version, an owner and a place in
what a run is pinned to.

A tool that no rule names is unclassified, and an unclassified tool is given to
nobody. Whether it writes cannot be known from what a server says about itself:
its description and its hints are the server's own words.
"""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import AfterValidator, Field, StringConstraints, model_validator

from .base import (
    AgentRunId,
    Contract,
    Digest,
    RunId,
    ShortText,
    Slug,
    Timestamp,
    VersionedContract,
    unique,
)

#: How a gateway joins a server's name and a tool's name: ``zabbix__host_get``.
SEPARATOR = "__"
#: The router's own MCP server, as a client and a gateway name it. Its tools
#: start and follow tasks. They are a person's session's and nobody else's: no
#: rule gives them to a profile, and an endpoint that serves them is given to
#: none.
RESERVED_SERVER = "agent-router"
#: A gateway's own operations. What one reaches is named in its arguments, not in its
#: name, so no rule can say what it does: under the gateway's own name or a server's
#: (``<server>__call_tool``, a gateway behind a gateway), it is given to no profile.
GATEWAY_OPERATIONS: frozenset[str] = frozenset({"search_tools", "call_tool"})


def reserved(name: str) -> bool:
    """Whether a tool, by its canonical name or as a server lists it, is given to no profile
    whatever a rule says: one of the router's own, or a gateway's own operation."""
    server, found, _ = name.partition(SEPARATOR)
    return bool(found and server == RESERVED_SERVER) or (
        name.rsplit(SEPARATOR, 1)[-1] in GATEWAY_OPERATIONS
    )


def _splits(name: str) -> str:
    """A server name after which the separator can be found again."""
    if SEPARATOR in name or name.endswith("_"):
        raise ValueError(
            f"a server name has no '{SEPARATOR}' and does not end in '_': "
            "a gateway's tool names are read back as <server>__<tool>"
        )
    return name


#: An MCP server as the operator names it: the prefix a gateway gives its tools,
#: or the name a direct endpoint is bound under.
ServerName = Annotated[
    str,
    StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"),
    AfterValidator(_splits),
]
#: A tool as its own server names it.
ToolName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.-]{1,128}$")]
#: An argument of a call, by its name.
ArgumentName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")]

#: A tool by its one name across endpoints (``canonical``): its server, then its own name.
CanonicalToolName = Annotated[
    str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}__[A-Za-z0-9_.-]{1,128}$")
]

#: What a call to a tool does.
#:
#: * ``read``: nothing outside the caller changes.
#: * ``write_workspace``: it changes a worktree. Whose is the server's to say,
#:   so no profile is given such a tool yet (``PROFILE_EFFECTS``).
#: * ``write_external``: it changes something that others see: a ticket, a
#:   merge request, a message, a stored document.
#: * ``deploy``: it changes a running system.
Effect = Literal["read", "write_workspace", "write_external", "deploy"]


class ArgumentScope(Contract):
    """The argument of a call that says which of a project's sources it reads.

    A Jira or OpenViking credential usually reaches more than one project. A
    rule with a scope is checked per call against what the project was granted
    (``jira_projects``, ``openviking_roots``), which only the router can do. So
    a scoped tool is called through the router and is never put into a child
    runtime's own MCP configuration.

    No ``argument``: the tool reads across every source of its kind (a JQL
    search, a search of every root), which no argument bounds. It is called
    only for a project granted every one (``'*'``, ADR 0026).
    """

    kind: Literal["jira", "openviking"]
    argument: ArgumentName | None = None


class ToolRule(Contract):
    """Tools of one server that realize one capability and have one effect."""

    capability: Slug
    server: ServerName
    tools: tuple[ToolName, ...] = Field(min_length=1)
    effect: Effect
    scope: ArgumentScope | None = None

    @model_validator(mode="after")
    def _listed_once(self) -> Self:
        if not unique(self.tools):
            raise ValueError(f"a rule for server '{self.server}' lists a tool twice")
        if self.server == RESERVED_SERVER:
            raise ValueError(
                f"no rule names server '{RESERVED_SERVER}': the router's own tools are "
                "given to no profile"
            )
        operations = [tool for tool in self.tools if reserved(canonical(self.server, tool))]
        if operations:
            raise ValueError(
                f"no rule names a gateway's own operation ({', '.join(operations)}): what it "
                "reaches is named in its arguments"
            )
        if self.scope is not None and self.effect != "read":
            raise ValueError("a scope bounds what a tool reads; a tool that writes has none")
        return self


def canonical(server: str, tool: str) -> str:
    """The one name of a tool across endpoints: ``<server>__<tool>``."""
    return f"{server}{SEPARATOR}{tool}"


def classified_once(rules: tuple[ToolRule, ...]) -> str | None:
    """The first tool that two rules classify, if any. A tool is one thing."""
    seen: set[str] = set()
    for rule in rules:
        for tool in rule.tools:
            name = canonical(rule.server, tool)
            if name in seen:
                return name
            seen.add(name)
    return None


# --- the record of a call ----------------------------------------------------------------------

#: What came of a call, or where it stands.
#:
#: * ``dispatched``: the call is about to leave the router. Written before it
#:   does, so a call that left has a record whatever happens next. A call with
#:   this record and no later one of the same ``call_id`` is a call whose end
#:   nobody recorded: it may have been made.
#: * ``unclassified``: no rule names the tool.
#: * ``not_granted``: a rule names it, and the caller's profile does not have it:
#:   the capability, the effect or the endpoint is not the profile's.
#: * ``out_of_scope``: the call names a source the project was not granted, reads in
#:   every source of a kind the project was granted only some of, or came back with a
#:   source it was not granted, which is then withheld (ADR 0026).
#: * ``invalid_arguments``: the arguments are not what the tool's schema or the
#:   rule's scope asks for.
#: * ``cancelled``, ``timeout``, ``unauthenticated``, ``unavailable``: the call
#:   was made and did not finish, or the endpoint refused or could not be reached.
#: * ``tool_error``: the server answered that the tool failed.
CallOutcome = Literal[
    "dispatched",
    "ok",
    "tool_error",
    "unclassified",
    "not_granted",
    "out_of_scope",
    "invalid_arguments",
    "cancelled",
    "timeout",
    "unauthenticated",
    "unavailable",
]

#: The outcomes of a call that never left the router.
DENIALS: frozenset[str] = frozenset(
    {"unclassified", "not_granted", "out_of_scope", "invalid_arguments"}
)


class ToolCallRecord(VersionedContract):
    """One step of a tool call the router made or refused, without what was said in it.

    Arguments and results are data of a ticket, a repository or a monitored
    system, and the name of a tool nobody classified and the names of a call's
    arguments are whatever the caller wrote. The record keeps digests, sizes
    and counts of those, and by name only what the operator's own policy
    names: a classified tool, its effect, a bound endpoint. So a call can be
    recognized and counted, and nothing a model or a server wrote can reach a
    log, whoever writes the log.

    A call that leaves the router has two records with one ``call_id``:
    ``dispatched`` before it leaves, and what came of it.
    """

    at: Timestamp
    call_id: Annotated[str, StringConstraints(pattern=r"^call_[0-9a-f]{32}$")]
    run_id: RunId
    agent_run_id: AgentRunId | None = None
    profile: Literal["router", "planner", "reviewer", "worker"]
    endpoint: Slug | None = None
    #: The tool's canonical name, when a rule of the policy classifies it.
    tool: Annotated[str, StringConstraints(min_length=1, max_length=200)] | None = None
    #: Of the name as the caller gave it, classified or not.
    tool_digest: Digest
    effect: Effect | None = None
    outcome: CallOutcome
    #: The policy the call was decided under.
    policy_version: ShortText
    #: How many arguments the call had. Their names are the caller's own text.
    argument_count: int = Field(ge=0, default=0)
    arguments_digest: Digest
    result_digest: Digest | None = None
    result_bytes: int = Field(ge=0, default=0)
    truncated: bool = False
    duration_ms: int = Field(ge=0, default=0)

    @model_validator(mode="after")
    def _sound(self) -> Self:
        if (self.tool is None) != (self.effect is None):
            raise ValueError("a tool is named when a rule classifies it, and its effect with it")
        if self.outcome in DENIALS and (self.result_digest or self.result_bytes):
            raise ValueError("a call that was refused has no result")
        if self.outcome in ("dispatched", "ok", "tool_error") and (
            self.endpoint is None or self.tool is None
        ):
            raise ValueError("a call that left the router names its endpoint and its tool")
        if self.outcome == "dispatched" and (self.result_digest or self.result_bytes):
            raise ValueError("a call that has not come back has no result")
        if self.outcome in ("ok", "tool_error") and self.result_digest is None:
            raise ValueError("a call that came back names its result")
        return self
