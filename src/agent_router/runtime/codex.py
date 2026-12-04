"""Codex as a child of a run: ``codex exec`` for one dispatch.

What the client is started with was looked at with the installed client
itself, offline against a stand-in for its API (ADR 0014, "What was checked,
and against what"):

* ``--ignore-user-config --ignore-rules --ephemeral`` with the features and
  settings of ``SETTINGS`` and ``DISABLED`` leave a model one tool, the
  shell, and nothing of the login's home but a global ``AGENTS.md``. A home
  that has one is refused: it would instruct every run;
* the shell is the client's own sandbox (bubblewrap) under a permission
  profile made for the run: the system's programs, the working directory
  (to write only for a writer) and the client's own files to read, and
  nothing else. The login's home is not in it at all, so the login file is
  not there to be read, and neither is the network;
* **a sandbox that cannot start fails no run and leaves no event**: the
  model is told that its command failed and the run ends as a success. So a
  run is started only after one command was run under its very profile
  (``codex sandbox``) and found what it has to find and nothing more;
* **what the model is shown depends on the client's catalog of models as
  well as on its settings**: the catalog entry of a model can give it tools
  no feature switches off (sub-agents of another model, a clock, messages to
  a user). A run is given a catalog of its own, the client's own bundled one
  with those taken out of the model's entry, and is started only after the
  client said, with the run's very settings, which tools the model would be
  shown (``codex debug prompt-input``) and they were the run's and no more;
* a login is asked before every run how and as whom it is signed in: by
  ChatGPT (``codex login status``) as the account its binding admits (the
  client's own app server, ``account/read``), or the run is not started;
* the client names the model that answered only when it was another one
  (an item ``model rerouted: A -> B``), and says what failed in words alone.
  The words are read by the patterns of ``FAILURES``, and anything else is
  an ``internal`` error with the client's sentence in it.
"""

from __future__ import annotations

import json
import re
import secrets as random
import shlex
import threading
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

from ..client.hook import CHILD_ENV
from ..config.credentials import Secret
from ..contracts.project import AccountIdentity
from ..contracts.run import ErrorCode, NormalizedError, Usage
from ..tools.projection import TABLES, Projected, ProjectionError, UnreadAnswer, codex_listing
from . import environment, process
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

NAME: Final = "codex"
#: The options of ``codex exec`` a run is started with. Readiness looks for each in its help.
OPTIONS = (
    "--json",
    "--skip-git-repo-check",
    "--ignore-user-config",
    "--ignore-rules",
    "--ephemeral",
    "--strict-config",
    "--model",
    "--config",
    "--disable",
)
#: Settings of every run: no project instructions, no search of the web, nobody to ask,
#: no skills. And what a command of the model is given of the client's environment:
#: the core of it (``PATH``, ``HOME`` and the like), and not the rest, which holds the
#: key of a run paid by key and ``CODEX_HOME`` (seen in the lab with Codex 0.173.0, where
#: a command printed both). The mark of a router's child is given back by name, so that
#: a session a command starts is a child too.
SETTINGS = (
    "project_doc_max_bytes=0",
    'web_search="disabled"',
    'approval_policy="never"',
    "skills.include_instructions=false",
    "skills.bundled.enabled=false",
    'shell_environment_policy.inherit="core"',
    f'shell_environment_policy.set={{{CHILD_ENV}="1"}}',
)
DISABLED = ("hooks", "multi_agent", "goals", "apps", "plugins", "view_image", "memories")
#: The tools a model of a run may be shown, by the names the client gives them: the shell,
#: as a tool of its own or inside code mode (``functions.exec``), what waits on it, a patch,
#: and a question to a user nobody is there to answer. A server's tools are ``mcp__<name>``.
TOOLS = frozenset(
    {
        "exec_command",
        "write_stdin",
        "apply_patch",
        "request_user_input",
        "functions.exec",
        "functions.wait",
        "functions.request_user_input",
    }
)
#: Every run has the shell, as a tool of its own or inside code mode: what the client says a
#: model would be shown names one of these, or it is not an answer of the release.
SHELL = frozenset({"exec_command", "functions.exec"})
#: What a model's entry in the client's catalog may give it beyond its settings, taken out
#: of the catalog of a run: sub-agents (``spawn_agent`` may name another model) and the
#: tools of ``experimental_supported_tools`` (a clock, messages to a user, a search).
CATALOG_GIVES: Final[Mapping[str, object]] = MappingProxyType(
    {"multi_agent_version": None, "experimental_supported_tools": ()}
)
PROFILE = "router"
#: Files of a login's home that would be read into every run of it.
INSTRUCTIONS = ("AGENTS.md", "AGENTS.override.md")
#: The variable a run that is paid by key reads its key from, and the name of its provider entry.
KEY = "AGENT_ROUTER_MODEL_KEY"
OPENAI = "https://api.openai.com/v1"
#: Who serves every model this client runs, by key or by login.
PROVIDER = "openai"
#: What ``codex login status`` says of a ChatGPT login, and of none (0.173.0). A key reads
#: "API key configured" and is no subscription.
SIGNED_IN = "Logged in using ChatGPT"
NOT_SIGNED_IN = "Not logged in"
#: How it begins to say every other way it is signed in: a key, a token, a cloud's own
#: (0.173.0, ``cli/src/login.rs``).
SIGNED_IN_OTHERWISE = ("Logged in using ", "API key configured")
#: The status ``login status`` ends with when it says that nobody is signed in (0.173.0).
SIGNED_OUT = 1
#: The questions to the client's app server that say as whom a login is signed in, and
#: what the server is started with: no server of a login's configuration, nothing sent.
INITIALIZE_ID = 1
ACCOUNT_ID = 2


