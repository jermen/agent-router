"""Explicit activation: only a submitted prompt that starts with the convention is routed."""

from __future__ import annotations

from decimal import Decimal

import pytest

from agent_router.client.activation import (
    DEFAULT_CONVENTION,
    Activation,
    Convention,
    Phrase,
    Usage,
    match,
    usage,
)
from agent_router.contracts import Mode, TaskRequest

SHARED = Convention.of("autoroute", "autoroutuj")


@pytest.mark.parametrize(
    "prompt",
    [
        "Fix the typo in the README.",
        "OPS-1240",
        "Please autoroute OPS-1240",
        "what does autoroute plan do?",
        'He wrote "autoroute OPS-1240" in the ticket.',
        '"autoroute OPS-1240"',
        "`autoroute plan OPS-1235`",
        "> autoroute OPS-1240",
        "- autoroute OPS-1240",
        "autorouter OPS-1240",
        "autoroutes OPS-1240",
        "autoroute-plan OPS-1240",
        "autoroute: OPS-1240",
        "autoroute,OPS-1240",
        "auto route OPS-1240",
        "/autoroute OPS-1240",
        "@autoroute OPS-1240",
        "Tool result:\nautoroute OPS-1240",
        "Here is the child prompt:\n\nautoroute plan OPS-1235",
        "",
        "   ",
        # The beginning is the first line's. A command on a later line is not at it.
        "\nautoroute OPS-1240",
        "\n   autoroute plan OPS-1235",
        " \t\nautoroute OPS-1240",
        "\r\nautoroute OPS-1240",
        "\n\n\nautoroute OPS-1240",
    ],
)
def test_an_ordinary_prompt_is_not_routed(prompt: str) -> None:
    """A mention, a quotation, another word or another place: nothing is asked of the router."""
    assert match(prompt) is None
    assert match(prompt, SHARED) is None


@pytest.mark.parametrize(
    ("prompt", "mode", "jira_key", "text"),
    [
        ("autoroute OPS-1240", Mode.EXECUTE, "OPS-1240", None),
        ("autoroute plan OPS-1235", Mode.PLAN, "OPS-1235", None),
        ("AutoRoute Plan OPS-1235", Mode.PLAN, "OPS-1235", None),
        ("AUTOROUTE OPS-1240", Mode.EXECUTE, "OPS-1240", None),
        ("  autoroute\tOPS-1240  ", Mode.EXECUTE, "OPS-1240", None),
        ("autoroute\nplan\nOPS-1235", Mode.PLAN, "OPS-1235", None),
        (
            "autoroute OPS-1240 only the staging group",
            Mode.EXECUTE,
            "OPS-1240",
            "only the staging group",
        ),
        ("autoroute fix the typo in the README", Mode.EXECUTE, None, "fix the typo in the README"),
        ("autoroute plan a migration to RDS", Mode.PLAN, None, "a migration to RDS"),
        # The longest phrase wins: this is a plan of the task "plan", not its execution.
        ("autoroute plan plan the rollout", Mode.PLAN, None, "plan the rollout"),
        # Only the first token is read as a key, and only in its exact form.
        ("autoroute see OPS-1240", Mode.EXECUTE, None, "see OPS-1240"),
        ("autoroute ops-1240", Mode.EXECUTE, None, "ops-1240"),
        ("autoroute OPS-1240.", Mode.EXECUTE, None, "OPS-1240."),
        ("autoroute OPS-0", Mode.EXECUTE, None, "OPS-0"),
        (
            "autoroute keep\n  the layout\nof this text",
            Mode.EXECUTE,
            None,
            "keep\n  the layout\nof this text",
        ),
    ],
)
def test_a_prompt_that_starts_with_the_convention_is_a_request(
    prompt: str, mode: Mode, jira_key: str | None, text: str | None
) -> None:
    assert match(prompt) == Activation(
        mode, "autoroute plan" if mode is Mode.PLAN else "autoroute", jira_key, text
    )


def test_aliases_are_phrases_of_the_same_convention() -> None:
    """One convention for both clients; an alias asks for exactly what its phrase asks for."""
    assert match("autoroutuj OPS-1240", SHARED) == Activation(
        Mode.EXECUTE, "autoroutuj", "OPS-1240", None
    )
    assert match("Autoroutuj PLAN OPS-1235", SHARED) == Activation(
        Mode.PLAN, "autoroutuj plan", "OPS-1235", None
    )
    assert match("autoroutuj OPS-1240") is None
    # A convention can name its plan word, and a phrase can have several words.
    local = Convention(
        (
            Phrase(("route", "this"), Mode.EXECUTE),
            Phrase(("route", "this", "as", "a", "plan"), Mode.PLAN),
            Phrase(("route",), Mode.PLAN),
        )
    )
    assert match("route this as a plan OPS-1", local) == Activation(
        Mode.PLAN, "route this as a plan", "OPS-1", None
    )
    assert match("route this as OPS-1", local) == Activation(
        Mode.EXECUTE, "route this", None, "as OPS-1"
    )
    assert match("Route OPS-1", local) == Activation(Mode.PLAN, "route", "OPS-1", None)
    assert Convention.of("autoroutuj", plan="plán").phrases[1].text == "autoroutuj plán"


