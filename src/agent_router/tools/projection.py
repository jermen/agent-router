"""The MCP configuration of a native client for one run.

A child runtime with an MCP client of its own (Claude Code, Codex) is given
the endpoints of its profile and calls them itself. What it is given:

* **Only endpoints the profile may have all of** (``admission``): a runtime
  that holds an endpoint's address and credential can call everything the
  endpoint answers. The router's own profile is not a child's: its tools
  read by a project's grant, call by call, and are never in a document.
* **A document without a credential in it.** The document names a variable,
  and the value is put into the environment of the one process that is started
  for the run. Nothing with a token in it is written where another run, a
  prompt or a log could read it.
* **No credential in the hands of another endpoint's server.** A stdio server
  is a process the client starts. Where a client starts it with its own whole
  environment (Claude Code), such an endpoint is given only when that
  environment holds no other endpoint's credential, and the other way round:
  the one that would break this is left out and named.
* **Credentials only for the configuration that was asked for.** The document
  is meant to be the whole MCP configuration of the run. Whether it is, is
  the client's to say and not this module's: a system-wide or managed
  configuration, or a project the client's home trusts, can add servers, and
  can lay settings of its own over a server of the same name (another
  command, a working directory, more variables to hand over). So the values
  are not part of what ``for_run`` returns. Whoever starts the client first
  reads back from the client how it would run each server (``Descriptor``),
  started with ``placeholders``, and gets the values from ``release`` only
  when every server is the document's, goes where the document sends it and
  is handed what the document hands it, and there is no other. A name alone
  says none of that.
* **No credential under a name every server has.** A stdio endpoint's
  credential is put into the client's environment under the name the
  endpoint's server reads (``credential_env``). The contract refuses names a
  client or its servers have anyway, and names the client reads itself
  (``contracts.project.RESERVED_VARIABLES``): Codex hands every stdio server
  ``HOME`` and ``PATH`` whatever its entry names.

What is known of the pinned clients (ADR 0007), from their documentation and
from Codex's source: Claude Code fills ``${NAME}`` in a server's headers from
its own environment, starts a stdio server with that whole environment, and
``--mcp-config`` with ``--strict-mcp-config`` makes a file its source of
servers. Codex ``0.172.0`` takes the token of a URL server from the variable
named in ``bearer_token_env_var``, hands a stdio server the variables named in
``env_vars`` and little else of its environment (``HOME`` and ``PATH`` were
seen to be among it), reads a project's own ``.codex/config.toml`` only in a
project its home trusts and lays it over an entry of the same name, and has
no SSE transport: an endpoint bound over SSE is left out for it and named.

**What a client says of itself.** Codex ``0.172.0`` lists its servers with
how each is run (``codex mcp list --json``), and says of one server alone
which of its tools it keeps from its model (``codex mcp get <name>
--json``): ``codex_listing`` reads both into descriptors, and a project's
settings laid over an entry show there. ``0.174.0`` lists one more setting
of a URL server, the variables it hands the program that makes the server's
headers (``http_headers_helper_env_vars``), as ``[]`` where there are none:
a setting that says nothing is read as not there, and one that says anything
names the server in ``more`` (TCD-107). For Claude Code ``2.1.335`` no such
listing is known: its ``mcp list`` does not show the servers of
``--mcp-config``. ``described`` reads a document in either client's own
format, which is enough to say that a file is still the one that was written
and not enough to say that the client runs nothing else. So nothing here can
produce what ``release`` needs for Claude Code, and ``release`` refuses it
whatever it is told, until the launcher can (TCD-64). No client was started
with such a document here.

A run can read the credentials it was started with: they are in its process's
environment, and a client's shell tool inherits that. Such a credential opens
the endpoint the run was given whole and nothing else, which is why an
endpoint is one surface (ADR 0007), and it is the endpoint's own and nobody's
identity.

**What was handed out is checked again.** ``standing`` says whether a
document that was given to a run would still be given now: the endpoint is
still bound the same way, serves the same, and is opened by the credential
the run was given. A run that holds a credential the operator has exchanged
holds one that is to be ended with it. A credential that is in a process
cannot be taken back from it: whoever holds the run ends the process when
the answer is no (TCD-69), and an operator who takes an endpoint away for
good exchanges its credential.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets as random
import sys
import tomllib
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, fields
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal, get_args

from ..config.credentials import Secret, own
from ..contracts.project import ChildProfile, EndpointBinding
from .broker import Broker
from .surface import Verdict, missing

NativeClient = Literal["claude-code", "codex"]

#: The file the document is written to, inside the run's private directory.
FILES: dict[NativeClient, str] = {"claude-code": "mcp.json", "codex": "config.toml"}
#: Where each client's configuration names its MCP servers.
TABLES: dict[NativeClient, str] = {"claude-code": "mcpServers", "codex": "mcp_servers"}


class ProjectionError(Exception):
    """A document's credentials are not handed over. The message names endpoints only."""