def _lines(*messages: dict[str, Any]) -> bytes:
    return "".join(json.dumps(one) + "\n" for one in messages).encode()


def greeting(workspace: bool) -> bytes:
    """What the app server is asked first, alone: who it is talking to.

    ``workspace``: the answers are to say the workspace too. Which workspace
    a ChatGPT login works in (``workspaceRouting``) is a field of the
    protocol's experimental part, which a client asks for when it starts
    (``capabilities.experimentalApi``; 0.173.0, ``app-server
    generate-json-schema --experimental``). It is asked for when the binding
    names a workspace, and only then.
    """
    hello: dict[str, Any] = {"clientInfo": {"name": "agent-router", "version": "1"}}
    if workspace:
        hello["capabilities"] = {"experimentalApi": True}
    return _lines({"id": INITIALIZE_ID, "method": "initialize", "params": hello})


#: What the app server is asked once it answered the greeting: that it was heard, and which
#: account the login is.
ACCOUNT_QUESTION = _lines(
    {"method": "initialized"},
    {"id": ACCOUNT_ID, "method": "account/read", "params": {"refreshToken": False}},
)
#: What the answer to the greeting holds (0.173.0, ``InitializeResponse``): text each, and the
#: client's home as an absolute path.
INITIALIZED = ("codexHome", "platformFamily", "platformOs", "userAgent")


def initialized(message: Mapping[str, Any]) -> bool:
    """Whether an answer to the greeting is one: a result in the release's form, no error."""
    result = message.get("result")
    return (
        "error" not in message
        and isinstance(result, dict)
        and all(isinstance(result.get(name), str) and result[name] for name in INITIALIZED)
        and result["codexHome"].startswith("/")
    )


ACCOUNT_SETTINGS = (
    "-c",
    "mcp_servers={}",
    "-c",
    "analytics.enabled=false",
    *(part for feature in DISABLED for part in ("--disable", feature)),
)
#: What the adapter makes in a run's directory, removed when the run is over.
MADE = ("prompt", "nothing", "client", "home", "tmp", "models.json")
#: How long one question to the client may take, and all of a readiness check.
_QUESTION = 30.0
_READY = 600.0
_REROUTED = re.compile(r"^model rerouted: (?P<asked>.+?) -> (?P<got>.+?)(?: \(.*\))?$")

#: What the client's sentences mean, first match first. Read from the client as it was
#: seen to say them; a sentence that matches none is ``internal``.
FAILURES: tuple[tuple[re.Pattern[str], ErrorCode], ...] = (
    (re.compile(r"usage limit|quota|billing", re.IGNORECASE), "quota_exhausted"),
    (
        re.compile(
            r"\b401\b|\b403\b|unauthorized|not logged in|missing environment variable",
            re.IGNORECASE,
        ),
        "auth_failed",
    ),
    (re.compile(r"\b429\b|rate limit", re.IGNORECASE), "rate_limited"),
    (
        re.compile(r"at capacity|overloaded|stream disconnected|\b5\d\d\b", re.IGNORECASE),
        "interrupted",
    ),
)


def _string(text: str) -> str:
    """A TOML basic string."""
    if any(ord(one) < 0x20 or ord(one) == 0x7F for one in text):
        raise ValueError("a setting of a run holds no control character")
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _value(item: object) -> str:
    """A TOML value on one line: what a ``-c key=value`` takes."""
    if isinstance(item, bool):
        return "true" if item else "false"
    if isinstance(item, str):
        return _string(item)
    if isinstance(item, list | tuple):
        return "[" + ", ".join(_value(one) for one in item) + "]"
    if isinstance(item, Mapping):
        return "{" + ", ".join(f"{_string(str(k))}={_value(v)}" for k, v in item.items()) + "}"
    raise ValueError("a setting of a run is text, a list or a table")


def release_directory(program: Path) -> Path:
    """The directory of the client's own files: its sandbox helper is a link into it."""
    real = program.resolve()
    for directory in (real.parent, real.parent.parent):
        if (directory / "codex-package.json").is_file():
            return directory
    return real.parent


def profile(seat: Seat, writable: bool) -> list[str]:
    """The permission profile of a run: what its commands can see and change."""
    rules = {
        ":minimal": "read",
        ":workspace_roots": "write" if writable else "read",
        str(release_directory(seat.program)): "read",
    }
    return [
        "-c",
        f"default_permissions={_string(PROFILE)}",
        "-c",
        f"permissions.{PROFILE}.filesystem={_value(rules)}",
    ]


def named(tools: Projected | None) -> tuple[str, ...]:
    """The names of a run's MCP servers."""
    if tools is None or not tools.expected:
        return ()
    return tuple(tools.document[TABLES[NAME]])


def servers(tools: Projected | None) -> list[str]:
    """The run's MCP servers as settings of the command line. They hold no credential."""
    if tools is None or not tools.expected:
        return ["-c", "mcp_servers={}"]
    found: list[str] = []
    for name, entry in tools.document[TABLES[NAME]].items():
        found += ["-c", f"mcp_servers.{name}={_value(entry)}"]
    return found


def _names(tools: object, prefix: str, into: list[str]) -> None:
    """The tools of a list the client shows a model, a namespace's as ``namespace.tool``."""
    for one in tools if isinstance(tools, list) else ():
        if not isinstance(one, dict):
            continue
        if one.get("type") == "namespace":
            _names(one.get("tools"), f"{one.get('name')}.", into)
        else:
            into.append(f"{prefix}{one.get('name') or one.get('type')}")


