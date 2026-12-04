"""Explicit activation: whether a submitted prompt asks for routing.

The answer is a function of the prompt's text and the installed convention and
of nothing else. No model reads the prompt to give it, so the same text always
gets the same answer, and an ordinary prompt costs no router, classifier or
model call at all.

The convention is a list of phrases, each with the mode it asks for:

    autoroute <task>         classify and carry out what policy permits
    autoroute plan <task>    read-only: classify, decompose, propose

A phrase matches only at the beginning of the prompt, without regard to case,
and ends at a token boundary. The beginning is the first character of the
first line that is not a space or a tab: a prompt whose first line is empty
has its command on a later line, and that is not a match. The longest matching
phrase wins, so ``autoroute plan`` is never read as the task "plan". A phrase
inside a sentence, in a quotation, after a slash or anywhere but the start is
not a match: text that mentions the convention does not activate it.

What follows the phrase is the task: optionally ``--budget <USD>``, then a Jira
key, free text, or both. A first word that starts with ``--`` is an option, and
``--budget`` in exactly that spelling is the only one: anything else there is
answered with usage and is never guessed into a task or dropped. Nothing else
of the prompt has a meaning here. In particular the task's text cannot name a
mode, a project, a principal or a budget: those come from the phrase, the typed
option and the installation.

Matching is not authorization. It only keeps ordinary prompts away from the
router. Whether the caller may have what the request asks for is decided by the
router, from the identity it was given by the transport (ADR 0003).

This module imports nothing of the router and nothing outside the standard
library. It runs in the hook of every prompt a person submits (``hook``), and
an ordinary prompt must not pay for the contracts it will never use.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

#: The two modes a phrase can ask for, as ``contracts.base.Mode`` spells them.
Mode = Literal["plan", "execute"]

#: The first token of a task that is a Jira key (``contracts.base.JiraKey``).
_JIRA_KEY = re.compile(r"[A-Z][A-Z0-9]{1,15}-[1-9][0-9]{0,8}\Z")
#: An amount as a person types it: digits, at most six decimals, no sign, no exponent.
_AMOUNT = re.compile(r"[0-9]{1,6}(\.[0-9]{1,6})?\Z")
_BUDGET = "--budget"
#: The longest task text a request carries (``contracts.base.LongText``).
MAX_TEXT = 20_000


@dataclass(frozen=True)
class Phrase:
    """Words at the beginning of a prompt, and the mode they ask for."""

    words: tuple[str, ...]
    mode: Mode

    def __post_init__(self) -> None:
        if not self.words or any(not word or word != word.strip() for word in self.words):
            raise ValueError("a phrase is one or more words")
        if any(len(word.split()) != 1 for word in self.words):
            raise ValueError("a word of a phrase contains no white space")
        if any(word.startswith(("/", "-", '"', "'", "`")) for word in self.words):
            # A slash is the client's own command syntax, a dash is an option,
            # and a quotation mark would make a quoted example a match.
            raise ValueError("a phrase starts with a letter or a digit")

    @property
    def text(self) -> str:
        return " ".join(self.words)


@dataclass(frozen=True)
class Convention:
    """The phrases an installation activates routing by. Shared by every client."""

    phrases: tuple[Phrase, ...]

    def __post_init__(self) -> None:
        keys = [tuple(word.casefold() for word in phrase.words) for phrase in self.phrases]
        if not keys:
            raise ValueError("a convention has a phrase")
        if len(set(keys)) != len(keys):
            raise ValueError("a phrase names one mode")

    @classmethod
    def of(cls, *prefixes: str, plan: str = "plan") -> Convention:
        """The common convention for some prefixes: ``<prefix>`` and ``<prefix> <plan>``."""
        phrases: list[Phrase] = []
        for prefix in prefixes:
            words = tuple(prefix.split())
            phrases.append(Phrase(words, "execute"))
            phrases.append(Phrase((*words, plan), "plan"))
        return cls(tuple(phrases))


#: ``autoroute <task>`` and ``autoroute plan <task>``.
DEFAULT_CONVENTION = Convention.of("autoroute")


@dataclass(frozen=True)
class Activation:
    """A prompt that asks for routing, as the request it becomes."""

    mode: Mode
    #: The phrase that matched, as the convention spells it.
    phrase: str
    jira_key: str | None
    text: str | None
    #: An amount the person typed with the command, and only that (ADR 0005).
    budget_usd: Decimal | None = None


@dataclass(frozen=True)
class Usage:
    """A prompt that starts with a phrase and asks for nothing that can be routed.

    The client answers with how the command is used. It does not guess a task
    and it does not go on as if the phrase had not been there.
    """

    phrase: str
    reason: Literal["empty", "budget", "option", "too_long"]


def _tokens(text: str) -> list[tuple[str, int]]:
    """The white-space separated tokens of a text, each with where it ends."""
    return [(found.group(), found.end()) for found in re.finditer(r"\S+", text)]


def match(prompt: str, convention: Convention = DEFAULT_CONVENTION) -> Activation | Usage | None:
    """What a submitted prompt asks of the router. ``None``: nothing, it is an ordinary prompt.

    ``prompt`` is the text exactly as the client reports it was submitted. Text
    a tool returned, a file's content or a prompt written for a child agent is
    never passed here: only the client's hook for submitted prompts calls this.
    """
    prompt = prompt.lstrip(" \t")
    tokens = _tokens(prompt)
    if not tokens or not prompt.startswith(tokens[0][0]):
        # The first line is empty: whatever follows is not at the beginning.
        return None
    found: Phrase | None = None
    for phrase in sorted(convention.phrases, key=lambda phrase: -len(phrase.words)):
        size = len(phrase.words)
        given = [token.casefold() for token, _ in tokens[:size]]
        if given == [word.casefold() for word in phrase.words]:
            found = phrase
            break
    if found is None:
        return None
    rest = prompt[tokens[len(found.words) - 1][1] :]
    budget: Decimal | None = None
    arguments = _tokens(rest)
    if arguments and arguments[0][0].startswith("--"):
        option = arguments[0][0]
        if not option.casefold().startswith(_BUDGET):
            return Usage(found.text, "option")
        if option != _BUDGET or len(arguments) < 2 or not _AMOUNT.match(arguments[1][0]):
            return Usage(found.text, "budget")
        budget = Decimal(arguments[1][0])
        if budget <= 0:
            return Usage(found.text, "budget")
        rest = rest[arguments[1][1] :]
        arguments = _tokens(rest)
        if arguments and arguments[0][0].startswith("--"):
            # One option, stated once. A second amount is not picked between.
            return Usage(found.text, "option")
    if not arguments:
        return Usage(found.text, "empty")
    jira_key: str | None = None
    if _JIRA_KEY.match(arguments[0][0]):
        jira_key = arguments[0][0]
        rest = rest[arguments[0][1] :]
    text = rest.strip() or None
    if text is not None and len(text) > MAX_TEXT:
        return Usage(found.text, "too_long")
    return Activation(found.mode, found.text, jira_key, text, budget)


_REASONS = {
    "empty": "the command needs a task: a Jira key, a description, or both",
    "budget": "--budget takes an amount in USD right after it, such as --budget 2.50",
    "option": "the only option is --budget <USD>, once, right after the command",
    "too_long": f"the task is longer than {MAX_TEXT} characters",
}


def usage(found: Usage, convention: Convention = DEFAULT_CONVENTION) -> str:
    """How the command is used, for a person who started a prompt with it and asked nothing."""
    lines = [f"agent-router: nothing was routed. {_REASONS[found.reason]}.", "", "Usage:"]
    for phrase in convention.phrases:
        what = (
            "read-only: classify, decompose, propose"
            if phrase.mode == "plan"
            else ("classify and carry out what policy permits")
        )
        lines.append(f"  {phrase.text} [--budget <USD>] <JIRA-KEY | task> [more text]   {what}")
    return "\n".join(lines)