def variable(endpoint: str) -> str:
    """The variable an endpoint's credential is handed over in. Made of the endpoint's name."""
    return "AGENT_ROUTER_MCP_" + re.sub(r"[^A-Z0-9]", "_", endpoint.upper())


@dataclass(frozen=True)
class Descriptor:
    """One MCP server as a client would run it: where it goes and what it is handed.

    Made from the document a run is given, and from what a client says of
    its own configuration. Two that are equal are one launch: the same
    program in the same directory, or the same address, handed the same
    variables, with nothing of the client's own laid over it.

    It says how a server is run, what it is handed and, where the client
    says so, that the client keeps none of the server's tools from its model
    (Codex ``enabled_tools``, named in ``more``). Which tools the server
    itself lists when the run starts is not in it: whoever starts the client
    checks that the tools a task needs are there (TCD-64).
    """

    transport: Literal["stdio", "streamable_http", "sse"]
    #: A command with its arguments, or a URL.
    target: tuple[str, ...]
    #: For a program: the directory it is started in. ``None``: the entry
    #: names none, and the client starts it wherever it does.
    directory: str | None = None
    #: The variables it is handed by name: the one its bearer token is read
    #: from, or those a stdio server is started with beside what every server
    #: of the client gets.
    handed: tuple[str, ...] = ()
    enabled: bool = True
    #: The settings of the entry beyond these that move where it runs or what
    #: it is sent (a working directory, an environment or headers of its
    #: own), by the names the client has for them. Never their values.
    more: tuple[str, ...] = ()


@dataclass(frozen=True)
class Issued:
    """What an endpoint was when a document with it was made."""

    endpoint: str
    #: The digest of its binding.
    binding: str
    #: The digest of what it listed.
    surface: str | None
    #: A mark of the credential the run was given (``admission.Seen.generation``).
    generation: str


_BEARER = re.compile(r"Bearer \$\{([A-Z][A-Z0-9_]*)\}")


def _strings(value: object) -> tuple[str, ...] | None:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(one, str) for one in value):
        return None
    return tuple(value)


def _set(entry: Mapping[str, Any], known: Collection[str]) -> tuple[str, ...]:
    """The settings of an entry beyond the known ones that are set to anything.

    ``false`` and ``0`` are values: what a setting nobody here knows means
    when it is off is not known either. Only nothing (``null``, an empty
    text, list or table) is a setting that is not there.
    """
    return tuple(
        sorted(
            key
            for key, value in entry.items()
            if key not in known
            and not (value is None or (isinstance(value, str | list | dict) and not value))
        )
    )


def _differences(one: Descriptor, other: Descriptor) -> list[str]:
    """In what two descriptors differ, by the names of the parts and nothing of their values."""
    return [
        part.name
        for part in fields(Descriptor)
        if getattr(one, part.name) != getattr(other, part.name)
    ]


class UnreadAnswer(ProjectionError):
    """What a client said of its MCP servers is not in a form that is read here.

    Not a configuration that is refused: an answer that says nothing.
    """


def _unread() -> ProjectionError:
    return UnreadAnswer("the client's MCP servers are not said in a form that is read here")


#: Settings by which Codex offers its model fewer of a server's tools than the server
#: lists. Not in its listing: ``codex mcp get <name> --json`` says them.
_CODEX_RESTRICTS = ("enabled_tools", "disabled_tools")


def _beyond(
    client: NativeClient, entry: Mapping[str, Any], known: Collection[str]
) -> tuple[str, ...]:
    """The settings of a file's entry beyond the known ones, by name."""
    more = set(_set(entry, known))
    if client == "codex":
        # An empty list of enabled tools is a restriction too: to none.
        more |= {key for key in _CODEX_RESTRICTS if entry.get(key) is not None}
    return tuple(sorted(more))


