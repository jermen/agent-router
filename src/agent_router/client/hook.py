"""The program a client runs for every prompt a person submits (``UserPromptSubmit``).

It is the whole of explicit activation on the client's side, and it is a
program and not an instruction, so the same prompt always gets the same answer
(ADR 0011):

* an ordinary prompt is answered with nothing: no output, no router call, and
  no import beyond this module;
* a prompt that starts with the convention and asks for nothing that can be
  routed is stopped, and the person is told how the command is used;
* a prompt that asks for routing is handed to the router (``routing``). When
  the router accepts it the session is told the run and what to do with it.
  When it refuses, cannot be reached or anything else goes wrong, the prompt
  is stopped with the blocker. From the moment a prompt matched, nothing lets
  it through as an ordinary prompt: the task is never done another way.

What the client sends on standard input is the event as it documents it. Only
a prompt submitted in the main session is looked at. An event of a sub-agent
is never matched, whatever its text says. Both clients mark one with
``agent_id``; ``agent_type`` alone is the main session under an agent the
person chose (``claude --agent``), and its prompts are a person's. Neither is
any prompt matched in a session the router itself started (``CHILD_ENV`` set
to anything but the empty string), so a prompt written for a child cannot
start a run.

The phrase stands at the beginning of the prompt's first line. Spaces and tabs
before it do not count; a line break does, so a prompt whose first line is
empty is an ordinary prompt.

Run as ``agent-router-hook --client claude-code|codex`` with, optionally,
``--prefix <word>`` for each prefix of the installation's convention (default
``autoroute``), ``--command <name>`` for the bundle's command, whose native
spelling in the client (``/name`` in Claude Code, ``$name`` in Codex) stands
for the first prefix, ``--bundle-version <version>``, ``--config-dir <dir>`` and
``--routed tell|stop``.

A client lets a hook add to a prompt or stop it, and nothing else: the prompt
cannot be rewritten or taken away from the session's model. So a routed prompt
still reaches that model, with a block that says the router has the task and
the session is to follow the run (``--routed tell``, the default). That the
model then leaves the task alone is an instruction, and the run does not
depend on it. An installation that wants more than an instruction stops the
routed prompt as well (``--routed stop``): the person is shown the run, the
session's model never sees the task, and the run is followed by asking.

The hook answers within its own deadline (``deadline.DEADLINE``), counted from
the moment the prompt was recognized and covering everything after it. The
installed entry gives it three times that. A hook the client had to give up on
would let the prompt through, unless the entry says otherwise (Claude Code:
``onFailure``).

What the hook proves is that the client reported this text as a submitted
prompt. It does not prove that a person typed it: the client decides what it
reports (clients.md, "Limits"), and a program that runs as the same user can
start this hook, or the command line, itself. The router authorizes the
account. See ADR 0011, "What activation proves".
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Sequence
from typing import Any

#: How each client spells a command of its own. A person who types the
#: bundle's command that way asked for the same thing as with the bare prefix.
SIGILS = {"claude-code": "/", "codex": "$"}
_OPTIONS = ("--client", "--prefix", "--command", "--bundle-version", "--config-dir", "--routed")
#: Set by the router in the environment of every agent it starts. A session
#: that has it is a child of a run: its prompts are never commands, and the
#: MCP front end offers it no tools. The router's lineage limits decide
#: (ADR 0003); this keeps routing out of a child's reach before it asks.
CHILD_ENV = "AGENT_ROUTER_CHILD"


class Options:
    """What the installed hook entry says about its installation."""

    def __init__(self, arguments: Sequence[str]) -> None:
        self.client = ""
        self.prefixes: list[str] = []
        self.command = ""
        self.bundle_version: str | None = None
        self.config_dir: str | None = None
        self.routed = ""
        if len(arguments) % 2:
            raise ValueError("every option takes a value")
        for name, value in zip(arguments[::2], arguments[1::2], strict=True):
            if name not in _OPTIONS or not value:
                raise ValueError(f"unknown or empty option {name}")
            if name == "--prefix":
                self.prefixes.append(value)
            elif getattr(self, name[2:].replace("-", "_")):
                raise ValueError(f"{name} is given once")
            else:
                setattr(self, name[2:].replace("-", "_"), value)
        if self.client not in SIGILS:
            raise ValueError("--client is claude-code or codex")
        self.routed = self.routed or "tell"
        if self.routed not in ("tell", "stop"):
            raise ValueError("--routed is tell or stop")
        self.prefixes = self.prefixes or ["autoroute"]
        self.command = self.command or self.prefixes[0]
        if len(self.command.split()) != 1 or any(not prefix.split() for prefix in self.prefixes):
            raise ValueError("a prefix is one or more words and a command is one")

    @property
    def native(self) -> str:
        """The bundle's command as this client spells its own commands."""
        return SIGILS[self.client] + self.command

    def first_words(self) -> set[str]:
        """Every first word a prompt that asks for routing can begin with, folded."""
        return {prefix.split()[0].casefold() for prefix in self.prefixes} | {self.native.casefold()}