class Codex:
    """The adapter. It holds nothing between runs.

    ``api_base`` is for a test against a stand-in: a run that is paid by key
    goes to OpenAI's API and nowhere else, and a subscription login goes
    where the client sends it.
    """

    name = NAME

    def __init__(self, api_base: str | None = None) -> None:
        self._api_base = api_base

    def capabilities(self) -> Capabilities:
        return Capabilities(
            adapter=NAME,
            auth=frozenset({"native_subscription", "api_key"}),
            writes=True,
            actual_model="when_another",
            cost=False,
            credentialed_tools=True,
        )

    # --- what a run is started with --------------------------------------------------------

    def provider(self, seat: Seat) -> list[str]:
        if seat.native:
            return []
        entry = {
            "name": PROFILE,
            "base_url": self._api_base or OPENAI,
            "env_key": KEY,
            "wire_api": "responses",
        }
        return [
            "-c",
            f"model_providers.{PROFILE}={_value(entry)}",
            "-c",
            f"model_provider={_string(PROFILE)}",
        ]

    def settings(
        self, seat: Seat, catalog: Path, *, writable: bool, tools: Projected | None = None
    ) -> list[str]:
        """What a run is configured with on its command line, beside the options of ``exec``."""
        return [
            *(part for setting in SETTINGS for part in ("-c", setting)),
            "-c",
            f"model_catalog_json={_string(str(catalog))}",
            *(part for feature in DISABLED for part in ("--disable", feature)),
            *profile(seat, writable),
            *servers(tools),
            *self.provider(seat),
        ]

    def arguments(self, seat: Seat, task: Task, catalog: Path) -> list[str]:
        """The whole command line of a run. The task is read from standard input (``-``)."""
        return [
            str(seat.program),
            "exec",
            "--json",
            "--skip-git-repo-check",
            "--ignore-user-config",
            "--ignore-rules",
            "--ephemeral",
            "--strict-config",
            "--model",
            seat.entry.model,
            *self.settings(seat, catalog, writable=task.run.workspace.writable, tools=task.tools),
            "-",
        ]

    def own_environment(
        self, seat: Seat, scratch: Path
    ) -> tuple[dict[str, str], dict[str, Secret]]:
        if seat.native:
            assert seat.account is not None and seat.account.home is not None
            return {"CODEX_HOME": seat.account.home}, {}
        assert seat.key is not None
        return {"CODEX_HOME": str(scratch / "client")}, {KEY: seat.key}

    def seat_problems(self, seat: Seat) -> list[str]:
        problems = []
        if seat.entry.runtime_adapter != NAME:
            problems.append(f"model '{seat.entry.id}' is not run by {NAME}")
        if seat.entry.provider != PROVIDER:
            problems.append(
                f"model '{seat.entry.id}' names provider '{seat.entry.provider}': this client "
                "goes to OpenAI's API, and another provider's is another adapter's"
            )
        if not seat.program.is_absolute() or not seat.program.is_file():
            problems.append(f"the client's program is not a file: {seat.program}")
        if seat.native:
            if seat.account is None or seat.account.home is None:
                problems.append(
                    "a subscription login is in a home the account binding names: none is "
                    "named, and no home is guessed"
                )
            elif not Path(seat.account.home).is_dir():
                problems.append(f"the login's home is not a directory: {seat.account.home}")
            else:
                there = [name for name in INSTRUCTIONS if (Path(seat.account.home) / name).exists()]
                if there:
                    problems.append(
                        f"the login's home holds instructions ({', '.join(there)}) that every "
                        "run of it would be given: a child's login has a home of its own"
                    )
            if seat.account is not None and seat.account.identity is None:
                problems.append(
                    "the account binding names no identity: which account the client is "
                    "signed in to is then nobody's to say"
                )
        elif seat.key is None:
            problems.append("a model that is paid by key needs its key resolved")
        elif environment.too_short([seat.key]):
            problems.append(
                f"the key is shorter than {environment.SHORTEST} characters: it could not be "
                "taken out of what the client writes"
            )
        unsupported = environment.unsupported()
        if unsupported is not None:
            problems.append(unsupported)
        return problems

    # --- a run ---------------------------------------------------------------------------------

    def ready(self, seat: Seat, scratch: Path) -> Readiness:
        problems = self.seat_problems(seat)
        if problems:
            return Readiness(NAME, str(seat.program), problems=tuple(problems))
        try:
            directory = environment.private(scratch)
        except environment.NotPrivate as unmade:
            return Readiness(NAME, str(seat.program), problems=(str(unmade),))
        asking = _Questions(self, seat, directory, directory / "work", Deadline(_READY))
        version = ""
        # What the questions made is removed when they are all known to have ended, and only then.
        with environment.clearing(directory, (*MADE, "work"), lambda: asking.all_ended):
            try:
                version = self._checked(asking, seat, problems)
            except OSError as failed:
                problems.append(f"the files of a question to the client: {failed.strerror}")
        notes = []
        if seat.native and (Path(seat.account.home or "") / "config.toml").exists():  # type: ignore[union-attr]
            notes.append(
                "the login's home has a config.toml: a run does not read it, and a run that "
                "is given tools by credential is refused when it names MCP servers"
            )
        return Readiness(
            NAME,
            str(seat.program),
            version=version or None,
            problems=tuple(problems),
            notes=tuple(notes),
        )

    def _checked(self, asking: _Questions, seat: Seat, problems: list[str]) -> str:
        """Ask the client what a readiness check asks; its version. Problems go to ``problems``."""
        (asking.directory / "client").mkdir(mode=0o700, exist_ok=True)
        asking.workdir.mkdir(mode=0o700, exist_ok=True)
        ended, said = asking.ask(["--version"])
        if not answered(ended):
            why = ended.unstarted or how_it_ended(ended)
            problems.insert(0, f"the client does not start: {why}")
            return ""
        version = said.strip().split()[-1] if said.strip() else ""
        ended, help_text = asking.ask(["exec", "--help"])
        lacking = [
            option
            for option in OPTIONS
            if not re.search(rf"(?<![\w-]){re.escape(option)}(?![\w-])", help_text)
        ]
        if not answered(ended):
            problems.append(
                f"the client's help ended with {how_it_ended(ended)}: what this version can do "
                "is not known"
            )
        elif lacking:
            problems.append(
                f"this version of the client ({version}) does not have "
                f"{', '.join(lacking)}: a run is not started without what keeps it apart"
            )
        if seat.native:
            refused = asking.signed_in()
            if refused is not None:
                problems.append(refused.message)
        for writable in (False, True):
            unseen = asking.sandbox(writable)
            if unseen is not None:
                problems.append(unseen.message)
                break
        catalog = asking.catalog()
        if not isinstance(catalog, Path):
            problems.append(catalog.message)
        else:
            for writable in (False, True):
                more = asking.shown(catalog, writable=writable)
                if more is not None:
                    problems.append(more.message)
                    break
        if not asking.all_ended:
            problems.append("a question to the client left something of it running")
        return version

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
        wrong = mismatch(seat, task, NAME)
        if wrong is not None:
            raise ValueError(wrong)
        problems = self.seat_problems(seat)
        if problems:
            return not_started(task, began, error("runtime_missing", "; ".join(problems)))
        stopped = deadline.stop()
        if stopped is not None:
            return not_started(task, began, stopped)
        if not task.workdir.is_dir():
            return not_started(
                task, began, error("internal", "the run's working directory is not a directory")
            )
        try:
            directory = environment.private(task.scratch)
        except environment.NotPrivate as unmade:
            return not_started(task, began, error("internal", f"the run's directory: {unmade}"))
        asking = _Questions(self, seat, directory, task.workdir, deadline)
        # Whatever way this returns or raises from here: what it made in the run's directory
        # is removed once all it started has ended, and left while that is not known.
        with environment.clearing(directory, MADE, lambda: asking.all_ended):
            return self._execute(seat, task, asking, began, progress, cancel)

    def _execute(
        self,
        seat: Seat,
        task: Task,
        asking: _Questions,
        began: datetime,
        progress: Callable[[Progress], None] | None,
        cancel: threading.Event | None,
    ) -> Outcome:
        try:
            (asking.directory / "client").mkdir(mode=0o700, exist_ok=True)
            prepared = self._prepared(seat, task, asking)
        except OSError as failed:
            prepared = error("internal", f"the run's files: {failed.strerror}")
        if isinstance(prepared, NormalizedError):
            return not_started(task, began, prepared, asking.all_ended)
        catalog, secrets, said = prepared
        own, key = self.own_environment(seat, asking.directory)
        scrub = environment.Scrub([*key.values(), *secrets.values()])
        reading = _Reading(scrub, progress)
        ended = process.run(
            self.arguments(seat, task, catalog),
            environment=environment.child(asking.directory, own, {**key, **secrets}),
            directory=task.workdir,
            said=said,
            limits=process.Limits(seconds=asking.deadline.left()),
            line=reading.line,
            cancel=cancel,
        )
        asking.saw(ended)
        failure = ended_error(ended) or reading.failure(ended, scrub)
        requested = task.run.model.requested_model
        # The client names a model only when it was another: a run that was answered and
        # names none was answered by the one that was asked for, as far as the client says.
        actual = reading.rerouted or (requested if reading.completed else None)
        run = finished(
            task,
            began=began,
            ended=datetime.now(UTC),
            failure=failure,
            actual_model=actual,
            usage=reading.usage(seat),
            all_ended=ended.all_ended,
        )
        succeeded = run.state == "succeeded"
        return Outcome(
            run=run,
            # Only of a run that succeeded: a model nobody authorized answered no question.
            answer=reading.answer if succeeded else None,
            changed=tuple(reading.changed) if succeeded else (),
            attempted=tuple(reading.attempted),
            transcript=tuple(reading.transcript.lines),
            all_ended=ended.all_ended,
        )

    def _prepared(
        self, seat: Seat, task: Task, asking: _Questions
    ) -> tuple[Path, dict[str, Secret], Path] | NormalizedError:
        """What a run is started with (its catalog, its tools' credentials, its prompt), or why
        it is not started.

        Each question is the run's: its time and its caller's word, and an answer only from
        one that ended well. The credentials of the run's tools come last, if at all, and
        the task is written only when nothing is left to ask.
        """
        writable = task.run.workspace.writable
        refused = asking.signed_in() if seat.native else None
        if refused is None:
            refused = asking.sandbox(writable)
        if refused is not None:
            return refused
        catalog = asking.catalog()
        if isinstance(catalog, NormalizedError):
            return catalog
        refused = asking.shown(catalog, writable=writable, tools=task.tools)
        if refused is not None:
            return refused
        secrets = asking.released(catalog, writable=writable, tools=task.tools)
        if isinstance(secrets, NormalizedError):
            return secrets
        if environment.too_short(secrets.values()):
            return error(
                "policy_denied",
                f"a credential of the run's tools is shorter than {environment.SHORTEST} "
                "characters: it could not be taken out of what the client writes",
            )
        stopped = asking.deadline.stop()
        if stopped is not None:
            return stopped
        return catalog, secrets, environment.written(asking.directory / "prompt", task.prompt)