def described(client: NativeClient, document: object) -> dict[str, Descriptor]:
    """The servers of a document in a client's own configuration format, each as it would run.

    Reads what ``for_run`` makes, and a file a launcher reads back before it
    starts a client with it. Raises ``ProjectionError`` for a document that
    is not read here: it is then not known to be anything.
    """
    table = TABLES[client]
    if isinstance(document, dict) and table not in document:
        # A file without the table has no servers. Codex writes none for none.
        return {}
    servers_ = document.get(table) if isinstance(document, dict) else None
    if not isinstance(servers_, dict):
        raise _unread()
    found: dict[str, Descriptor] = {}
    for name, entry in servers_.items():
        if not isinstance(name, str) or not isinstance(entry, dict):
            raise _unread()
        enabled = entry.get("enabled", True) is not False and entry.get("disabled") is not True
        arguments = _strings(entry.get("args"))
        if isinstance(entry.get("command"), str) and "url" not in entry:
            if arguments is None or entry.get("type", "stdio") != "stdio":
                raise _unread()
            handed = _strings(entry.get("env_vars")) if client == "codex" else ()
            # Codex has a setting for where a server is started. Claude Code has none.
            where = entry.get("cwd") if client == "codex" else None
            if handed is None or not isinstance(where, str | None):
                raise _unread()
            known = {"type", "command", "args", "enabled", "disabled"}
            known |= {"env_vars", "cwd"} if client == "codex" else set()
            found[name] = Descriptor(
                "stdio",
                (entry["command"], *arguments),
                where or None,
                tuple(sorted(handed)),
                enabled,
                _beyond(client, entry, known),
            )
            continue
        if not isinstance(entry.get("url"), str) or "command" in entry:
            raise _unread()
        if client == "codex":
            variable_ = entry.get("bearer_token_env_var")
            if variable_ is not None and not isinstance(variable_, str):
                raise _unread()
            found[name] = Descriptor(
                "streamable_http",
                (entry["url"],),
                None,
                (variable_,) if variable_ else (),
                enabled,
                _beyond(client, entry, {"url", "bearer_token_env_var", "enabled"}),
            )
            continue
        kind = entry.get("type")
        if kind not in ("http", "sse"):
            raise _unread()
        headers = entry.get("headers")
        named = (
            _BEARER.fullmatch(str(headers.get("Authorization")))
            if isinstance(headers, dict) and set(headers) == {"Authorization"}
            else None
        )
        found[name] = Descriptor(
            "sse" if kind == "sse" else "streamable_http",
            (entry["url"],),
            None,
            (named.group(1),) if named is not None else (),
            enabled,
            # Headers that are not the one bearer token of a variable are the entry's own.
            _set(entry, {"type", "url", "enabled", "disabled"} | ({"headers"} if named else set())),
        )
    return found


#: What Codex ``0.172.0`` to ``0.174.0`` say of a server beside how it is reached.
_CODEX_SAYS = frozenset(
    {
        "name",
        "enabled",
        "disabled_reason",
        "transport",
        "startup_timeout_sec",
        "tool_timeout_sec",
        "auth_status",
    }
)


#: Why two answers of Codex are not taken as one description of its servers.
TWO_ANSWERS = (
    "the client said two things of one of its MCP servers that do not agree: what it would "
    "run is not known from them"
)


def _same(one: object, other: object) -> bool:
    """Whether two values of an answer are one value, as their document writes them.

    Not as Python compares them: ``1``, ``1.0`` and ``true`` are three values
    there, and a client that says one of them once and another the next time
    has said two things.
    """
    try:
        return json.dumps(one, sort_keys=True) == json.dumps(other, sort_keys=True)
    except (TypeError, ValueError):
        return False


