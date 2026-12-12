"""Claude Code as a child of a run: ``claude -p`` for one dispatch.

What the client is started with was looked at with the installed client
itself, offline against a stand-in for its API (ADR 0014, "What was checked,
and against what"):

* ``--restricted --safe-mode --setting-sources "" --strict-mcp-config
  --disable-slash-commands --no-session-persistence --permission-prompts
  none`` loads nothing of the login's home and nothing of the project: no
  hook, memory file, skill, agent, plugin, MCP server or permission setting;
* ``--tools`` is the whole list of built-in tools. A reader has ``Read``,
  ``Glob`` and ``Grep`` in mode ``dontAsk``; a writer has ``Edit`` and
  ``Write`` as well in mode ``acceptEdits``, which the client keeps to the
  working directory. No child has a shell: a shell is not kept to a
  directory by the client, and that is the sandbox's to do (TCD-69). A run
  given the run's tools has ``ToolSearch`` as well: without it the client
  sends every tool's definition with every request (2.1.346, ADR 0029);
* a login is asked before every run whom it is signed in as (``claude auth
  status --json``): by the subscription (``claude.ai``, first party) of the
  account its binding admits, or the run is not started;
* the first event of a run (``system/init``) says which tools, MCP servers,
  permission mode and login the client really has. It is held against what
  was asked for, and a run whose client has more is ended there. It comes
  after the client was given the task (2.1.336 says nothing before), so it
  ends a run and fails it; it does not keep the task from the model. What
  does is decided before the start: the command line, the run's MCP file
  with no credential in it, and the login. A run without the event fails;
* which model answered is in the ``assistant`` events and nowhere else, and
  whether a run failed is ``is_error`` of the ``result`` event (its
  ``subtype`` reads ``success`` for a failed API call too).
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from decimal import ROUND_CEILING, Context, Decimal, InvalidOperation, localcontext
from pathlib import Path
from typing import Any, Final

from ..config.credentials import Secret
from ..contracts.run import NormalizedError, Usage
from ..tools.projection import FILES, NO_READBACK, ProjectionError, desk_place
from . import environment, process, sandbox
from .base import (
    Capabilities,
    Deadline,
    Outcome,
    Progress,
    Readiness,
    Seat,
    Task,
    Transcript,
    answered,
    ended_error,
    error,
    finished,
    how_it_ended,
    mismatch,
    model_name,
    usage,
)
from .base import unstarted as not_started
from .sandbox import Sandbox, SandboxError

NAME: Final = "claude-code"
READS = ("Read", "Glob", "Grep")
WRITES = (*READS, "Edit", "Write")
#: The client's own tool that loads a deferred tool's definition. A run given the run's tools
#: has it: without it the client turns deferred loading off and sends every definition with
#: every request (ADR 0029). It reads nothing but the client's list of the run's tools.
SEARCH: Final = "ToolSearch"
#: Every option a run is started with. Readiness looks for each in the client's own help.
OPTIONS = (
    "--print",
    "--output-format",
    "--verbose",
    "--model",
    "--restricted",
    "--safe-mode",
    "--setting-sources",
    "--disable-slash-commands",
    "--no-session-persistence",
    "--permission-prompts",
    "--strict-mcp-config",
    "--mcp-config",
    "--tools",
    "--allowedTools",
    "--disallowedTools",
    "--permission-mode",
)
#: Why a subscription run is given no server the client starts itself.
BESIDE_LOGIN = (
    "a stdio MCP server would run inside the client's boundary, beside the login's files, "
    "and no rule of the client holds it: a subscription run is given HTTP servers only"
)
#: What the client calls a model it made up for an error message: no model's answer.
SYNTHETIC = "<synthetic>"
#: How often the client asks its API again before it reports the failure.
RETRIES = "2"
_KEY = "ANTHROPIC_API_KEY"
#: Who serves every model this client runs, by key or by login.
PROVIDER = "anthropic"
#: How a login says it is signed in by a subscription (``auth status``), and how the first
#: event of a run says it has no key (``apiKeySource``).
SUBSCRIPTION = {"authMethod": "claude.ai", "apiProvider": "firstParty"}
NO_KEY = "none"
#: The status ``auth status`` ends with when it says that nobody is signed in (2.1.336).
SIGNED_OUT = 1
#: What an adapter makes in a run's directory for the client, removed when the run is over.
MADE = ("prompt", FILES[NAME], "nothing", "client", "home", "tmp")
#: How long a question to the client that asks no model may take.
_QUESTION = 30.0


def mode(task: Task) -> str:
    return "acceptEdits" if task.run.workspace.writable else "dontAsk"


def tools(task: Task) -> tuple[str, ...]:
    own = WRITES if task.run.workspace.writable else READS
    return (*own, SEARCH) if given(task) else own


def denied(seat: Seat) -> tuple[str, ...]:
    """The client's own rules against what its box must show it: its login and its processes.

    A subscription's login home is in the box (the client renews its token
    there), and ``/proc`` shows the client's environment. No shell tool is
    given; these rules keep the file tools from both. They are the client's
    rules, not the box's: the separation of the login from the model's process
    is a follow-up (ADR 0017).
    """
    places = ["/proc"]
    home = _home(seat)
    if home is not None:
        places.append(str(home))
    return tuple(f"{tool}(/{place}/**)" for place in places for tool in ("Read", "Edit"))


def given(task: Task) -> tuple[str, ...]:
    """The MCP servers of the run: those of the file the client is started with."""
    return () if task.tools is None else tuple(sorted(task.tools.expected))


def arguments(seat: Seat, task: Task, mcp: Path) -> list[str]:
    """The whole command line of a run. The task is not on it: it is read from standard input."""
    servers = given(task)
    return [
        str(seat.program),
        "--print",
        "--output-format",
        "stream-json",
        "--verbose",
        "--model",
        seat.entry.model,
        "--restricted",
        # Safe mode starts no MCP server, not even one of the run's own file (2.1.337). A run
        # that is given the run's tools starts without it. What else it keeps out, the
        # others keep out too: nothing of the login's home or of the project reached the
        # model without it (ADR 0026), and the first event is held to that (``_held``).
        *(() if servers else ("--safe-mode",)),
        "--setting-sources",
        "",
        "--disable-slash-commands",
        "--no-session-persistence",
        "--permission-prompts",
        "none",
        "--strict-mcp-config",
        "--mcp-config",
        str(mcp),
        "--tools",
        ",".join(tools(task)),
        # Nobody answers a prompt, so a tool of a server the run was given is allowed by
        # name: the server's whole surface, which is what an endpoint is (ADR 0012).
        *(("--allowedTools", ",".join(f"mcp__{name}" for name in servers)) if servers else ()),
        "--disallowedTools",
        ",".join(denied(seat)),
        "--permission-mode",
        mode(task),
    ]


def shown(task: Task, own: Mapping[str, str]) -> tuple[Path, ...]:
    """What a boxed run is shown besides its places: stdio servers' programs, certificate files.

    A program named by its whole path is shown at that path; one named by its
    name is looked up on the child's ``PATH``, which is the system's and in the
    box already. A certificate setting the child inherits is shown when it
    names a file or directory outside ``/etc`` and ``/usr``.
    """
    found: list[Path] = []
    if task.tools is not None:
        for described in task.tools.expected.values():
            if described.transport == "stdio" and described.target[0].startswith("/"):
                found.append(Path(described.target[0]))
        if task.tools.relay is not None:
            # The run's broker (ADR 0026): what the relay's Python needs where the system
            # the box shows does not hold it. Its directory is the dispatch's own (``relay``);
            # another is shown, if at all, as anything else besides the child's places.
            if relay(task) is None:
                found.append(Path(task.tools.relay))
            system = [place.resolve() for place in sandbox.exposed()]
            found += [
                Path(path)
                for path in task.tools.also
                if not any(Path(path).is_relative_to(place) for place in system)
            ]
    inherited = environment.child(Path("/nonexistent"), own)
    for name in ("SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS"):
        value = inherited.get(name, "")
        if value.startswith("/") and not value.startswith(("/etc/", "/usr/")):
            found.append(Path(value))
    # What is not there is not shown: the client goes without it, as it would outside.
    return tuple(dict.fromkeys(path for path in found if path.exists()))


def relay(task: Task) -> Path | None:
    """The directory the run's relay runs from, when it is the one the dispatch's desk made
    beside its scratch directory (``projection.desk_place``): shown to a boxed client as the
    dispatch's own, read-only, though it lies among the router's places (ADR 0026)."""
    if task.tools is None or task.tools.relay is None:
        return None
    given = Path(task.tools.relay)
    return given if given == desk_place(task.scratch) else None


def own_environment(
    seat: Seat, scratch: Path, api_base: str | None = None
) -> tuple[dict[str, str], dict[str, Secret]]:
    """Where the client finds its login, and the key of a run that is paid by key."""
    own = {
        "DISABLE_AUTOUPDATER": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        # Left to itself the client asks a refusing API again for minutes, and the run
        # ends as a timeout that says nothing. Twice more, then the run says what it was.
        "CLAUDE_CODE_MAX_RETRIES": RETRIES,
        # The run's tools are loaded when the model searches for one, whatever the client's
        # own rule for when to defer would say (ADR 0029). Without them there is nothing to
        # defer, and the client says so.
        "ENABLE_TOOL_SEARCH": "true",
    }
    if api_base is not None:
        own["ANTHROPIC_BASE_URL"] = api_base
    if seat.native:
        assert seat.account is not None and seat.account.home is not None
        return {**own, "CLAUDE_CONFIG_DIR": seat.account.home}, {}
    assert seat.key is not None
    # A directory of the run's own: a key is no reason to read anybody's login.
    return {**own, "CLAUDE_CONFIG_DIR": str(scratch / "client")}, {_KEY: seat.key}


def seat_problems(seat: Seat) -> list[str]:
    """What keeps a seat from being used at all, before any program is started."""
    problems = []
    if seat.entry.runtime_adapter != NAME:
        problems.append(f"model '{seat.entry.id}' is not run by {NAME}")
    if seat.entry.provider != PROVIDER:
        # The client takes a key or a login to Anthropic's API: a model another provider
        # serves would be paid and judged as that provider's and sent to Anthropic's.
        problems.append(
            f"model '{seat.entry.id}' names provider '{seat.entry.provider}': {NAME} "
            f"goes to {PROVIDER}'s API"
        )
    if not seat.program.is_absolute() or not seat.program.is_file():
        problems.append(f"the client's program is not a file: {seat.program}")
    if seat.native:
        if seat.account is None or seat.account.home is None:
            problems.append(
                "a subscription login is in a home the account binding names: none is named, "
                "and no home is guessed"
            )
        elif not Path(seat.account.home).is_dir():
            problems.append(f"the login's home is not a directory: {seat.account.home}")
        if seat.account is not None and seat.account.identity is None:
            problems.append(
                "the account binding names no identity: which account the client is signed "
                "in to is then nobody's to say"
            )
    elif seat.key is None:
        problems.append("a model that is paid by key needs its key resolved")
    elif environment.too_short([seat.key]):
        problems.append(
            f"the key is shorter than {environment.SHORTEST} characters: it could not be taken "
            "out of what the client writes"
        )
    unsupported = environment.unsupported()
    if unsupported is not None:
        problems.append(unsupported)
    return problems


def _home(seat: Seat) -> Path | None:
    """The login's home a boxed client sees: a subscription's, which it renews its token in."""
    if seat.native and seat.account is not None and seat.account.home:
        return Path(seat.account.home)
    return None


def signed_in(
    seat: Seat,
    directory: Path,
    own: Mapping[str, str],
    deadline: Deadline,
    wrap: Callable[[list[str]], list[str]] = lambda command: command,
) -> tuple[process.Ended, NormalizedError | None]:
    """Whether the login is the account its binding admits, signed in by its subscription.

    The client is asked in the environment the run will have (``auth status
    --json``). ``None``: it is. An answer counts from a question that ended
    by itself and left nothing running: that it is signed in, with status 0;
    that it is not (``loggedIn`` false), with the status the client ends such
    an answer with (``SIGNED_OUT``). Anything else is no answer. The address
    is compared as ``AccountIdentity.admits`` says; an organization the
    binding names has to be the one the client says. The client's values are
    not repeated in what is said. ``wrap`` starts the question inside the
    boundary the run has (``ClaudeCode._boxed``).
    """
    assert seat.account is not None and seat.account.identity is not None
    admitted = seat.account.identity
    said: list[bytes] = []
    ended = process.run(
        wrap([str(seat.program), "auth", "status", "--json"]),
        environment=environment.child(directory, own),
        directory=directory,
        said=_nothing(directory),
        limits=process.Limits(seconds=deadline.most(_QUESTION), line_bytes=1 << 20),
        line=said.append,
        cancel=deadline.cancel,
    )
    stopped = ended_error(ended)
    if stopped is not None:
        return ended, stopped
    if not ended.all_ended:
        return ended, error(
            "runtime_missing", "the question whom the login is signed in as left something running"
        )
    try:
        status = json.loads(b"\n".join(said))
    except (ValueError, RecursionError):
        status = None
    logged_in = status.get("loggedIn") if isinstance(status, dict) else None
    if not isinstance(status, dict) or not isinstance(logged_in, bool):
        return ended, error(
            "runtime_missing",
            f"the client did not say whom it is signed in as (it ended with {how_it_ended(ended)})",
        )
    if not logged_in:
        if ended.how == "exited" and ended.exit == SIGNED_OUT:
            return ended, error("auth_failed", "the client is not signed in in the login's home")
        return ended, error(
            "runtime_missing",
            f"the client said it is not signed in and ended with {how_it_ended(ended)}, which "
            "is not how it says so",
        )
    if not answered(ended):
        return ended, error(
            "runtime_missing",
            f"the client's answer whom it is signed in as ended with {how_it_ended(ended)}",
        )
    # What is not said is not known, and is the client's to say: only what was said and is
    # another than the binding admits is a login the policy does not allow.
    stated = {name: status.get(name) for name in (*SUBSCRIPTION, "email")}
    if admitted.organization is not None:
        stated["orgId"] = status.get("orgId")
    unsaid = [name for name, value in stated.items() if not isinstance(value, str) or not value]
    if unsaid:
        return ended, error(
            "runtime_missing",
            f"the client did not say how and as whom it is signed in ({', '.join(unsaid)})",
        )
    if any(stated[name] != value for name, value in SUBSCRIPTION.items()):
        return ended, error(
            "policy_denied",
            "the client is signed in in the login's home otherwise than by the subscription "
            "the model names (a key, or another provider)",
        )
    if not admitted.admits(stated["email"]):
        return ended, error(
            "policy_denied", "the client is signed in as another account than the binding admits"
        )
    if admitted.organization is not None and stated["orgId"] != admitted.organization:
        return ended, error(
            "policy_denied",
            "the client is signed in in another organization than the binding admits",
        )
    return ended, None


def _nothing(directory: Path) -> Path:
    """An empty file, for a question to the client that is given no input."""
    nothing = directory / "nothing"
    if not nothing.exists():
        environment.written(nothing, "")
    return nothing


class _Reading:
    """What a run's events say, taken in as they come."""

    def __init__(
        self,
        seat: Seat,
        task: Task,
        scrub: environment.Scrub,
        progress: Callable[[Progress], None] | None,
        stop: threading.Event,
    ) -> None:
        self._seat, self._task, self._scrub = seat, task, scrub
        self._progress, self._stop = progress, stop
        self.init: dict[str, Any] | None = None
        self.result: dict[str, Any] | None = None
        self.models: list[str] = []
        self.changed: list[str] = []
        #: Every file a model asked to write, written or not.
        self.attempted: list[str] = []
        self.denied: list[str] = []
        self.transcript = Transcript()
        #: Lines that are not an event: a stream that has them is damaged.
        self.unread = 0
        #: Events out of a run's order: before the client said what it runs with, a second
        #: such word, or anything after the run's end. None of them is taken in.
        self.disordered = 0
        #: Decided while the run goes on, and ends it: the client is not what was asked for.
        self.refused: NormalizedError | None = None
        #: Files a model asked to write, by the call: one is changed once the call is answered.
        self._asked: dict[str, str] = {}

    def line(self, raw: bytes) -> None:
        # Decoded first and cleaned as decoded: whatever a line spells, nothing read from it
        # holds a secret of the run.
        text, event = self._scrub.read(raw)
        self.transcript.add(text)
        if not text.strip():
            return
        if not isinstance(event, dict):
            self.unread += 1
            return
        kind, subtype = event.get("type"), event.get("subtype")
        if not isinstance(kind, str) or not kind or not isinstance(subtype, str | None):
            # An event says what it is, or it is not one: a stream that has it is damaged.
            self.unread += 1
            return
        init = kind == "system" and subtype == "init"
        if (
            self.result is not None
            or (init and self.init is not None)
            or (self.init is None and kind != "system")
        ):
            # A run begins with what the client runs with and ends with its result: what
            # comes before the one or after the other changes nothing of what is handed on.
            self.disordered += 1
            return
        if init:
            self.init = event
            self.refused = self._held(event)
            if self.refused is not None:
                self._stop.set()
            self._say("started", f"{NAME} {event.get('claude_code_version', '')}".strip())
        elif kind == "system" and subtype == "permission_denied":
            self._say("denied", str(event.get("tool_name") or event.get("tool") or "a tool"))
        elif kind == "assistant":
            self._assistant(event.get("message"))
        elif kind == "user":
            self._answered(event.get("message"))
        elif kind == "result":
            self.result = event
            self._say("usage", "the client reported its end")

    def _say(self, kind: Any, text: str) -> None:
        if self._progress is not None:
            self._progress(Progress(kind, text[:500]))

    def _parts(self, message: object, *, text: bool) -> list[dict[str, Any]] | None:
        """The parts of a message, each of them saying what it is. ``None``: it is damaged.

        ``text``: a message whose content is text alone, not a list of parts.
        """
        if not isinstance(message, dict):
            return None
        content = message.get("content")
        if content is None or (text and isinstance(content, str)):
            return []
        if not isinstance(content, list) or not all(
            isinstance(part, dict) and isinstance(part.get("type"), str) for part in content
        ):
            return None
        return content

    def _assistant(self, message: object) -> None:
        parts = self._parts(message, text=False)
        if parts is None or not isinstance(message, dict):
            self.unread += 1
            return
        if "model" in message:
            model = model_name(message["model"])
            if model is None:
                # A name a run's record does not take is no model's name.
                self.unread += 1
                return
            if model != SYNTHETIC and model not in self.models:
                self.models.append(model)
        for part in parts:
            if part["type"] == "text":
                if not isinstance(part.get("text"), str):
                    self.unread += 1
                    continue
                self._say("message", part["text"])
            elif part["type"] == "tool_use":
                name, call, asked = part.get("name"), part.get("id"), part.get("input")
                if not (
                    isinstance(name, str) and isinstance(call, str) and isinstance(asked, dict)
                ):
                    self.unread += 1
                    continue
                self._say("tool", name)
                path = asked.get("file_path")
                if name in ("Edit", "Write") and isinstance(path, str):
                    self._asked[call] = path
                    if path not in self.attempted:
                        self.attempted.append(path)

    def _answered(self, message: object) -> None:
        """A call to write that the client answered without an error is a file it changed.

        Without an error: ``is_error`` is false or not there, as the client
        leaves it out of an answer that is none. Any other value is damage.
        """
        parts = self._parts(message, text=True)
        if parts is None:
            self.unread += 1
            return
        for part in parts:
            if part["type"] != "tool_result":
                continue
            call, failed = part.get("tool_use_id"), part.get("is_error", False)
            if not isinstance(call, str) or not isinstance(failed, bool):
                self.unread += 1
                continue
            path = self._asked.pop(call, None)
            if path is not None and not failed and path not in self.changed:
                self.changed.append(path)

    def _held(self, init: Mapping[str, Any]) -> NormalizedError | None:
        """Hold what the client says it has against what it was started to have."""
        task = self._task
        servers = set(given(task))
        allowed = set(tools(task))
        has = init.get("tools")
        if not isinstance(has, list) or not all(isinstance(one, str) for one in has):
            return error("malformed_output", "the client did not say which tools it has")
        beyond = sorted(
            one
            for one in has
            if one not in allowed
            and not any(one.startswith(f"mcp__{server}__") for server in servers)
        )
        if beyond:
            return error(
                "policy_denied",
                f"the client has tools the run was not given ({', '.join(beyond[:8])}): ended",
            )
        if servers and SEARCH not in has:
            # Without it every definition of the run's tools goes with every request: more
            # than the dispatch was sized to read (ADR 0029).
            return error(
                "policy_denied",
                f"the client has no {SEARCH}, and would send every definition of the run's "
                "tools with every request: ended",
            )
        listed = init.get("mcp_servers")
        named = {
            str(one.get("name")): str(one.get("status"))
            for one in (listed if isinstance(listed, list) else ())
            if isinstance(one, dict)
        }
        loaded: list[str] = []
        for key in ("skills", "slash_commands"):
            found = init.get(key)
            if found is None and not servers:
                # Started in safe mode (``arguments``), which loads neither.
                continue
            if not isinstance(found, list) or not all(isinstance(one, str) for one in found):
                # Without safe mode only the client's word says that nothing was loaded.
                return error(
                    "malformed_output", f"the client did not say which {key} it loaded: ended"
                )
            loaded += found
        if loaded:
            # Nothing of a login's home or of a project is a run's (ADR 0014, ADR 0026).
            return error(
                "policy_denied",
                f"the client loaded what the run was not given ({', '.join(loaded[:8])}): ended",
            )
        if set(named) - servers:
            more = ", ".join(sorted(set(named) - servers)[:8])
            return error(
                "policy_denied", f"the client has MCP servers the run was not given ({more}): ended"
            )
        lacking = sorted(name for name in servers if named.get(name) != "connected")
        if lacking:
            return error(
                "tool_denied",
                f"the client did not reach the run's tools ({', '.join(lacking[:8])}): ended",
            )
        if init.get("permissionMode") != mode(task):
            return error(
                "policy_denied",
                f"the client runs in mode '{init.get('permissionMode')}' and not '{mode(task)}'",
            )
        # Where the run's requests are signed: nowhere but the login for a subscription,
        # the run's own variable for a key.
        source = NO_KEY if self._seat.native else _KEY
        if init.get("apiKeySource") != source:
            return error(
                "policy_denied",
                "the client signs its requests otherwise than the seat says "
                f"(apiKeySource '{init.get('apiKeySource')}', not '{source}'): ended",
            )
        return None