def stop(reason: str) -> str:
    """The answer that stops a prompt and shows the person why. The same for both clients."""
    return json.dumps({"decision": "block", "reason": reason})


#: What a person is told about a request that may have been sent and was not answered.
UNKNOWN = (
    "Do not type the task again: a new prompt is a new request and could start the task a "
    "second time. Ask with the key of this request instead. That answers with the run the "
    "router has for it, or hands the task over once:"
)


def asking(command: str | None) -> str:
    """How to find out about a request without making a second one of it."""
    if command is not None:
        return f"{UNKNOWN}\n  {command}"
    return (
        "Do not type the task again: a new prompt is a new request and could start the task a "
        "second time. No command can be given for this one, because the client named no "
        "working directory."
    )


def sent_nothing(why: str, command: str | None) -> str:
    """What a person is told when this run of the hook sent nothing and cannot speak for another.

    A prompt can reach the hook more than once. A run that could not look
    for the note of an earlier one does not know what that one did, and a
    run that held the note and was stopped does not know what a run does
    that waited for it: that one sends as soon as it has the note. So such
    a run does not say that the prompt started no run, and it does not send
    the person back to the keyboard: the command with the key of this prompt
    finds the run another asking started, or starts the one.
    """
    return (
        f"agent-router: not routed by this run of the hook (internal). {why}\n"
        "This run sent nothing to the router, and the task was not started another way. "
        "Whether another run of the hook for this same prompt sent it, or sends it after "
        f"this one, is not known to this one.\n{asking(command)}"
    )


def _unloaded(found: Any, event: dict[str, Any], options: Options) -> str:
    """What is said when the router's code could not be loaded: made of the event alone."""
    command = None
    try:
        from . import again

        command = again.for_event(found, event, options.client, options.config_dir)
    except Exception:  # whatever it is, the person is still told what is known
        command = None
    return sent_nothing("The hook could not load the router's code in time.", command)


def tell(context: str) -> str:
    """The answer that lets a prompt through with something for the session to read."""
    return json.dumps(
        {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": context}}
    )


def run(
    arguments: Sequence[str], event: bytes, tasks: Any = None, *, deadline: float | None = None
) -> tuple[int, str, str]:
    """Answer one event. Returns the exit status, standard output and standard error.

    ``tasks`` is the router to hand a request to (``interface.Tasks``); without
    one the supervisor of this installation is asked. ``deadline`` is the time
    a prompt that asked for routing is given (``deadline.DEADLINE``).
    """
    try:
        options = Options(arguments)
    except ValueError as error:
        # The installed entry is wrong. Nothing can be matched with it, and the
        # client shows this as a failed hook: it does not go unnoticed.
        return 1, "", f"agent-router hook: {error}\n"
    try:
        document = json.loads(event)
    except ValueError:
        return 1, "", "agent-router hook: the event is not JSON\n"
    if not isinstance(document, dict) or document.get("hook_event_name") != "UserPromptSubmit":
        return 0, "", ""
    if document.get("agent_id") not in (None, "") or os.environ.get(CHILD_ENV):
        return 0, "", ""
    prompt = document.get("prompt")
    if not isinstance(prompt, str):
        return 0, "", ""
    # The first line, from its first character that is not a space or a tab.
    prompt = prompt.lstrip(" \t")
    words = prompt.split(None, 1)
    if (
        not words
        or not prompt.startswith(words[0])
        or (words[0].casefold() not in options.first_words())
    ):
        # The ordinary prompt: decided on its first word, with nothing loaded.
        return 0, "", ""

    from .activation import Activation, Convention, match, usage

    try:
        convention = Convention.of(*dict.fromkeys(options.prefixes))
    except ValueError as error:
        # The prompt began as the command does and the installed prefixes are
        # not usable: it is stopped, not passed on.
        return 0, stop(f"agent-router: not routed. The installed hook is wrong: {error}."), ""
    if words[0].casefold() == options.native.casefold():
        # The client's own spelling of the command stands for the first prefix.
        prompt = options.prefixes[0] + prompt[len(words[0]) :]
    found = match(prompt, convention)
    if found is None:
        return 0, "", ""
    if not isinstance(found, Activation):
        return 0, stop(usage(found, convention)), ""
    # From here on the prompt asked for routing. Whatever happens, the hook's
    # own time running out included, it is either routed or stopped, and what
    # the person is told is what is known at that moment.
    from .deadline import DEADLINE, within

    handoff = None
    try:
        with within(DEADLINE if deadline is None else deadline) as left:
            from . import routing

            handoff = routing.Handoff(found, document, options, tasks)
            return 0, handoff.answer(left), ""
    except BaseException:
        if handoff is not None:
            return 0, handoff.outcome(), ""
        return 0, stop(_unloaded(found, document, options)), ""


def main() -> int:
    status, output, problem = run(sys.argv[1:], sys.stdin.buffer.read())
    if output:
        sys.stdout.write(output + "\n")
    if problem:
        sys.stderr.write(problem)
    return status


if __name__ == "__main__":
    sys.exit(main())
