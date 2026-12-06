"""What can be said of a prompt from its event alone: its key, and the command that asks again.

Standard library only. The hook says these also when the rest of the router
could not be loaded in its time, because a person who is told "ask again with
this key" starts nothing twice, and one who is told nothing types the task
again.
"""

from __future__ import annotations

import hashlib
import os
import secrets
import shlex
from typing import Any

from ..basics import canonical_usd, installed_directory, is_canonical_path
from .activation import Activation


def key_for(client: str, event: dict[str, Any]) -> str:
    """The idempotency key of one submitted prompt.

    It is made from what the client says about the prompt: the session, the
    prompt's own id and the text. The hook run twice for one prompt therefore
    asks for one run.

    The text is part of it because a client's id is not always of one input.
    Codex names the turn, and a turn takes more input while it runs (steering):
    two different commands in one turn are two tasks and get two keys. The same
    text twice under one id is one prompt delivered twice, and one run.

    A client version that names no prompt gets a key of its own every time. A
    repeated hook is then a second run, which is the side to err on for a
    person who typed the command twice.
    """
    session = event.get("session_id")
    prompt = event.get("prompt_id", event.get("turn_id"))
    text = event.get("prompt")
    if (
        isinstance(session, str)
        and session
        and isinstance(prompt, str)
        and prompt
        and isinstance(text, str)
    ):
        said = hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()
        digest = hashlib.sha256("\x00".join((client, session, prompt, said)).encode()).hexdigest()
        return f"prompt-{digest[:48]}"
    return f"once-{secrets.token_hex(24)}"


def workdir(given: object) -> str | None:
    """The working directory a client named, as a request carries it. ``None``: it named none."""
    cwd = os.path.normpath(given) if isinstance(given, str) and os.path.isabs(given) else None
    return cwd if cwd is not None and is_canonical_path(cwd) else None


def typed(plan: bool, budget: object, jira_key: str | None, text: str | None) -> str:
    """A request as the command a person types for it, in the common convention."""
    words = ["autoroute plan" if plan else "autoroute"]
    if budget is not None:
        words += ["--budget", str(budget)]
    words += [part for part in (jira_key, text) if part]
    return " ".join(words)


def typed_as(found: Activation) -> str:
    """The command for a prompt, made of what the matcher found in it.

    Word for word what a request made of the same prompt is typed as: an
    amount is spelled the one way a request spells it.
    """
    budget = canonical_usd(found.budget_usd) if found.budget_usd is not None else None
    return typed(found.mode == "plan", budget, found.jira_key, found.text)


def command_line(installation: str | os.PathLike[str], *words: str) -> str:
    """A command line of the task interface for one installation, ready to paste.

    The installation is named by its absolute directory, so the command means
    the same one in a shell whose environment selects another.
    """
    named = ["--dir", os.path.abspath(installation)]
    return shlex.join(["agent-router", "task", *words[:1], *named, *words[1:]])


def replay(
    command: str,
    key: str,
    cwd: str,
    installation: str | os.PathLike[str],
    router: str | None,
    client: str = "cli",
) -> str:
    """The command that asks for a request again, with its key: the same run, or the one start.

    It names the installation and, when one is known, the router the request
    was sent to. A supervisor with another store at that place is then not
    asked: it would not know the key, and would start the task anew. It names
    the client the request came from, whose models the run prefers when the
    command is what first reaches a router (ADR 0021).
    """
    meant = ["--router", router] if router else []
    named = ["--client", client] if client != "cli" else []
    return command_line(
        installation, "submit", *meant, *named, "--key", key, "--cwd", cwd, "--", command
    )


def for_event(
    found: Activation,
    event: dict[str, Any],
    client: str,
    config_dir: str | None,
    *,
    key: str | None = None,
    installation: str | os.PathLike[str] | None = None,
    router: str | None = None,
) -> str | None:
    """The command for a prompt whose request this run did not make. ``None``: none can be given.

    ``installation`` and ``router`` are where an earlier run sent it, when
    that is known. Otherwise it is the installation this run would ask.
    """
    cwd = workdir(event.get("cwd"))
    if cwd is None:
        return None
    return replay(
        typed_as(found),
        key or key_for(client, event),
        cwd,
        installation or os.path.abspath(installed_directory(config_dir)),
        router,
        client,
    )