def _count(usage: Mapping[str, Any], name: str) -> int | None:
    value = usage.get(name)
    whole = isinstance(value, int) and not isinstance(value, bool) and value >= 0
    return value if whole else None


def usage_of(seat: Seat, result: Mapping[str, Any]) -> Usage:
    """A run's tokens as the router counts them: all that was read, how much of it from a cache.

    What was read is the sum of three counts, and is known only when all three
    are; a count or an amount the client did not say, or said in a way the
    contract does not take, is not known.
    """
    said = result.get("usage")
    counts = said if isinstance(said, dict) else {}
    parts = [
        _count(counts, name)
        for name in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    ]
    read = None if None in parts else sum(part for part in parts if part is not None)
    return usage(
        seat,
        input_tokens=read,
        cached_input_tokens=parts[2],
        output_tokens=_count(counts, "output_tokens"),
        usd=charge(result.get("total_cost_usd")),
    )


#: How an amount is read: the same whatever the caller's own context is, and never rounded
#: down to less than it was.
_AMOUNT = Context(prec=40, rounding=ROUND_CEILING, traps=[InvalidOperation])
_CENT_FRACTION = Decimal("0.000001")


def charge(stated: object) -> Decimal | None:
    """What the client said a run cost, in dollars to a millionth. ``None``: not an amount.

    The amount it said is held to what an amount is (finite, not below
    nought) before it is rounded: a charge below nought is no charge, even
    one that would round to nought.
    """
    if not isinstance(stated, int | float | str | Decimal) or isinstance(stated, bool):
        return None
    try:
        with localcontext(_AMOUNT):
            found = Decimal(str(stated))
            if not found.is_finite() or found < 0:
                return None
            return found.copy_abs().quantize(_CENT_FRACTION)
    except (ArithmeticError, ValueError):
        return None