class _Exchange:
    """The app server's answers to the questions which account a login is, as they come.

    The questions are asked one after the other: the greeting alone, and the
    account only once the greeting was answered in the release's form. Each
    answer is to a question that was asked and not answered yet, by its
    number; a notice or a question of the server's own (a message with a
    ``method``) answers nothing and is let be. Anything else (a line that is
    not a message, an answer to no question, a second answer, an answer that
    holds both a result and an error or neither) ends the exchange: what the
    server says then is not known to answer what was asked.
    """

    def __init__(self) -> None:
        self.asked = {INITIALIZE_ID}
        self.answers: dict[int, dict[str, Any]] = {}
        #: Why the exchange was ended before it was over, if it was.
        self.broken: str | None = None

    def heard(self, raw: bytes, holding: process.Held) -> None:
        if self.broken is not None:
            return
        try:
            message = json.loads(raw)
        except (ValueError, RecursionError):
            message = None
        if isinstance(message, dict) and "method" in message:
            return
        number = message.get("id") if isinstance(message, dict) else None
        if not isinstance(message, dict):
            self.broken = "a line that is no message"
        elif not isinstance(number, int) or isinstance(number, bool) or number not in self.asked:
            self.broken = "an answer to no question it was asked"
        elif number in self.answers:
            self.broken = "a second answer to one question"
        elif ("result" in message) == ("error" in message):
            self.broken = "an answer that is neither a result nor an error"
        if self.broken is not None:
            holding.end()
            return
        assert isinstance(message, dict) and isinstance(number, int)
        self.answers[number] = message
        if number == INITIALIZE_ID and initialized(message):
            self.asked.add(ACCOUNT_ID)
            holding.give(ACCOUNT_QUESTION)
        else:
            # The greeting refused, or the account answered: nothing more is asked.
            holding.end()

    def refusal(self, admitted: AccountIdentity) -> NormalizedError | None:
        """Why the answers do not establish the login as the account the binding admits."""
        if self.broken is not None:
            return error(
                "runtime_missing",
                f"the client's app server answered with {self.broken}: which account the "
                "login is is not known",
            )
        hello = self.answers.get(INITIALIZE_ID)
        if hello is None or not initialized(hello):
            return error("runtime_missing", "the client's app server did not answer the greeting")
        answer = self.answers.get(ACCOUNT_ID)
        result = answer.get("result") if answer is not None else None
        if answer is None or not isinstance(result, dict):
            said_error = answer.get("error") if answer is not None else None
            why = said_error.get("message") if isinstance(said_error, dict) else None
            return error(
                "runtime_missing",
                "the client did not say which account the login is"
                + (f" ({str(why)[:120]})" if why else ""),
            )
        account = result.get("account")
        kind = account.get("type") if isinstance(account, dict) else None
        if not isinstance(result.get("requiresOpenaiAuth"), bool) or not isinstance(kind, str):
            return error("runtime_missing", "the client did not say which account the login is")
        if kind != "chatgpt":
            return error(
                "policy_denied",
                "the client is signed in in the login's home otherwise than by the "
                "subscription the model names",
            )
        assert isinstance(account, dict)
        email = account.get("email")
        if not isinstance(email, str) or not email:
            return error("runtime_missing", "the client did not say as whom the login is signed in")
        if not admitted.admits(email):
            return error(
                "policy_denied",
                "the client is signed in as another account than the binding admits",
            )
        if admitted.organization is not None:
            routing = result.get("workspaceRouting")
            said_workspace = routing.get("chatgptAccountId") if isinstance(routing, dict) else None
            if not isinstance(said_workspace, str) or not said_workspace:
                return error(
                    "runtime_missing",
                    "the client did not say which workspace the login works in",
                )
            if said_workspace != admitted.organization:
                return error(
                    "policy_denied",
                    "the client is signed in in another workspace than the binding admits",
                )
        return None