def codex_listing(listing: object, got: object) -> dict[str, Descriptor]:
    """What Codex says its MCP servers are, each as it would run.

    ``listing`` is what ``codex mcp list --json`` printed and ``got`` what
    ``codex mcp get <name> --json`` printed for each server of it, by name.
    Both, because the listing leaves out the settings by which Codex shows
    its model only some of a server's tools: a server that is run as given
    and stripped of the tools a task was told it has is not the server that
    was given either.

    Read as Codex ``0.172.0`` to ``0.174.0`` write them: a list of servers,
    each with a name, whether it is enabled and a ``transport`` of type
    ``stdio`` or ``streamable_http``. What Codex lays over an entry from a
    project it trusts is in what it lists. Anything it says of a server
    beyond what those releases were seen to say, a restriction of its tools,
    and a way of authenticating other than the one the entry names (a login
    Codex holds for the address), is named in ``more``: it is then not the
    server that was given. So is a program that makes a URL server's headers
    (``http_headers_helper``, which the listing shows as ``"<redacted>"``)
    and the variables it is handed (``http_headers_helper_env_vars``,
    ``0.174.0``): what the server is sent is then that program's. A setting
    with nothing in it (``null``, ``[]``) is one that is not there. Raises
    ``ProjectionError`` for a listing in another form, or one with a server
    nothing was got for: a client that cannot be read is not known to run
    only what it was given.

    The two answers are of one configuration only when they agree. Whatever
    both say of a server (how it is reached, whether it is enabled, its time
    limits) is said the same by both, or this raises ``ProjectionError``: a
    configuration that changed between the two questions is described by
    neither. And what was got says both settings that keep tools from a
    model, as the release writes them, with nothing where none is set: an
    answer that leaves one out has not said that there is none. What changes
    after both were asked is not seen here: whoever starts the client starts
    it with the file that was read (``Projected.digest``).
    """
    if not isinstance(listing, list) or not isinstance(got, Mapping):
        raise _unread()
    found: dict[str, Descriptor] = {}
    for one in listing:
        transport = one.get("transport") if isinstance(one, dict) else None
        name = one.get("name") if isinstance(one, dict) else None
        if not isinstance(name, str) or not isinstance(transport, dict) or name in found:
            raise _unread()
        if not isinstance(one.get("enabled"), bool):
            raise _unread()
        own = got.get(name)
        if not isinstance(own, dict) or own.get("name") != name:
            raise _unread()
        if not {"enabled", "transport", *_CODEX_RESTRICTS} <= set(own):
            raise _unread()
        kind = transport.get("type")
        # Of the server itself: what this release says there moves nothing but a time limit.
        beyond = _set(one, _CODEX_SAYS) + _set(own, {*_CODEX_SAYS, *_CODEX_RESTRICTS})
        # An empty list of enabled tools is a restriction too: to none.
        beyond += tuple(key for key in _CODEX_RESTRICTS if own.get(key) is not None)
        if kind == "stdio":
            arguments, handed = _strings(transport.get("args")), _strings(transport.get("env_vars"))
            where = transport.get("cwd")
            if not isinstance(transport.get("command"), str) or arguments is None or handed is None:
                raise _unread()
            if not isinstance(where, str | None):
                raise _unread()
            if one.get("auth_status") != "unsupported":
                beyond += ("auth_status",)
            known = {"type", "command", "args", "env_vars", "cwd"}
            made = Descriptor(
                "stdio",
                (transport["command"], *arguments),
                where or None,
                tuple(sorted(handed)),
                one["enabled"],
                tuple(sorted({*beyond, *_set(transport, known)})),
            )
        elif kind == "streamable_http":
            variable_ = transport.get("bearer_token_env_var")
            if not isinstance(transport.get("url"), str) or not isinstance(variable_, str | None):
                raise _unread()
            if variable_ and one.get("auth_status") != "bearer_token":
                # It would present something else than the token of the variable.
                beyond += ("auth_status",)
            made = Descriptor(
                "streamable_http",
                (transport["url"],),
                None,
                (variable_,) if variable_ else (),
                one["enabled"],
                tuple(sorted({*beyond, *_set(transport, {"type", "url", "bearer_token_env_var"})})),
            )
        else:
            raise _unread()
        # Read, and now held against the other answer: one configuration, or none.
        if not all(_same(own[key], one[key]) for key in set(own) & set(one)):
            raise ProjectionError(TWO_ANSWERS)
        found[name] = made
    return found


#: Why nothing is released for Claude Code yet (``Projected.release``).
NO_READBACK = (
    "nothing is known that says how Claude Code would run its MCP servers: no credential is "
    "released for it"
)