_QUOTA = re.compile(r"usage limit|quota|credit balance|billing", re.IGNORECASE)


def failure_of(result: Mapping[str, Any] | None, ended: process.Ended) -> NormalizedError | None:
    """What a run's own end says of it, once nothing from outside ended it.

    A run succeeds only by a ``result`` that says it is no error, and a client
    that then ended by itself with status 0: a signal is no end of a run.
    """
    if result is None:
        if ended.exit == 0:
            return error("malformed_output", "the client ended without saying how the run ended")
        return error("internal", f"the client ended with {how_it_ended(ended)} and said nothing")
    flag = result.get("is_error")
    if not isinstance(flag, bool):
        return error("malformed_output", "the client's last event does not say whether it failed")
    if not flag:
        if ended.exit != 0:
            return error(
                "internal", f"the client reported no error and ended with {how_it_ended(ended)}"
            )
        if not isinstance(result.get("result"), str | None):
            return error("malformed_output", "the client's answer is not text")
        return None
    said = result.get("result")
    words = said if isinstance(said, str) else str(result.get("subtype") or "an error")
    status = result.get("api_error_status")
    if status in (401, 403) or "not logged in" in words.lower():
        return error("auth_failed", words)
    if status == 429:
        return error("quota_exhausted" if _QUOTA.search(words) else "rate_limited", words)
    if isinstance(status, int) and status >= 500:
        return error("interrupted", words)
    if result.get("terminal_reason") == "aborted_tools":
        return error("interrupted", words)
    return error("internal", words)