class _Questions:
    """What a client is asked before a run, without asking a model.

    Every question is held to the dispatch's deadline and its caller's word
    (``Deadline``), each one for ``_QUESTION`` seconds at most. An answer is
    taken only from a question that ended by itself with status 0 and left
    nothing of the client running, and in a form the release was seen to
    give; anything else is no answer and the run is not started.
    ``all_ended`` is whether every question left nothing running.
    """

    def __init__(
        self, codex: Codex, seat: Seat, directory: Path, workdir: Path, deadline: Deadline
    ) -> None:
        self._codex, self._seat = codex, seat
        self.directory, self.workdir = directory, workdir
        self.deadline = deadline
        self.all_ended = True

    def saw(self, ended: process.Ended) -> None:
        """A process of the invocation ended: whether all of it did counts for all of them."""
        self.all_ended &= ended.all_ended

    def ask(
        self,
        given: list[str],
        more: Mapping[str, str] | None = None,
        *,
        bare: bool = False,
        output: int = 1 << 20,
        held: Callable[[bytes, process.Held], None] | None = None,
        first: bytes = b"",
    ) -> tuple[process.Ended, str]:
        """Run the client with ``given``; what it wrote to its standard output.

        ``bare``: in a home of the run's own, empty but for what the client
        writes there, so that no configuration of a login is read. ``held``:
        the client is given ``first`` on an input that stays open, and
        ``held`` is told each line it writes, with that input: to ask the
        next question, or to end it.
        """
        own, _ = self._codex.own_environment(self._seat, self.directory)
        if bare:
            own = {**own, "CODEX_HOME": str(self.directory / "client")}
        lines: list[bytes] = []
        holding = process.Held(first) if held is not None else None

        def line(raw: bytes) -> None:
            lines.append(raw)
            if held is not None and holding is not None:
                held(raw, holding)

        ended = process.run(
            [str(self._seat.program), *given],
            environment=environment.child(self.directory, {**own, **(more or {})}),
            directory=self.workdir,
            said=holding if holding is not None else _nothing(self.directory),
            limits=process.Limits(
                seconds=self.deadline.most(_QUESTION), output_bytes=output, line_bytes=output
            ),
            line=line,
            cancel=self.deadline.cancel,
        )
        self.saw(ended)
        return ended, b"\n".join(lines).decode("utf-8", "replace")

    def _unanswered(self, ended: process.Ended, what: str) -> NormalizedError | None:
        """Why a question gave no answer, if it gave none: the run's, or the client's."""
        if self.deadline.stop() is not None and ended.how in ("timeout", "cancelled"):
            return self.deadline.stop()
        if not ended.all_ended:
            return error("runtime_missing", f"{what} left something of the client running")
        stopped = ended_error(ended)
        if stopped is not None:
            return error("runtime_missing", f"{what}: {stopped.message}")
        if ended.exit != 0:
            return error("runtime_missing", f"{what} ended with {how_it_ended(ended)}")
        return None

    def _asked_first(self) -> NormalizedError | None:
        return self.deadline.stop()

    def signed_in(self) -> NormalizedError | None:
        """Whether the login is the account its binding admits, signed in by ChatGPT.

        Two questions in the login's home: how it is signed in (``codex login
        status``: a ChatGPT login, not a key), and as whom (the client's own
        app server, ``account/read``: an account of type ``chatgpt`` with the
        admitted address and, if the binding names one, workspace). The app
        server asks the service for the workspace, so this needs the network
        a run needs anyway. ``None``: it is.
        """
        seat = self._seat
        assert seat.account is not None and seat.account.identity is not None
        admitted = seat.account.identity
        stopped = self._asked_first()
        if stopped is not None:
            return stopped
        ended, said = self.ask(["login", "status"])
        words = {line.strip() for line in (said + "\n" + ended.error_output).splitlines()}
        if (
            NOT_SIGNED_IN in words
            and ended.how == "exited"
            and ended.exit == SIGNED_OUT
            and ended.all_ended
        ):
            # Said, and ended with the status the client ends that answer with: an answer too.
            return error("auth_failed", "the client is not signed in in the login's home")
        unanswered = self._unanswered(ended, "the question how the login is signed in")
        if unanswered is not None:
            return unanswered
        if SIGNED_IN not in words:
            if any(word.startswith(SIGNED_IN_OTHERWISE) for word in words):
                return error(
                    "policy_denied",
                    "the client is signed in in the login's home otherwise than by the "
                    "subscription the model names",
                )
            return error("runtime_missing", "the client did not say how the login is signed in")
        stopped = self._asked_first()
        if stopped is not None:
            return stopped
        exchange = _Exchange()
        ended, _ = self.ask(
            ["app-server", *ACCOUNT_SETTINGS],
            held=exchange.heard,
            first=greeting(admitted.organization is not None),
        )
        unanswered = self._unanswered(ended, "the question which account the login is")
        if unanswered is not None:
            return unanswered
        return exchange.refusal(admitted)

    def sandbox(self, writable: bool) -> NormalizedError | None:
        """Run one command under the run's own profile. ``None``: it saw what it may and no more.

        Asked before every run: a sandbox that does not start is not an error
        of a run (the model is told its command failed), so nothing a run
        prints would show it. The command finds the working directory itself
        (its device and inode, as this process sees them) and can list it;
        it finds neither a file beside the run nor the login file. Nothing is
        written in the working directory, which may be a snapshot nobody may
        change.
        """
        stopped = self._asked_first()
        if stopped is not None:
            return stopped
        word = random.token_hex(8)
        outside = self.directory / f"outside-{word}"
        own, _ = self._codex.own_environment(self._seat, self.directory)
        login = Path(own["CODEX_HOME"]) / "auth.json"
        try:
            seen = self.workdir.stat()
        except OSError as failed:
            return error("internal", f"the run's working directory: {failed.strerror}")
        workdir = _shell(self.workdir)
        script = (
            f'test "$(stat -c %d:%i -- {workdir})" = {seen.st_dev}:{seen.st_ino} || exit 3; '
            f"ls -A -- {workdir} >/dev/null || exit 6; "
            f"test -e {_shell(outside)} && exit 4; "
            f"test -e {_shell(login)} && exit 5; "
            f"echo seen-{word}"
        )
        try:
            environment.written(outside, word)
            ended, said = self.ask(
                ["sandbox", *profile(self._seat, writable), "--", "/bin/sh", "-c", script]
            )
        finally:
            # Kept while something the question started may still be there to look for it.
            if self.all_ended:
                outside.unlink(missing_ok=True)
        unanswered = self._unanswered(ended, "a command under the run's permission profile")
        if unanswered is not None and unanswered.code in ("timeout", "cancelled"):
            return unanswered
        if unanswered is None and f"seen-{word}" in said.split():
            return None
        # The client's own last words, unless something of it was left running: that first.
        tail = (ended.error_output.strip().splitlines() or [""])[-1]
        why = tail or (unanswered.message if unanswered is not None else "it printed nothing")
        if not ended.all_ended and unanswered is not None:
            why = unanswered.message
        return error(
            "runtime_missing",
            "a command under the run's permission profile did not see what it may and "
            f"nothing more (the client's sandbox: {why[:200]})",
        )

    def catalog(self) -> Path | NormalizedError:
        """The catalog of models of a run: the client's own, with nothing the model's entry
        would give beyond the run's settings. A path, or why there is none."""
        stopped = self._asked_first()
        if stopped is not None:
            return stopped
        ended, said = self.ask(["debug", "models", "--bundled"], bare=True, output=16 << 20)
        unanswered = self._unanswered(ended, "the client's catalog of models")
        if unanswered is not None:
            return unanswered
        try:
            found = json.loads(said)
            models = found.get("models") if isinstance(found, dict) else None
            if not isinstance(models, list):
                raise ValueError
            for entry in models:
                if isinstance(entry, dict) and entry.get("slug") == self._seat.entry.model:
                    entry.update(CATALOG_GIVES)
        except (ValueError, RecursionError):
            return error("runtime_missing", "the client did not give its catalog of models")
        return environment.written(self.directory / "models.json", json.dumps(found))

    def shown(
        self, catalog: Path, *, writable: bool, tools: Projected | None = None
    ) -> NormalizedError | None:
        """Whether the model of a run would be shown the run's tools and no others.

        Asked of the client with the run's own settings, in a home of the run's own (a
        run reads no configuration of the login's either), and with values for the
        servers' variables that open nothing. ``None``: it would. An answer that names
        no tools, or not the shell every run has, is not an answer of the release.
        """
        stopped = self._asked_first()
        if stopped is not None:
            return stopped
        seat = self._seat
        given = ["debug", "prompt-input", "-c", f"model={_string(seat.entry.model)}"]
        given += self._codex.settings(seat, catalog, writable=writable, tools=tools)
        blanks = tools.placeholders() if tools is not None and tools.expected else {}
        ended, said = self.ask(given, blanks, bare=True, output=16 << 20)
        unanswered = self._unanswered(ended, "the question what a run's model would be shown")
        if unanswered is not None:
            return unanswered
        try:
            items = json.loads(said)
            # Items with parts, as the release writes them: anything else is no answer, and
            # what it may hold (instructions among them) is not known.
            if not isinstance(items, list) or not all(
                isinstance(item, dict)
                and isinstance(item.get("content", []), list)
                and all(isinstance(part, dict) for part in item.get("content", []))
                for item in items
            ):
                raise ValueError
        except (ValueError, RecursionError):
            items = None
        listed = [
            one
            for one in items or ()
            if one.get("type") == "additional_tools" and isinstance(one.get("tools"), list)
        ]
        names: list[str] = []
        for item in listed:
            _names(item.get("tools"), "", names)
        if not listed or not SHELL & set(names):
            return error(
                "runtime_missing", "the client did not say which tools a run's model would be shown"
            )
        instructed = False
        for item in items or ():
            for part in item.get("content", []):
                text = part.get("text")
                instructed |= isinstance(text, str) and "<multi_agent" in text
        own = tuple(f"mcp__{name}__" for name in named(tools))
        beyond = sorted(
            {name for name in names if name not in TOOLS and not (own and name.startswith(own))}
        )
        if instructed:
            beyond.append("instructions for sub-agents")
        if beyond:
            return error(
                "policy_denied",
                "the client would show the run's model more than the run's tools: "
                + ", ".join(beyond)[:300],
            )
        return None

    def released(
        self, catalog: Path, *, writable: bool, tools: Projected | None
    ) -> dict[str, Secret] | NormalizedError:
        """The credentials of the run's tools, once the client said it runs those servers only.

        Asked as ``shown`` is, with the run's settings in a home of the run's
        own: with the user's configuration ignored (``--ignore-user-config``),
        a run is configured by the machine's own layers, the working directory
        and its settings, which is what these questions see. Every question has
        to end well; an answer that does not is no answer, and nothing is
        released.
        """
        if tools is None or not tools.expected:
            # A file without a server hands nothing on, so it holds nothing.
            return {}
        stopped = self._asked_first()
        if stopped is not None:
            return stopped
        given = self._codex.settings(self._seat, catalog, writable=writable, tools=tools)
        blanks = tools.placeholders()
        ended, listed = self.ask(["mcp", "list", "--json", *given], blanks, bare=True)
        unanswered = self._unanswered(ended, "the question how the client runs its MCP servers")
        if unanswered is not None:
            return unanswered
        try:
            listing = json.loads(listed)
            got = {}
            for one in listing if isinstance(listing, list) else ():
                name = one.get("name") if isinstance(one, dict) else None
                if isinstance(name, str):
                    stopped = self._asked_first()
                    if stopped is not None:
                        return stopped
                    ended, said = self.ask(
                        ["mcp", "get", name, "--json", *given], blanks, bare=True
                    )
                    unanswered = self._unanswered(ended, f"the question how it runs '{name}'")
                    if unanswered is not None:
                        return unanswered
                    got[name] = json.loads(said)
            return tools.release(codex_listing(listing, got))
        except UnreadAnswer:
            # Not a configuration that is refused: an answer that was not read at all.
            return error(
                "runtime_missing", "the client did not say how it would run its MCP servers"
            )
        except ProjectionError as refused:
            return error("policy_denied", str(refused))
        except (ValueError, RecursionError, TypeError, AttributeError, KeyError):
            return error(
                "runtime_missing", "the client did not say how it would run its MCP servers"
            )