@dataclass(frozen=True)
class Projected:
    """What a client is started with for one run.

    Made once, by ``for_run``, and not changed after: the file's text, its
    digest and how each server is to run are taken when the endpoints are
    admitted, and are what the admission was about. ``document`` is a copy to
    read; changing it changes nothing here.
    """

    client: NativeClient
    profile: ChildProfile
    #: The client's MCP configuration as the file it reads (``FILES``). It
    #: holds no credential.
    file: str
    #: Of the file's text: the file a client is started with is the one that was verified.
    digest: str
    #: How the client is to run each server of the file, and no other.
    expected: Mapping[str, Descriptor]
    #: The endpoints the run is given, by name: the servers of the document.
    endpoints: tuple[str, ...] = ()
    #: Endpoints of the profile the run was not given, each with why.
    left_out: tuple[tuple[str, str], ...] = ()
    #: Capabilities the task needs that no endpoint of the document serves a
    #: tool for, each with the tools that would. The run is told before it starts.
    unserved: tuple[tuple[str, tuple[str, ...]], ...] = ()
    #: What each endpoint was when the document was made (``standing``).
    basis: tuple[Issued, ...] = ()
    #: The policy the endpoints were judged under.
    policy_version: str = ""
    #: For the run's broker (ADR 0026, ``desk.Desk``): the directory its relay runs from,
    #: which a boxed client is shown. ``None``: a document of endpoints.
    relay: str | None = None
    #: What a boxed client is shown besides its own places, read-only, so that a server of
    #: the document can run there: the relay's Python installation.
    also: tuple[str, ...] = ()
    _held: Mapping[str, Secret] = field(
        default_factory=lambda: MappingProxyType({}), repr=False, compare=False
    )

    @classmethod
    def of(
        cls,
        client: NativeClient,
        document: Mapping[str, Any],
        held: Mapping[str, Secret],
        **more: Any,
    ) -> Projected:
        """A projection of a document as it is now. What the document becomes later is not it."""
        text = (
            toml(document)
            if client == "codex"
            else json.dumps(document, indent=2, ensure_ascii=False) + "\n"
        )
        return cls(
            client=client,
            file=text,
            digest=_digest(text),
            # Read from the text, not from the caller's document: what is written is what counts.
            expected=MappingProxyType(described(client, _parsed(client, text))),
            _held=MappingProxyType(dict(held)),
            **more,
        )

    def __post_init__(self) -> None:
        # However one is made (``of``, ``dataclasses.replace``): the digest and the servers
        # are those of the file, and a credential is held only for a variable the file hands on.
        said = described(self.client, _parsed(self.client, self.file))
        if self.digest != _digest(self.file) or dict(self.expected) != said:
            raise ValueError("a projection's digest and servers are those of its file")
        if self.relay is not None and (
            _parsed(self.client, self.file)
            != {TABLES[self.client]: {RELAY_SERVER: relay_entry(self.client, self.relay)}}
            or tuple(self.also) != (str(installation()),)
            or self._held
            or self.endpoints
        ):
            # What a relay lets a client start beside a login (ADR 0026) is the relay alone,
            # exactly as the router starts it: its Python, its arguments, its directory, no
            # variable and no setting of its own, and nothing else shown to the box.
            raise ValueError("a projection for the run's broker holds its relay and no other")
        handed = {name for one in said.values() for name in one.handed}
        if not set(self._held) <= handed:
            raise ValueError("a projection holds a credential only for a variable of its file")
        # Its own, whoever made it and from what: nothing a caller still holds is part of
        # it. A credential is read out here, once, and is not the maker's object after.
        try:
            held = {name: own(value) for name, value in self._held.items()}
        except Exception:
            held = {"": None}
        if None in held.values():
            raise ValueError("a projection holds credentials that are values")
        mine: dict[str, Any] = {
            "expected": MappingProxyType(said),
            "_held": MappingProxyType(held),
            "endpoints": tuple(self.endpoints),
            "left_out": tuple((name, why) for name, why in self.left_out),
            "unserved": tuple((name, tuple(tools)) for name, tools in self.unserved),
            "basis": tuple(self.basis),
            "also": tuple(self.also),
        }
        for name, value in mine.items():
            object.__setattr__(self, name, value)

    @property
    def document(self) -> dict[str, Any]:
        """The configuration as a document. A copy: it is read from the file's text."""
        found = _parsed(self.client, self.file)
        # A file without a server is, as TOML, a file without the table.
        found.setdefault(TABLES[self.client], {})
        return found

    def text(self) -> str:
        """The document as the file the client reads (``FILES``), to be written as UTF-8."""
        return self.file

    def arguments(self, path: str) -> tuple[str, ...]:
        """What the client is started with so that the file at ``path`` is its source of servers.

        Codex reads its configuration from its home directory: the file is the
        ``config.toml`` of a home made for the run, and that home is named in
        the process's environment (``CODEX_HOME``), not here.
        """
        if self.client == "claude-code":
            return ("--mcp-config", path, "--strict-mcp-config")
        return ()

    def variables(self) -> tuple[str, ...]:
        """The names of the variables the client's process is given."""
        return tuple(sorted(self._held))

    def placeholders(self) -> dict[str, str]:
        """The same variables with values that open nothing.

        For a start of the client that only reads back how it would run its
        servers. Nothing an unexpected server is handed there is a credential.
        """
        return {name: "placeholder-" + random.token_hex(8) for name in self._held}

    def release(self, effective: Mapping[str, Descriptor]) -> dict[str, Secret]:
        """The credentials, for a client that runs the document's servers as given and no other.

        ``effective`` is what the client itself said of its MCP servers when
        it was started the way the run will be, with ``placeholders``
        (``codex_listing``). Raises ``ProjectionError`` unless it is exactly
        ``expected``: a server nobody projected would be started beside the
        credentials, one that was projected is not what the client runs, or
        one would go to another place, start in another directory, be handed
        other variables, or have settings of the client's own laid over it.
        The message names the document's endpoints and what differs about
        them, and no value.

        **For Claude Code it raises whenever there is a credential to
        release**, whatever it is told: no command of Claude Code lists the
        servers it would run with a given file, so nothing its caller could
        pass here is the client's own word (TCD-64).

        Whoever gets the values starts the client with the file and the
        environment the reading was made with (``digest``), and nothing else.
        """
        if self.client == "claude-code" and self._held:
            # Whatever the caller says the client would run: nothing of Claude
            # Code's own says it, so a matching answer is the caller's word.
            raise ProjectionError(NO_READBACK)
        if not isinstance(effective, Mapping) or not all(
            isinstance(one, Descriptor) for one in effective.values()
        ):
            raise ProjectionError("how the client would run its MCP servers was not said")
        wanted = self.expected
        more = sorted(set(effective) - set(wanted))
        fewer = sorted(set(wanted) - set(effective))
        differs = [
            f"{name} ({', '.join(_differences(effective[name], wanted[name]))})"
            for name in sorted(set(wanted) & set(effective))
            if effective[name] != wanted[name]
        ]
        if more or fewer or differs:
            raise ProjectionError(
                "the client's MCP servers are not the ones it was given"
                + (f": it also has {len(more)} of its own" if more else "")
                + (f": it lacks {', '.join(fewer)}" if fewer else "")
                + (f": it would run another way {', '.join(differs)}" if differs else "")
            )
        return dict(self._held)