class ClaudeCode:
    """The adapter. It holds nothing between runs.

    ``api_base`` is for a test against a stand-in. Nothing else says where the
    client's API is: no variable of the router's environment is handed on that
    could (``environment.INHERITED``).
    """

    name = NAME

    def __init__(self, api_base: str | None = None, sandbox: Sandbox | None = None) -> None:
        self._api_base = api_base
        #: The boundary every run is started inside (``sandbox``), or none: a test's stand-in.
        self._sandbox = sandbox

    def capabilities(self) -> Capabilities:
        return Capabilities(
            adapter=NAME,
            auth=frozenset({"native_subscription", "api_key"}),
            writes=True,
            actual_model="always",
            cost=True,
            # No command of the client says how it would run its servers (ADR 0012).
            credentialed_tools=False,
        )

    def _boxed(self, command: list[str], seat: Seat, directory: Path) -> list[str]:
        """A question to the client (version, help, sign-in) inside the boundary a run has.

        It works in the dispatch's private directory and sees the login's home,
        as the run does. Raises ``SandboxError`` when no boundary can be made.
        """
        if self._sandbox is None:
            return command
        return self._sandbox.wrap(
            command,
            workdir=directory,
            writable=True,
            private=directory,
            home=_home(seat),
        )

    def ready(self, seat: Seat, scratch: Path) -> Readiness:
        problems = seat_problems(seat)
        if problems:
            return Readiness(NAME, str(seat.program), problems=tuple(problems))
        try:
            directory = environment.private(scratch)
        except environment.NotPrivate as unmade:
            return Readiness(NAME, str(seat.program), problems=(str(unmade),))
        own, _ = own_environment(seat, directory, self._api_base)
        started = environment.Started()
        version = ""

        def boxed(command: list[str]) -> list[str]:
            return self._boxed(command, seat, directory)

        def asked(*given: str) -> tuple[process.Ended, str]:
            said: list[bytes] = []
            ended = process.run(
                boxed([str(seat.program), *given]),
                environment=environment.child(directory, own),
                directory=directory,
                said=_nothing(directory),
                limits=process.Limits(seconds=_QUESTION, output_bytes=1 << 20, line_bytes=1 << 20),
                line=said.append,
            )
            started.saw(ended.all_ended)
            if not ended.all_ended:
                problems.append(f"'{' '.join(given)}' left something of the client running")
            return ended, b"\n".join(said).decode("utf-8", "replace")

        # What the questions made is removed when they are all known to have ended, and only then.
        with environment.clearing(directory, MADE, lambda: started.all_ended):
            try:
                (directory / "client").mkdir(mode=0o700, exist_ok=True)
                # The client is started only inside its boundary, its questions too.
                if self._sandbox is not None:
                    unboxed = self._sandbox.ready(directory / "tmp")
                    if unboxed is not None:
                        problems.append(f"a run cannot be kept apart: {unboxed}")
                        return Readiness(NAME, str(seat.program), problems=tuple(problems))
                ended, said = asked("--version")
                if not answered(ended):
                    why = ended.unstarted or how_it_ended(ended)
                    problems.insert(0, f"the client does not start: {why}")
                    return Readiness(NAME, str(seat.program), problems=tuple(problems))
                version = said.strip().split()[0] if said.strip() else ""
                ended, help_text = asked("--help")
                lacking = [
                    option
                    for option in OPTIONS
                    if not re.search(rf"(?<![\w-]){re.escape(option)}(?![\w-])", help_text)
                ]
                if not answered(ended):
                    problems.append(
                        f"the client's help ended with {how_it_ended(ended)}: what this version "
                        "can do is not known"
                    )
                elif lacking:
                    problems.append(
                        f"this version of the client ({version}) does not have "
                        f"{', '.join(lacking)}: a run is not started without what keeps it apart"
                    )
                if seat.native:
                    ended, refused = signed_in(seat, directory, own, Deadline(_QUESTION), boxed)
                    started.saw(ended.all_ended)
                    if refused is not None:
                        problems.append(refused.message)
            except SandboxError as unboxed:
                problems.append(f"a run cannot be kept apart: {unboxed}")
            except OSError as failed:
                problems.append(f"the files of a question to the client: {failed.strerror}")
        return Readiness(NAME, str(seat.program), version=version or None, problems=tuple(problems))

    def execute(
        self,
        seat: Seat,
        task: Task,
        *,
        progress: Callable[[Progress], None] | None = None,
        cancel: threading.Event | None = None,
    ) -> Outcome:
        deadline = Deadline(task.seconds, cancel)
        began = datetime.now(UTC)

        def unstarted(failure: NormalizedError) -> Outcome:
            return not_started(task, began, failure)

        wrong = mismatch(seat, task, NAME)
        if wrong is not None:
            raise ValueError(wrong)
        problems = seat_problems(seat)
        if problems:
            return unstarted(error("runtime_missing", "; ".join(problems)))
        if task.tools is not None and task.tools.variables():
            # A file that hands on a credential. Nothing is released for this client then,
            # whatever it is told (``Projected.release``), and a run is not started without
            # what its file names.
            try:
                task.tools.release({})
            except ProjectionError as withheld:
                return unstarted(error("policy_denied", str(withheld)))
            return unstarted(error("policy_denied", NO_READBACK))
        if (
            seat.native
            and task.tools is not None
            and task.tools.relay is None
            and any(described.transport == "stdio" for described in task.tools.expected.values())
        ):
            # A server the client starts runs in the client's box, where the login's files are,
            # and is held by none of the client's rules: a subscription run is given none. The
            # run's broker's relay is the router's own, and reads nothing there (ADR 0026).
            return unstarted(error("policy_denied", BESIDE_LOGIN))
        stopped = deadline.stop()
        if stopped is not None:
            return unstarted(stopped)
        if not task.workdir.is_dir():
            return unstarted(error("internal", "the run's working directory is not a directory"))
        try:
            directory = environment.private(task.scratch)
        except environment.NotPrivate as unmade:
            return unstarted(error("internal", f"the run's directory: {unmade}"))
        started = environment.Started()
        # Whatever way this returns or raises from here: what it made in the run's directory
        # is removed once all it started has ended, and left while that is not known.
        with environment.clearing(directory, MADE, lambda: started.all_ended):
            return self._execute(seat, task, directory, started, deadline, began, progress, cancel)

    def _execute(
        self,
        seat: Seat,
        task: Task,
        directory: Path,
        started: environment.Started,
        deadline: Deadline,
        began: datetime,
        progress: Callable[[Progress], None] | None,
        cancel: threading.Event | None,
    ) -> Outcome:
        def unstarted(failure: NormalizedError, all_ended: bool = True) -> Outcome:
            return not_started(task, began, failure, all_ended)

        own, key = own_environment(seat, directory, self._api_base)
        try:
            (directory / "client").mkdir(mode=0o700, exist_ok=True)
            if seat.native:
                # Asked in the run's own environment and boundary, immediately before the run,
                # of the login the run will have: the account and the way it pays, or no task.
                try:
                    ended, refused = signed_in(
                        seat,
                        directory,
                        own,
                        deadline,
                        lambda command: self._boxed(command, seat, directory),
                    )
                except SandboxError as unboxed:
                    return unstarted(
                        error("runtime_missing", f"a run cannot be kept apart: {unboxed}")
                    )
                started.saw(ended.all_ended)
                if refused is not None:
                    return unstarted(refused, ended.all_ended)
            stopped = deadline.stop()
            if stopped is not None:
                return unstarted(stopped)
            said = environment.written(directory / "prompt", task.prompt)
            document = (
                json.dumps({"mcpServers": {}}) + "\n" if task.tools is None else task.tools.text()
            )
            mcp = environment.written(directory / FILES[NAME], document)
        except OSError as failed:
            return unstarted(error("internal", f"the run's files: {failed.strerror}"))
        scrub = environment.Scrub(key.values())

        command = arguments(seat, task, mcp)
        if self._sandbox is not None:
            try:
                command = self._sandbox.wrap(
                    command,
                    workdir=task.workdir,
                    writable=task.run.workspace.writable,
                    private=directory,
                    home=_home(seat),
                    also=shown(task, own),
                    relay=relay(task),
                )
            except SandboxError as unboxed:
                return unstarted(error("runtime_missing", f"a run cannot be kept apart: {unboxed}"))
        stop = threading.Event()
        reading = _Reading(seat, task, scrub, progress, stop)
        ended = process.run(
            command,
            environment=environment.child(directory, own, key),
            directory=task.workdir,
            said=said,
            limits=process.Limits(seconds=deadline.left()),
            line=reading.line,
            cancel=_either(cancel, stop),
        )
        started.saw(ended.all_ended)
        failure = reading.refused
        if failure is None and not (cancel is None and ended.how == "cancelled"):
            failure = ended_error(ended)
        if failure is None and reading.disordered:
            failure = error(
                "malformed_output",
                f"the client wrote {reading.disordered} events out of a run's order (before it "
                "said what it runs with, or after the run's end)",
            )
        if failure is None:
            failure = failure_of(reading.result, ended)
        # A run that says it succeeded is believed of a whole stream only: one that began
        # with what the client runs with, and holds nothing but well-formed events.
        if failure is None and reading.init is None:
            failure = error(
                "malformed_output", "the client did not say what it runs with (system/init)"
            )
        if failure is None and reading.unread:
            failure = error(
                "malformed_output",
                f"the client wrote {reading.unread} lines that are not well-formed events",
            )
        if failure is not None and failure.code == "internal" and ended.error_output.strip():
            tail = scrub.diagnostic(ended.error_output.strip().splitlines()[-1])
            if tail is not None:
                failure = error("internal", f"{failure.message} ({tail})")
        result = reading.result or {}
        denials = result.get("permission_denials")
        denied = [
            str(one.get("tool_name"))
            for one in (denials if isinstance(denials, list) else ())
            if isinstance(one, dict)
        ]
        init = reading.init or {}
        # One model answered or the run names none: of two, the one that was not asked for.
        requested = task.run.model.requested_model
        others = [model for model in reading.models if model != requested]
        actual = others[0] if others else (reading.models[0] if reading.models else None)
        if failure is None and actual is None:
            failure = error("malformed_output", "the client did not say which model answered")
        run = finished(
            task,
            began=began,
            ended=datetime.now(UTC),
            failure=failure,
            actual_model=actual,
            usage=usage_of(seat, result) if reading.result is not None else None,
            all_ended=ended.all_ended,
        )
        answer = result.get("result")
        version = init.get("claude_code_version")
        succeeded = run.state == "succeeded"
        return Outcome(
            run=run,
            # Only of a run that succeeded: a model nobody authorized answered no question.
            answer=scrub(answer) if succeeded and isinstance(answer, str) else None,
            changed=tuple(reading.changed) if succeeded else (),
            attempted=tuple(reading.attempted),
            denied=tuple(denied),
            client_version=version if isinstance(version, str) else None,
            transcript=tuple(reading.transcript.lines),
            all_ended=ended.all_ended,
        )


def _either(asked: threading.Event | None, stop: threading.Event) -> threading.Event:
    """One event for "end the run": the caller's word or the adapter's own."""
    if asked is None:
        return stop
    caller = asked

    class _Either(threading.Event):
        def is_set(self) -> bool:
            return caller.is_set() or stop.is_set()

    return _Either()