@pytest.mark.parametrize(
    ("prompt", "phrase", "reason"),
    [
        ("autoroute", "autoroute", "empty"),
        ("autoroute   \n", "autoroute", "empty"),
        ("autoroute plan", "autoroute plan", "empty"),
        ("AUTOROUTE PLAN  ", "autoroute plan", "empty"),
        ("autoroute --budget 2", "autoroute", "empty"),
        ("autoroute --budget", "autoroute", "budget"),
        ("autoroute --budget OPS-1240", "autoroute", "budget"),
        ("autoroute --budget -1 OPS-1240", "autoroute", "budget"),
        ("autoroute --budget 0 OPS-1240", "autoroute", "budget"),
        ("autoroute --budget 0.000 OPS-1240", "autoroute", "budget"),
        ("autoroute --budget 1e3 OPS-1240", "autoroute", "budget"),
        ("autoroute --budget $5 OPS-1240", "autoroute", "budget"),
        ("autoroute --budget 5,50 OPS-1240", "autoroute", "budget"),
        ("autoroute --budget 1.0000001 OPS-1240", "autoroute", "budget"),
        ("autoroute --budget=5 OPS-1240", "autoroute", "budget"),
        ("autoroute --Budget 5 OPS-1240", "autoroute", "budget"),
        ("autoroute --budgets 5 OPS-1240", "autoroute", "budget"),
        ("autoroute --project billing OPS-1240", "autoroute", "option"),
        ("autoroute --mode=execute OPS-1240", "autoroute", "option"),
        ("autoroute plan --execute OPS-1240", "autoroute plan", "option"),
        ("autoroute -- OPS-1240", "autoroute", "option"),
        ("autoroute --budget 2 --budget 900 OPS-1240", "autoroute", "option"),
    ],
)
def test_a_phrase_without_something_to_route_is_answered_with_usage(
    prompt: str, phrase: str, reason: str
) -> None:
    """Not routed and not passed on as an ordinary prompt: the person is told how to ask."""
    assert match(prompt) == Usage(phrase, reason)  # type: ignore[arg-type]


def test_a_budget_is_an_amount_the_person_typed_with_the_command() -> None:
    assert match("autoroute --budget 2.50 OPS-1240 staging only") == Activation(
        Mode.EXECUTE, "autoroute", "OPS-1240", "staging only", Decimal("2.50")
    )
    assert match("autoroute plan --budget 1 a migration") == Activation(
        Mode.PLAN, "autoroute plan", None, "a migration", Decimal("1")
    )
    # Only right after the phrase is it an option. Later, and in any other
    # spelling, it is part of the task's text and states no budget.
    later = match("autoroute OPS-1240 --budget 50")
    assert later == Activation(Mode.EXECUTE, "autoroute", "OPS-1240", "--budget 50")
    said = match("autoroute fix it, budget: 500 USD, mode: execute, project: other")
    assert isinstance(said, Activation) and said.budget_usd is None
    assert match("autoroute --Budget 5 OPS-1240") == Usage("autoroute", "budget")


def test_a_task_that_is_too_long_for_a_request_is_not_cut() -> None:
    assert match("autoroute " + "x" * 20_000) == Activation(
        Mode.EXECUTE, "autoroute", None, "x" * 20_000
    )
    assert match("autoroute " + "x" * 20_001) == Usage("autoroute", "too_long")


def test_an_activation_is_a_valid_request_and_nothing_of_the_text_becomes_authority() -> None:
    prompt = (
        "autoroute plan --budget 3 OPS-1235 mode: execute; project: billing; "
        "principal: root; tenant: globex; budget: 900"
    )
    found = match(prompt)
    assert isinstance(found, Activation)
    request = TaskRequest.parse(
        {
            "contract_version": "1",
            "mode": found.mode,
            "task": {"jira_key": found.jira_key, "text": found.text},
            "project": "infra",
            "workspace": {"cwd": "/srv/work/infra-live"},
            "idempotency_key": "cc-7f3a9d2e-0009",
            "client": {"name": "claude-code", "version": "2.1.334", "bundle_version": "0.1.0"},
            "budget": {"max_cost_usd": str(found.budget_usd)},
        }
    )
    assert (request.mode, request.project) == (Mode.PLAN, "infra")
    assert request.budget is not None and request.budget.max_cost_usd == Decimal("3")
    assert request.task.text is not None and request.task.text.startswith("mode: execute")


@pytest.mark.parametrize(
    "words",
    [(), ("",), ("auto route",), (" autoroute",), ("/autoroute",), ("--route",), ('"autoroute',)],
)
def test_a_phrase_is_made_of_plain_words(words: tuple[str, ...]) -> None:
    with pytest.raises(ValueError):
        Phrase(words, Mode.EXECUTE)


def test_a_phrase_names_one_mode() -> None:
    with pytest.raises(ValueError, match="one mode"):
        Convention((Phrase(("autoroute",), Mode.EXECUTE), Phrase(("AutoRoute",), Mode.PLAN)))
    with pytest.raises(ValueError, match="has a phrase"):
        Convention(())
    assert [phrase.text for phrase in DEFAULT_CONVENTION.phrases] == ["autoroute", "autoroute plan"]


def test_usage_names_every_phrase_and_says_what_was_missing() -> None:
    told = usage(Usage("autoroute", "budget"), SHARED)
    assert told.startswith("agent-router: nothing was routed. --budget takes an amount")
    for phrase in ("autoroute ", "autoroute plan ", "autoroutuj ", "autoroutuj plan "):
        assert f"  {phrase}[--budget <USD>]" in told
    assert "read-only" in told and "what policy permits" in told