def _claude_code(
    binding: EndpointBinding, secret: Secret | None
) -> tuple[dict[str, Any], dict[str, Secret]]:
    # Claude Code is given no program to start (``NO_DIRECTORY``) and no endpoint
    # that takes a credential (``NO_TOKEN``).
    assert binding.transport != "stdio" and secret is None
    return {"type": "sse" if binding.transport == "sse" else "http", "url": binding.url}, {}


def _codex(
    binding: EndpointBinding, secret: Secret | None
) -> tuple[dict[str, Any], dict[str, Secret]]:
    given: dict[str, Secret] = {}
    if binding.transport == "stdio":
        assert binding.command is not None
        entry: dict[str, Any] = {"command": binding.command[0], "args": list(binding.command[1:])}
        # Where the router started it to ask what it serves, a client starts it too.
        entry["cwd"] = binding.directory
        if secret is not None and binding.credential_env is not None:
            # Codex hands a server the variables it names, under their own names.
            entry["env_vars"] = [binding.credential_env]
            given[binding.credential_env] = secret
        return entry, given
    entry = {"url": binding.url}
    if secret is not None:
        entry["bearer_token_env_var"] = variable(binding.name)
        given[variable(binding.name)] = secret
    return entry, given


#: Why a program is not given to Claude Code to start.
NO_DIRECTORY = (
    "Claude Code starts a server's program in the directory of its session and has no "
    "setting for another: the program would not run where it was checked"
)


#: The relay of the run's broker, as it is named in the directory it runs from (``desk``).
RELAY_FILE = "relay.py"
#: The name a child's client knows the run's tools by: its tools are ``mcp__tools__…``.
RELAY_SERVER = "tools"
#: In the directory of a dispatch's tools: the socket the relay connects to.
RELAY_SOCKET = "tools.sock"


