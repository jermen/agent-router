"""The command line of the router's front end (``agent-router mcp serve``), said once.

Whether a front end offers ``task_submit`` is decided by one option of its
command line. Two things read that command line: the front end itself, and
whoever checks an entry that starts it (a gateway's stack, a client's MCP
entry). Both read it here, so the check cannot take a command line for
another one than the program does.

No option is taken by a part of its name. An abbreviation that a parser
completes by itself is a second spelling of an option, and a check that looks
for the option does not find it.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, NoReturn

#: The name the front end's program has, however it is reached.
PROGRAM = "agent-router"
WORDS = ("mcp", "serve")
SUBMIT = "--submit"


class Parser(argparse.ArgumentParser):
    """A parser that takes every option by its whole name. Its subparsers are of its kind."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs["allow_abbrev"] = False
        super().__init__(*args, **kwargs)


class _Unread(Exception):
    pass


class _Reader(Parser):
    def error(self, message: str) -> NoReturn:
        raise _Unread(message)

    def exit(self, status: int = 0, message: str | None = None) -> NoReturn:
        raise _Unread(message or "")


def options(parser: argparse.ArgumentParser, directory: str) -> None:
    """The options of ``mcp serve``. ``directory`` is the help text of ``--dir``."""
    parser.add_argument("--dir", help=directory)
    parser.add_argument(
        SUBMIT,
        action="store_true",
        help="also offer task_submit: for a client without the activation hook, where "
        "starting a run is then left to the model's reading of the command",
    )


@dataclass(frozen=True)
class Served:
    """What a front end started with a command line serves."""

    config_dir: str | None
    submit: bool


def direct(words: Sequence[str]) -> bool:
    """Whether a command runs the front end's own program, whatever it tells it to do.

    Such a command is read by the program and by nothing before it. Only one
    form of it serves: the program, ``mcp serve`` and options the front end
    takes (``read``). Any other (another command of the program, a word cut
    short, ``--help``) ends without serving anything.
    """
    return bool(words) and words[0].rsplit("/", 1)[-1] == PROGRAM


def starts(words: Sequence[str]) -> bool:
    """Whether a command starts the front end directly: the program, then ``mcp serve``."""
    return len(words) >= 3 and words[0].rsplit("/", 1)[-1] == PROGRAM and tuple(words[1:3]) == WORDS


def read(words: Sequence[str]) -> Served | None:
    """What the front end makes of a command, by its own reading of it.

    ``None``: the command does not run the front end's program itself (it
    goes through another program, whose reading of the words is its own), or
    it does and serves nothing: the program is told something else than
    ``mcp serve``, or the front end refuses its options (``direct`` tells the
    two apart).
    """
    if not starts(words):
        return None
    reader = _Reader(prog=PROGRAM, add_help=False)
    options(reader, "")
    try:
        found = reader.parse_args(list(words[3:]))
    except _Unread:
        return None
    return Served(config_dir=found.dir, submit=bool(found.submit))