def _nothing(directory: Path) -> Path:
    """An empty file, for a question to the client that is given no input."""
    nothing = directory / "nothing"
    if not nothing.exists():
        environment.written(nothing, "")
    return nothing


def _shell(path: Path) -> str:
    return shlex.quote(str(path))


class _Reading:
    """What a run's events say, taken in as they come."""

    def __init__(
        self, scrub: environment.Scrub, progress: Callable[[Progress], None] | None
    ) -> None:
        self._scrub, self._progress = scrub, progress
        self.answer: str | None = None
        self.rerouted: str | None = None
        self.completed = False
        #: What the client said when it gave the turn up.
        self.failed: str | None = None
        #: The last thing it called an error. Not a failure: it says so of every attempt
        #: it makes again ("Reconnecting... 1/5"), and of a model it has no data of.
        self.complained: str | None = None
        self.changed: list[str] = []
        #: Every file the client said it set out to change, whatever became of it.
        self.attempted: list[str] = []
        self.transcript = Transcript()
        #: Lines that are not an event: a stream that has them is damaged.
        self.unread = 0
        #: Events after the turn's end. None of them is taken in.
        self.disordered = 0
        self._usage: Mapping[str, Any] | None = None

    def _say(self, kind: Any, text: str) -> None:
        if self._progress is not None:
            self._progress(Progress(kind, text[:500]))

    def line(self, raw: bytes) -> None:
        # Decoded first and cleaned as decoded: whatever a line spells, nothing read from it
        # holds a secret of the run.
        text, event = self._scrub.read(raw)
        self.transcript.add(text)
        if not text.strip():
            return
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            # An event says what it is, or it is not one: a stream that has it is damaged.
            self.unread += 1
            return
        if self.completed or self.failed is not None:
            # The turn ended: what comes after it changes nothing of what is handed on.
            self.disordered += 1
            return
        kind = event["type"]
        if kind == "thread.started":
            self._say("started", NAME)
        elif kind in ("item.started", "item.completed"):
            self._item(event.get("item"), done=kind == "item.completed")
        elif kind == "turn.completed":
            usage = event.get("usage")
            if not isinstance(usage, dict | None):
                self.unread += 1
                return
            self.completed = True
            self._usage = usage
            self._say("usage", "the client reported its end")
        elif kind == "turn.failed":
            said = event.get("error")
            message = said.get("message") if isinstance(said, dict) else None
            if not isinstance(message, str | None):
                self.unread += 1
            self.failed = message if isinstance(message, str) else None
            self.failed = self.failed or self.complained or "the turn failed"
        elif kind == "error":
            message = event.get("message")
            if not isinstance(message, str | None):
                self.unread += 1
                return
            self.complained = message or "an error"

    def _item(self, item: object, done: bool) -> None:
        if not isinstance(item, dict) or not isinstance(item.get("type"), str):
            self.unread += 1
            return
        kind = item["type"]
        if kind == "agent_message" and done:
            if not isinstance(item.get("text"), str):
                self.unread += 1
                return
            self.answer = item["text"]
            self._say("message", item["text"])
        elif kind == "error" and done:
            message = item.get("message")
            if not isinstance(message, str):
                self.unread += 1
                return
            found = _REROUTED.match(message)
            if found is not None:
                rerouted = model_name(found.group("got"))
                if rerouted is None:
                    self.unread += 1
                    return
                self.rerouted = rerouted
        elif kind == "command_execution" and not done:
            self._say("tool", str(item.get("command") or "a command"))
        elif kind == "file_change":
            changes, status = item.get("changes"), item.get("status")
            if (
                not isinstance(changes, list)
                or not isinstance(status, str | None)
                or not all(
                    isinstance(change, dict) and isinstance(change.get("path"), str)
                    for change in changes
                )
            ):
                self.unread += 1
                return
            # A change is made when the client says its patch was applied, and only then.
            applied = done and status == "completed"
            for change in changes:
                path = change["path"]
                if path not in self.attempted:
                    self.attempted.append(path)
                if applied and path not in self.changed:
                    self.changed.append(path)
        elif kind == "mcp_tool_call" and not done:
            self._say("tool", f"{item.get('server')}/{item.get('tool')}")

    def failure(self, ended: process.Ended, scrub: environment.Scrub) -> NormalizedError | None:
        """What the run's own end says of it. It succeeded by a completed turn, in a stream of
        events only, and a client that then ended by itself with status 0."""
        if self.failed is not None:
            return self._named(self.failed)
        if self.unread:
            return error(
                "malformed_output",
                f"the client wrote {self.unread} lines that are not well-formed events",
            )
        if self.disordered:
            return error(
                "malformed_output",
                f"the client wrote {self.disordered} events after the turn's end",
            )
        if self.completed and ended.exit == 0:
            return None
        if self.complained is not None and not self.completed:
            # It gave up without saying that it did: its last complaint is why.
            return self._named(self.complained)
        if ended.exit == 0:
            return error("malformed_output", "the client ended without saying how the run ended")
        tail = scrub.diagnostic((ended.error_output.strip().splitlines() or [""])[-1])
        said = f" ({tail})" if tail else ""
        return error("internal", f"the client ended with {how_it_ended(ended)}{said}")

    @staticmethod
    def _named(words: str) -> NormalizedError:
        for pattern, code in FAILURES:
            if pattern.search(words):
                return error(code, words)
        return error("internal", words)

    def usage(self, seat: Seat) -> Usage | None:
        said = self._usage
        if said is None:
            return None
        return usage(
            seat,
            input_tokens=said.get("input_tokens"),
            cached_input_tokens=said.get("cached_input_tokens"),
            output_tokens=said.get("output_tokens"),
        )