def desk_place(scratch: Path) -> Path:
    """Where a dispatch's tools are served from (``desk.Desk``): a directory beside its
    scratch directory, made for it by its desk and removed by it. A boxed client is shown
    that one as the dispatch's own (``sandbox.Sandbox.wrap``), and no other relay so."""
    return scratch.with_name(scratch.name + ".tools")


def interpreter() -> Path:
    """The Python the relay is started with: the router's own, links resolved, so that the
    path a boxed client is given is the file it is shown."""
    return Path(sys.executable).resolve()


def installation() -> Path:
    """Where that Python keeps its standard library: what the relay needs besides itself."""
    return Path(sys.base_prefix).resolve()


def relay_entry(client: NativeClient, directory: str) -> dict[str, Any]:
    """How a client starts the relay of the dispatch whose tools are in ``directory``.

    The one description of it (ADR 0026): ``Desk.projection`` writes it, and a
    projection that names a relay holds exactly it, which is what lets a
    subscription run start it beside its login (``Projected``).
    """
    entry: dict[str, Any] = {
        "command": str(interpreter()),
        "args": ["-I", "-S", f"{directory}/{RELAY_FILE}", directory, RELAY_SOCKET],
    }
    if client == "codex":
        entry["cwd"] = directory
    else:
        entry["type"] = "stdio"
    return entry


def relayed(client: NativeClient, directory: str, profile: ChildProfile) -> Projected:
    """The configuration of a dispatch given the run's tools: the relay, and nothing else."""
    return Projected.of(
        client,
        {TABLES[client]: {RELAY_SERVER: relay_entry(client, directory)}},
        {},
        profile=profile,
        relay=directory,
        also=(str(installation()),),
    )


#: Why one of the person's own sources is given to no client.
THROUGH_ROUTER = (
    "it is reached through the router alone: a run is given its tools by the run's broker, "
    "which holds every call against the rules"
)


#: Why an endpoint that takes a credential is not given to Claude Code.
NO_TOKEN = "it is opened by a credential, and " + NO_READBACK


def _parsed(client: NativeClient, text: str) -> dict[str, Any]:
    return tomllib.loads(text) if client == "codex" else json.loads(text)


def _digest(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


def servers(
    client: NativeClient,
    bindings: Sequence[tuple[EndpointBinding, Secret | None]],
    left_out: list[tuple[str, str]],
) -> tuple[dict[str, Any], dict[str, Secret]]:
    """The document's servers and the variables they need, for endpoints already admitted.

    Taken in the order they are bound. One that cannot be given beside those
    before it is left out and named.
    """
    found: dict[str, Any] = {}
    environment: dict[str, Secret] = {}
    for binding, secret in bindings:
        if client == "codex" and binding.transport == "sse":
            left_out.append((binding.name, "codex has no SSE transport"))
            continue
        if client == "claude-code" and binding.transport == "stdio":
            # It starts a server in its session's directory and with its whole
            # environment, and has a setting for neither.
            left_out.append((binding.name, NO_DIRECTORY))
            continue
        if client == "claude-code" and secret is not None:
            # The credential would not be released (``Projected.release``): an endpoint
            # the client cannot open is not one the run has, and is not counted as one.
            left_out.append((binding.name, NO_TOKEN))
            continue
        entry, given = (_claude_code if client == "claude-code" else _codex)(binding, secret)
        clash = sorted(set(given) & set(environment))
        if clash:
            # Two stdio servers that read their credential from one variable name.
            left_out.append((binding.name, f"its credential variable {clash[0]} is taken"))
            continue
        found[binding.name] = entry
        environment.update(given)
    return found, environment


async def for_run(
    broker: Broker,
    profile: ChildProfile,
    client: NativeClient,
    wanted: Collection[str] | None = None,
) -> Projected:
    """The MCP configuration of one run: the endpoints of its profile that it may have all of.

    The endpoints are asked what they serve now, by the admission every call
    through the router goes by. One that serves more than the profile may
    have, answers others, or cannot be asked, is left out and named. So is
    one that serves no tool of a capability the task needs (``wanted``): a
    client is given an endpoint whole, so tools are chosen for a task by
    choosing endpoints.
    """
    if profile not in get_args(ChildProfile):
        # Its tools read by the project's grant, one call at a time (``Broker``).
        raise ValueError(
            "the router's own profile is called through the router and never projected"
        )
    # One reading of what is bound and of every credential: the value an endpoint
    # is admitted with is the value the run is given, and the one its mark is of.
    terms = broker.terms()
    seen = broker.look(terms)
    usable: list[tuple[EndpointBinding, Secret | None]] = []
    left_out: list[tuple[str, str]] = []
    judged: dict[str, Verdict] = {}
    issued: dict[str, Issued] = {}
    for binding in seen.bound(profile):
        if binding.through_router:
            # Its calls are held one by one, and only the router can hold them (ADR 0026).
            left_out.append((binding.name, THROUGH_ROUTER))
            continue
        verdict = await broker.verdict(binding, profile, terms, seen)
        if not verdict.usable:
            # Without the names an endpoint gives its tools: this is read by a run.
            left_out.append((binding.name, "; ".join(verdict.problems(names=False))))
            continue
        if wanted is not None and not any(tool.capability in wanted for tool in verdict.tools):
            left_out.append((binding.name, "it serves no tool of a capability this task needs"))
            continue
        usable.append((binding, seen.secret(binding)))
        judged[binding.name] = verdict
        issued[binding.name] = Issued(
            binding.name, binding.content_digest(), verdict.digest, seen.generation(binding)
        )
    made, environment = servers(client, usable, left_out)
    lacking: dict[str, tuple[str, ...]] = {}
    if wanted is not None:
        # By what this client is given: an endpoint left out for it serves it nothing.
        lacking = missing(
            [judged[name] for name in made], terms.rules, terms.policy, profile, wanted
        )
    return Projected.of(
        client,
        {TABLES[client]: made},
        environment,
        profile=profile,
        endpoints=tuple(made),
        left_out=tuple(left_out),
        unserved=tuple(sorted(lacking.items())),
        basis=tuple(issued[name] for name in made),
        policy_version=terms.policy.version,
    )


async def standing(broker: Broker, projected: Projected) -> list[str]:
    """Why a document that was handed to a run would not be handed to it now. Empty: it would.

    Asked by whoever holds the run, before each of its dispatches and while
    it runs. An answer that is not empty means the process that holds the
    credentials is to be ended: nothing else takes them back.
    """
    terms = broker.terms()
    if not terms.admitted:
        return ["the run is not admitted any more"]
    seen = broker.look(terms)
    bound = {binding.name: binding for binding in seen.bound(projected.profile)}
    found: list[str] = []
    for was in projected.basis:
        name = was.endpoint
        binding = bound.get(name)
        if binding is None:
            found.append(f"endpoint '{name}' is not bound for a {projected.profile} any more")
            continue
        if binding.content_digest() != was.binding:
            found.append(f"endpoint '{name}' is bound another way than it was")
            continue
        verdict = await broker.verdict(binding, projected.profile, terms, seen)
        if not verdict.usable:
            found.append(f"endpoint '{name}': " + "; ".join(verdict.problems(names=False)))
        elif seen.generation(binding) != was.generation:
            # Also after a restart of whoever holds the run: no earlier mark is equal then.
            found.append(
                f"endpoint '{name}' is opened by another credential than the run was given"
            )
        elif verdict.digest != was.surface:
            found.append(f"endpoint '{name}' serves something else than it did")
    return found


_TOML_ESCAPES = {'"': '\\"', "\\": "\\\\", "\n": "\\n", "\t": "\\t", "\r": "\\r"}


def _toml_string(text: str) -> str:
    """A TOML basic string. Raises ``ValueError`` for what no TOML document can hold."""
    out = ['"']
    for character in text:
        code = ord(character)
        if character in _TOML_ESCAPES:
            out.append(_TOML_ESCAPES[character])
        elif 0xD800 <= code <= 0xDFFF:
            raise ValueError("half of a surrogate pair is not a character a configuration holds")
        elif code < 0x20 or code == 0x7F:
            out.append(f"\\u{code:04X}")
        else:
            # As it is. The document is written as UTF-8, which TOML is.
            out.append(character)
    return "".join(out) + '"'


def toml(document: Mapping[str, Any]) -> str:
    """A Codex configuration as text, to be written as UTF-8. Only what ``for_run`` makes."""

    def value(item: Any) -> str:
        if isinstance(item, list):
            return "[" + ", ".join(value(one) for one in item) + "]"
        return _toml_string(str(item))

    lines: list[str] = []
    for name, entry in document.get("mcp_servers", {}).items():
        lines.append(f"[mcp_servers.{value(name)}]")
        lines.extend(f"{field_} = {value(item)}" for field_, item in entry.items())
        lines.append("")
    return "\n".join(lines)
