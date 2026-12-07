"""The router beside a GridCTL gateway: the fragments, the checks of a stack file, the commands."""

from __future__ import annotations

import contextlib
import copy
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from mcp_servers import Fake, gateway, http
from test_broker import JIRA, OPENVIKING, REPO_READ, REPO_WRITE, ZABBIX, said
from test_config import (
    BINDINGS_FILE,
    TRUSTED_POLICY_FILE,
    Installation,
    _install,
    vault_program,
    vault_seen,
)
from test_tools import IN_FORCE, POLICY, RULES

from agent_router import cli, serving
from agent_router.client import install as entries
from agent_router.config.credentials import GIVEN_AWAY
from agent_router.tools import gateway as stacks

CANARY = "tok-5f1c-do-not-print"


def test_the_installed_gateway_is_judged_by_what_it_says_of_itself() -> None:
    assert stacks.version("gridctl v1.0.0-rc.3-9-gc1af8634\n\n  commit: c1af8634") == (1, 0, 0, 3)
    assert stacks.version("gridctl v1.2.0") == (1, 2, 0, None)
    assert stacks.version("gridctl dev") is None and stacks.version("") is None
    for release, good in (
        ((1, 0, 0, 3), True),
        ((1, 0, 0, 4), True),
        ((1, 0, 0, None), True),
        ((1, 1, 0, 1), True),
        ((2, 0, 0, None), True),
        ((1, 0, 0, 2), False),
        ((0, 9, 9, None), False),
    ):
        assert stacks.supported(release) is good, release
    assert stacks.installed("gridctl v1.0.0-rc.3-9-gc1af8634").ok
    old = stacks.installed("gridctl v1.0.0-rc.2")
    assert not old.ok and "v1.0.0-rc.2, older than v1.0.0-rc.3" in old.problems[0]
    # A build that names no release was not found to be anything: that is not a yes.
    unknown = stacks.installed("gridctl dev")
    assert not unknown.ok and unknown.notes == ()
    assert "names no release" in unknown.problems[0]
    assert "Nothing about it is verified" in unknown.problems[0]


PINNED = "gridctl v1.0.0-rc.3-9-gc1af8634\n\n  commit: c1af8634"

#: A stack's own requirement, and whether the pinned build meets it. The rows are what
#: that build's ``validate`` said, and ``test_gridctl_live`` asks it again, row by row.
REQUIREMENTS: tuple[tuple[str, bool], ...] = (
    (">=1.0.0-rc.3", True),
    # A build after a tag stands after every numbered candidate and before the release.
    (">=1.0.0-rc.4", True),
    (">=1.0.0-rc.30", True),
    (">1.0.0-rc.3", True),
    ("<1.0.0-rc.4", False),
    ("=1.0.0-rc.3", False),
    ("1.0.0-rc.3", False),
    ("v1.0.0-rc.3", False),
    ("!=1.0.0-rc.3", True),
    (">=1.0.0", False),
    (">=99.0.0", False),
    (">=1.0.0-0", True),
    (">=1.0.0-rc.a", False),
    (">=1.0.0-rc.3-10-gaaaaaaa", True),
    (">=1.0.0-rc.3-9-gc1af8634", True),
    ("<=1.0.0-rc.3-9-gc1af8634", True),
    (">= 1.0.0-rc.3", True),
    (">=v1.0.0-rc.3", True),
    (">=1.0.0-rc.3, <2.0.0", True),
    (">=1.0.0-rc.3 <2.0.0", True),
    (">=99.0.0 || >=1.0.0-rc.1", True),
    (">=99.0.0 || <0.1.0", False),
    (">=1.0.0-rc.3, >=99.0.0", False),
)

#: About two thousand ways to write a requirement, and what the pinned build's ``validate``
#: made of each (``ok``, ``unmet``, ``syntax``). Recorded from the program, which
#: ``test_gridctl_live`` asks again.
RECORDED = json.loads((Path(__file__).parent / "data" / "gridctl-requires.json").read_text())


def test_a_stacks_own_requirement_is_held_against_the_installed_gateway() -> None:
    """As GridCTL itself decides it."""
    build = stacks.running(PINNED)
    assert build == "1.0.0-rc.3-9-gc1af8634"
    assert stacks.running("gridctl v1.2.0") == "1.2.0" and stacks.running("gridctl dev") is None
    for constraint, held in REQUIREMENTS:
        assert stacks.satisfied(constraint, build) is held, constraint
    # The reference's own examples.
    assert stacks.satisfied(">=0.1.0", "1.0.0-rc.2") is True
    assert stacks.satisfied(">=1.0.0", "1.0.0-rc.2") is False
    assert stacks.satisfied(">=1.1.0, <2.0.0", "1.2.0") is True
    assert stacks.satisfied(">=1.1.0", "1.0.0") is False
    # What GridCTL may accept and is not read here is not guessed at.
    for unread in ("^1.0.0-rc.3", "~1.0.0-rc.3", ">=1.0", "1.x", "nonsense", "", ">=1.0.0 ||", "*"):
        assert stacks.satisfied(unread, build) is None, unread
    # What GridCTL refuses is not read as what it nearly says: a comma with nothing on one
    # side, a number in a pre-release with a zero before it, an operator in two pieces.
    for refused in (">=0.1.0,", ",>=0.1.0", ">=0.1.0,,<2.0.0", "<2.0.0-01", ">=1.0.0-rc.03"):
        assert stacks.satisfied(refused, build) is None, refused
    for refused in ("> =0.1.0", "< =2.0.0", "! =2.0.0", ">= =0.1.0", ">=0.1.0<2.0.0"):
        assert stacks.satisfied(refused, build) is None, refused
    # Nor what only looks like one: a blank or a digit that is not ASCII's, and a number
    # that the program cannot hold. Python takes each for what it resembles.
    for refused in (
        "<2.0.0\u00a0>=0.9.0",
        "<2.0.0\u2003>=0.9.0",
        "\u00a0<2.0.0",
        "<2.0.0\u3000",
        "<1\uff12.0.0",
        "<\u0662.0.0",
        "<2.0.0-rc.\uff13",
        "<18446744073709551616.0.0",
        "<2.18446744073709551616.0",
        "<2.0.0-18446744073709551616",
        "<2.0.0-rc.99999999999999999999",
        "\uff1c2.0.0",
        "<2.0.0\uff0c>=0.9.0",
    ):
        assert stacks.satisfied(refused, build) is None, refused
        assert not stacks.installed(PINNED, refused).ok, refused
    # Up to 18 digits a number is read, and the program reads it too (the recorded table).
    assert stacks.satisfied("<999999999999999999.0.0", build) is True
    assert stacks.satisfied(">=0.999999999999999999.0", build) is True
    assert stacks.satisfied("<1000000000000000000.0.0", build) is None
    # What the program says it is, is read the same way.
    assert stacks.running("gridctl v\uff11.0.0") is None
    assert stacks.running("gridctl v1.0.0\u00a0") == "1.0.0"
    assert stacks.version("gridctl v\uff11.2.3") is None
    assert stacks.version("gridctl v1.2.99999999999999999999") is None
    assert not stacks.installed("gridctl v\uff11.0.0-rc.3", ">=1.0.0-rc.3").ok


def test_no_requirement_the_pinned_gateway_refuses_is_read_as_met() -> None:
    """The one rule that counts: a yes here is a stack the program takes."""
    assert RECORDED["gridctl"] == stacks.running(PINNED)
    rows = RECORDED["rows"]
    assert len(rows) > 2500 and {kind for _, kind in rows} == {"ok", "unmet", "syntax"}
    # With what Python reads more widely than the program: other blanks, other digits,
    # and numbers of every length around what the program holds.
    assert sum(not constraint.isascii() for constraint, _ in rows) > 150
    assert sum(bool(re.search(r"[0-9]{19}", constraint)) for constraint, _ in rows) > 60
    read = 0
    for constraint, kind in rows:
        # Nothing but ASCII blanks is no requirement at all, here and for the program.
        stated = bool(constraint.strip(" \t"))
        held = stacks.satisfied(constraint, RECORDED["gridctl"]) if stated else None
        assert held is not True or kind == "ok", constraint
        # And a no is never a stack the program takes: what is not sure is not read at all.
        assert held is not False or kind != "ok", constraint
        # What ``installed`` says of the stack follows from the same reading.
        if stated:
            assert stacks.installed(PINNED, constraint).ok is (held is True), constraint
        else:
            assert kind == "ok" and stacks.installed(PINNED, constraint).ok, constraint
        read += held is not None
    # The ordinary ways to write one are read: this is not a check that refuses everything.
    assert read > 500
    taken = [c for c, kind in rows if kind == "ok" and c.strip()]
    assert sum(stacks.satisfied(c, RECORDED["gridctl"]) is True for c in taken) > 300


def test_a_requirement_that_is_not_text_is_no_requirement() -> None:
    """GridCTL reads the key as text. A number there is refused, or means something else."""
    assert stacks.required({}) == (None, None)
    assert stacks.required({"requires": None}) == (None, None)
    assert stacks.required({"requires": {}}) == (None, None)
    assert stacks.required({"requires": {"gridctl": "  "}}) == (None, None)
    assert stacks.required({"requires": {"gridctl": ">=1.0.0-rc.3"}}) == (">=1.0.0-rc.3", None)
    for value in (1, 1.0, True, [">=1.0.0-rc.3"], {"min": "1"}):
        wanted, wrong = stacks.required({"requires": {"gridctl": value}})
        assert wanted is None and wrong is not None and "is not text" in wrong
        # In a stack it is a problem, and nothing is said to be verified about it.
        found = stacks.inbound(own(requires={"gridctl": value}))
        assert not found.ok and "'requires.gridctl' is not text" in found.problems[0]
        there = stacks.installed(PINNED, value)
        assert not there.ok and "is not verified" in there.problems[0]
    for value in (5, [], "x"):
        wanted, wrong = stacks.required({"requires": value})
        assert wanted is None and wrong is not None and "is not a table" in wrong
        assert not stacks.inbound(own(requires=value)).ok
    met = stacks.installed(PINNED, ">=1.0.0-rc.3")
    assert met.ok and met.notes == (
        "the installed gridctl is v1.0.0-rc.3-9-gc1af8634, which the fragments are written "
        "for, and it meets the stack's own requirement (>=1.0.0-rc.3)",
    )
    # The stack the installed binary refuses is not approved here.
    refused = stacks.installed(PINNED, ">=99.0.0")
    assert not refused.ok and refused.problems == (
        "the stack requires gridctl >=99.0.0, and the one installed here is "
        "v1.0.0-rc.3-9-gc1af8634: it refuses this stack",
    )
    assert not stacks.installed(PINNED, ">=1.0.0").ok
    # A form that is not read is not a yes, and what the file says there is not repeated.
    for unread in ("^1.0.0", f">=1.0.0 {CANARY}", CANARY):
        unknown = stacks.installed(PINNED, unread)
        assert not unknown.ok and "is in a form that is not read here" in unknown.problems[0]
        assert "is not verified" in unknown.problems[0]
        assert CANARY not in "\n".join(unknown.lines())
    # No requirement of its own: only the release is judged.
    for absent in (None, "", "  "):
        assert stacks.installed(PINNED, absent).ok
    assert not stacks.installed("gridctl dev", ">=1.0.0-rc.3").ok
    assert not stacks.installed("gridctl v0.9.0", ">=0.1.0").ok


# --- inbound ------------------------------------------------------------------------------------


def own(**changes: Any) -> dict[str, Any]:
    """A person's own stack with the router in it, as the fragment says."""
    stack: dict[str, Any] = {
        "version": "1",
        "name": "mine",
        "requires": {"gridctl": stacks.REQUIRES},
        "gateway": {"auth": {"type": "bearer", "token": "${GATEWAY_TOKEN}"}},
        "mcp-servers": [
            {"name": "zabbix", "url": "https://zabbix.example.com/mcp"},
            stacks.fragment(),
        ],
    }
    stack.update(changes)
    return stack


def test_the_fragment_puts_the_tools_that_follow_a_run_into_a_persons_own_stack() -> None:
    assert stacks.fragment() == {
        "name": "agent-router",
        "command": ["agent-router", "mcp", "serve"],
        "tools": ["task_status", "task_result", "task_cancel"],
    }
    assert stacks.fragment("/srv/agent-router")["command"][-2:] == ["--dir", "/srv/agent-router"]
    found = stacks.inbound(own())
    assert found.ok and found.notes == ()


def test_a_gateway_that_carries_the_router_is_one_persons_and_behind_a_credential() -> None:
    def changed(**gateway_: Any) -> dict[str, Any]:
        return own(gateway={**own()["gateway"], **gateway_})

    for stack, why in (
        (own(gateway={}), "gateway.auth is missing: every process on this machine"),
        (changed(bind="0.0.0.0"), "gateway.bind is not this machine alone"),
        (changed(insecure_allow_unauthenticated=True), "may answer anybody"),
        (changed(auth={"type": "api_key", "token": "${T}"}), "gateway.auth.type is not 'bearer'"),
        (changed(auth={"type": "bearer", "token": CANARY}), "is not a reference"),
        (
            changed(auth={"type": "bearer", "token": "${T:-" + CANARY + "}"}),
            "is not a reference and only that",
        ),
        (own(extends="base.yaml"), "extends another file, which is not read here"),
        (own(**{"mcp-servers": []}), "has no server named 'agent-router'"),
        (
            own(**{"mcp-servers": [stacks.fragment(), stacks.fragment()]}),
            "starts the router's front end more than once",
        ),
        (
            own(**{"mcp-servers": [{**stacks.fragment(), "name": "tasks"}]}),
            "under another name",
        ),
        (
            own(**{"mcp-servers": [{"name": "agent-router", "url": "http://127.0.0.1:1/mcp"}]}),
            "does not start 'agent-router mcp serve' as a local process",
        ),
        (
            own(**{"mcp-servers": [{**stacks.fragment(), "tools": ["task_status", CANARY]}]}),
            "server 'agent-router' lists 1 tool(s) the router's front end does not have",
        ),
        (
            own(**{"mcp-servers": [{"name": "x"}, {**stacks.fragment(), "name": CANARY}]}),
            "server 2 of 'mcp-servers' starts the router's front end under another name",
        ),
    ):
        found = stacks.inbound(stack)
        assert not found.ok and why in "\n".join(found.problems), why
        # Nothing of the file's values is in what is said, a name included.
        assert CANARY not in "\n".join(found.lines())
    # A front end that also starts tasks is refused until the person says it is meant.
    submitting = {**stacks.fragment(), "command": ["agent-router", "mcp", "serve", "--submit"]}
    found = stacks.inbound(own(**{"mcp-servers": [submitting]}))
    assert not found.ok and found.notes == ()
    assert "offers task_submit (--submit)" in found.problems[0]
    assert "as the account the gateway runs under" in found.problems[0]
    assert found.problems[0].endswith("say --allow-submit for this stack when it is meant")
    meant = stacks.inbound(own(**{"mcp-servers": [submitting]}), allow_submit=True)
    assert meant.ok and "offers task_submit (--submit)" in meant.notes[0]
    # Saying it changes nothing else about what a stack must be.
    assert not stacks.inbound(own(gateway={}), allow_submit=True).ok
    # What stops nothing is said all the same.
    for stack, note in (
        (
            own(
                **{"mcp-servers": [{**stacks.fragment(), "tools": [*stacks.FOLLOW, "task_submit"]}]}
            ),
            "only when it is started with --submit",
        ),
        (own(**{"mcp-servers": [{**stacks.fragment(), "tools": []}]}), "has no 'tools' list"),
        (own(**{"mcp-servers": [{**stacks.fragment(), "enabled": False}]}), "is disabled"),
        (own(**{"mcp-servers": [{**stacks.fragment(), "env": {"HOME": "/x"}}]}), "a HOME there"),
        (own(groups={"readers": {}}), "'groups' narrows what a cooperating client is shown"),
        (own(clients={"claude": {}}), "'clients' narrows"),
        (own(requires={}), "no 'requires: {gridctl: \">=1.0.0-rc.3\"}'"),
        (changed(code_mode="on"), "lists 'search' and 'execute' in place of its tools"),
    ):
        found = stacks.inbound(stack)
        assert found.ok and note in "\n".join(found.notes), note
    # A front end started by its full path under the router's name is the router's.
    by_path = {**stacks.fragment(), "command": ["/opt/venv/bin/agent-router", "mcp", "serve"]}
    assert stacks.inbound(own(**{"mcp-servers": [by_path]})).ok


def test_a_front_ends_command_line_is_read_as_the_front_end_reads_it(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """One grammar for the program and for whoever checks an entry that starts it."""

    def started(*words: str) -> stacks.Found:
        return stacks.inbound(own(**{"mcp-servers": [{**stacks.fragment(), "command": [*words]}]}))

    # No option is taken by a part of its name: not by the program ...
    for words in (
        ["mcp", "serve", "--sub"],
        ["mcp", "serve", "--submi"],
        ["mcp", "serve", "--di", "/x"],
        ["task", "status", "run_" + "1" * 32, "--di", "/x"],
        ["gateway", "check", "--inb", "stack.yaml"],
    ):
        with pytest.raises(SystemExit) as refused:
            cli.build_parser().parse_args(words)
        assert refused.value.code == 2, words
    capsys.readouterr()
    assert cli.build_parser().parse_args(["mcp", "serve", "--submit"]).submit is True
    assert cli.build_parser().parse_args(["mcp", "serve"]).submit is False
    # ... and so not by the check, which reads the words the same way.
    assert serving.read(["agent-router", "mcp", "serve"]) == serving.Served(None, False)
    assert serving.read(["/opt/bin/agent-router", "mcp", "serve", "--dir", "/x", "--submit"]) == (
        serving.Served("/x", True)
    )
    assert serving.read(["agent-router", "mcp", "serve", "--dir=/x"]) == serving.Served("/x", False)
    for unread in (
        ["agent-router", "mcp", "serve", "--sub"],
        ["agent-router", "mcp", "serve", "--dir"],
        ["agent-router", "mcp", "serve", "more"],
        ["agent-router", "mcp"],
        ["env", "agent-router", "mcp", "serve"],
        ["sh", "-c", "agent-router mcp serve --submit"],
        [],
    ):
        assert serving.read(unread) is None, unread
    # A command line the front end refuses starts nothing: that is said, and is a problem.
    for words in (["--sub"], ["--submi"], ["--dir"], ["--no-such-option"], ["more"]):
        found = started("agent-router", "mcp", "serve", *words)
        assert not found.ok and "a command line the front end refuses" in found.problems[0], words
        assert not started("agent-router", "mcp", "serve", *words).notes
    # Every spelling of the option that the front end takes is found.
    for words in (["--submit"], ["--dir", "/x", "--submit"], ["--submit", "--dir=/x"]):
        found = started("agent-router", "mcp", "serve", *words)
        assert not found.ok and "offers task_submit (--submit)" in found.problems[0], words
    # Reached through another program, what the front end is given is that program's to say.
    wrapped = ("env", "LANG=C", "agent-router", "mcp", "serve")
    found = started(*wrapped)
    assert not found.ok and "through another program" in found.problems[0]
    assert "whether the front end offers task_submit is not known" in found.problems[0]
    meant = stacks.inbound(
        own(**{"mcp-servers": [{**stacks.fragment(), "command": [*wrapped]}]}), allow_submit=True
    )
    assert meant.ok and "through another program" in meant.notes[0]
    assert "offers task_submit (--submit)" in started(*wrapped, "--submit").problems[0]
    # The client's own entry is read the same way.
    assert entries.offers_submit({"command": "agent-router", "args": ["mcp", "serve", "--submit"]})
    assert not entries.offers_submit({"command": "agent-router", "args": ["mcp", "serve", "--sub"]})
    # A start the front end refuses offers nothing, whatever words it holds: the client
    # starts the program and the program ends. It is not a program of somebody else's.
    for words in (
        ["--no-such-option", "--submit"],
        ["--submit", "--sub"],
        ["--submit", "more"],
        ["--dir", "--submit"],
        ["--submit", "--dir"],
        ["--dir", "/x", "--submit", "--di", "/y"],
    ):
        for program in ("agent-router", "/opt/bin/agent-router"):
            refused = {"command": program, "args": ["mcp", "serve", *words]}
            assert serving.read([program, "mcp", "serve", *words]) is None
            assert not entries.offers_submit(refused), words
            assert entries.directory(refused) is None, words
            assert "the router's front end refuses this command line" in (
                entries.misstarted(refused) or ""
            )
    # The router's own program told anything else than to serve ends too, whatever words
    # follow: a word of the command cut short, help asked for first, another command.
    for words in (
        ["mcp", "serv", "--submit"],
        ["--help", "mcp", "serve", "--submit"],
        ["--version", "mcp", "serve", "--submit"],
        ["mcp", "--submit"],
        ["contracts", "check", "--submit"],
        ["--submit"],
    ):
        found = started("agent-router", *words)
        said = [one for one in found.problems if "it serves nothing there" in one]
        assert not found.ok and len(said) == 1, words
        assert "with a command line that does not start its front end" in said[0], words
        assert not [one for one in found.problems if "offers task_submit" in one], words
        for program in ("agent-router", "/opt/bin/agent-router"):
            ended = {"command": program, "args": words}
            assert serving.direct([program, *words]) and not serving.starts([program, *words])
            assert serving.read([program, *words]) is None
            assert not entries.offers_submit(ended) and entries.directory(ended) is None, words
            assert "this command line does not start the router's front end" in (
                entries.misstarted(ended) or ""
            )
    alone = {"command": "agent-router"}
    assert entries.misstarted(alone) is not None and not entries.offers_submit(alone)
    # A word that is not written as a text is one the gateway makes a text of its own
    # way and hands on (the pinned one starts the program with "7"), and the front end
    # refuses it. A check that left the word out would judge another command.
    for extra in (7, True, None, 1.5, ["--submit"]):
        for words in (
            ["agent-router", "mcp", "serve", "--submit", extra],
            ["agent-router", "mcp", "serve", extra],
            ["env", "agent-router", "mcp", "serve", "--submit", extra],
        ):
            for allow in (False, True):
                found = stacks.inbound(
                    own(**{"mcp-servers": [{**stacks.fragment(), "command": words}]}),
                    allow_submit=allow,
                )
                said = [one for one in found.problems if "not written as a text" in one]
                assert not found.ok and len(said) == 1, (words, allow)
                # Nothing is said of what such a command offers: it is not known.
                assert not [one for one in (*found.problems, *found.notes) if "offers" in one]
    # The same holds for the list a gateway keeps the server to: an entry that is no
    # text is not the same as no list. The pinned gateway takes 7 for the tool "7",
    # and serves none of the front end's.
    for listed in ([7], [*stacks.FOLLOW, True], [None], "task_status", {"task_status": True}):
        found = stacks.inbound(own(**{"mcp-servers": [{**stacks.fragment(), "tools": listed}]}))
        said = [one for one in found.problems if "'tools' list that is not written" in one]
        assert not found.ok and len(said) == 1, listed
        assert "has no 'tools' list" not in "\n".join(found.notes)
    quoted = ["agent-router", "mcp", "serve", "--submit", "7"]
    refused = stacks.inbound(
        own(**{"mcp-servers": [{**stacks.fragment(), "command": quoted}]}), allow_submit=True
    )
    assert not refused.ok and [one for one in refused.problems if "refuses" in one]
    assert not serving.direct(["env", "agent-router", "mcp", "serve"]) and not serving.direct([])
    # One that it takes is not such a start, and neither is one through another program:
    # what that hands on is its own, and a word that is there is taken for meant.
    for taken in (["--submit"], ["--dir", "/x"], []):
        direct = {"command": "agent-router", "args": ["mcp", "serve", *taken]}
        assert entries.misstarted(direct) is None
    through = {"command": "env", "args": ["agent-router", "mcp", "serve", "--no-such", "--submit"]}
    assert entries.misstarted(through) is None and entries.offers_submit(through)
    assert entries.directory({"command": "env", "args": ["x", "--dir", "/y"]}) == "/y"
    assert entries.misstarted({"command": 7, "args": "mcp serve"}) is None
    assert entries.directory({"command": "agent-router", "args": ["mcp", "serve", "--dir=/x"]}) == (
        "/x"
    )
    assert entries.entry(config_dir="/x", submit=True)["args"] == [
        "mcp",
        "serve",
        "--dir",
        "/x",
        "--submit",
    ]


def test_a_gateways_token_is_a_reference_and_nothing_beside_it() -> None:
    """GridCTL expands more than references: a default or a prefix is a value in the file."""
    for token in ("${GATEWAY_TOKEN}", "$GATEWAY_TOKEN", "${var:GATEWAY}", "${vault:OLD_KEY}"):
        assert stacks.reference(token), token
    assert stacks.reference("${secret:op/vaults/infra/items/gateway}")
    assert stacks.reference("${var}")
    for token in (
        "${T:-" + CANARY + "}",
        "${T:+" + CANARY + "}",
        "Bearer ${T}",
        "${T}" + CANARY,
        "${T}${U}",
        "${var:-" + CANARY + "}",
        "${var:KEY:-" + CANARY + "}",
        "${secret:op/a:-" + CANARY + "}",
        "${secret:op}",
        "${}",
        "${T",
        "$",
        "",
        CANARY,
        7,
        None,
        ["${T}"],
    ):
        assert not stacks.reference(token), token
        found = stacks.inbound(own(gateway={"auth": {"type": "bearer", "token": token}}))
        assert (
            not found.ok
            and "gateway.auth.token is not a reference and only that" in (found.problems[0])
        )
        assert CANARY not in "\n".join(found.lines())


# --- outbound -----------------------------------------------------------------------------------


def test_a_surface_is_built_up_from_what_its_profiles_may_have() -> None:
    reviewer = stacks.skeleton(IN_FORCE, POLICY, ("planner", "reviewer"))
    assert reviewer == {
        "version": "1",
        "name": "autoroute-reviewer",
        "requires": {"gridctl": ">=1.0.0-rc.3"},
        "gateway": {
            "name": "autoroute-reviewer",
            "bind": "127.0.0.1",
            "auth": {"type": "bearer", "token": "${AUTOROUTE_GATEWAY_TOKEN}"},
            "code_mode": "off",
        },
        "mcp-servers": [
            {"name": "grafana", "tools": ["search_dashboards"]},
            {"name": "repo", "tools": ["read_file"]},
            {"name": "zabbix", "tools": ["host_get", "problem_get"]},
        ],
    }
    worker = stacks.skeleton(IN_FORCE, POLICY, ("worker",), token="WORKER_TOKEN")
    assert worker["name"] == "autoroute-worker"
    assert worker["gateway"]["auth"]["token"] == "${WORKER_TOKEN}"
    # No tool that writes: nothing binds one to the worktree of a run (ADR 0012).
    assert worker["mcp-servers"] == [{"name": "repo", "tools": ["read_file"]}]
    # The router's own surface also has what reads by the project's grant.
    router = stacks.skeleton(IN_FORCE, POLICY, ("router",))
    assert router["name"] == "autoroute-context"
    assert {one["name"] for one in router["mcp-servers"]} == {
        "grafana",
        "jira",
        "openviking",
        "repo",
        "zabbix",
    }
    # Shared by a worker and a reviewer it serves what both may have, which is less.
    shared = stacks.skeleton(IN_FORCE, POLICY, ("reviewer", "worker"), name="shared")
    assert shared["name"] == "shared"
    assert shared["mcp-servers"] == [{"name": "repo", "tools": ["read_file"]}]
    # Nowhere a write to what others see, a deploy or the router's own tools.
    for stack in (reviewer, worker, router, shared):
        text = yaml.safe_dump(stack)
        assert not {"apply", "addCommentToJiraIssue", "agent-router"} & set(text.split())
    # As a file it says what is left to do, and reads back as what it was.
    text = stacks.rendered(reviewer, ("planner", "reviewer"))
    assert (
        text.startswith("# The surface of: planner, reviewer.") and "not a whole stack yet" in text
    )
    assert yaml.safe_load(text) == reviewer
    # What the policy says is what the check of a stack accepts, once it has servers.
    assert stacks.role_stack(reviewer, IN_FORCE, POLICY, ("planner", "reviewer")).ok
    assert stacks.role_stack(worker, IN_FORCE, POLICY, ("worker",)).ok
    assert stacks.role_stack(router, IN_FORCE, POLICY, ("router",)).ok


def test_a_stack_that_serves_more_than_its_profiles_may_have_is_no_surface() -> None:
    good = stacks.skeleton(IN_FORCE, POLICY, ("reviewer",))

    def with_server(**server: Any) -> dict[str, Any]:
        stack = copy.deepcopy(good)
        stack["mcp-servers"].append(server)
        return stack

    def with_gateway(**changes: Any) -> dict[str, Any]:
        stack = copy.deepcopy(good)
        stack["gateway"].update(changes)
        return stack

    for stack, why in (
        (with_server(name="tf", tools=["apply"]), "server 'tf' lists 1 tool(s) reviewer may not"),
        (
            with_server(name="repo2", tools=["read"]),
            "server 4 of 'mcp-servers' lists 1 tool(s) no rule classifies",
        ),
        (
            with_server(name="zabbix", tools=["host_get", CANARY, "host_delete"]),
            "server 'zabbix' lists 2 tool(s) no rule classifies",
        ),
        (
            with_server(name="repo", tools=["read_file", "write_file"]),
            "server 'repo' lists 1 tool(s) reviewer may not all have (write_file)",
        ),
        (with_server(name=CANARY, tools=[CANARY]), "server 4 of 'mcp-servers' lists 1 tool(s) no"),
        (with_server(tools=["x"]), "server 4 of 'mcp-servers' has no name"),
        (
            with_server(name="jira", tools=["getJiraIssue"]),
            "server 'jira' lists 1 tool(s) reviewer may not all have (getJiraIssue)",
        ),
        (
            with_server(name="grafana2", url="http://x/mcp"),
            "server 4 of 'mcp-servers' has no 'tools' list",
        ),
        (with_server(name="grafana", url="http://x/mcp"), "server 'grafana' has no 'tools' list"),
        (with_server(name="x", tools=[]), "then serves every tool the server has"),
        (with_server(**stacks.fragment()), "is the router's own front end"),
        (
            with_server(name="tasks", command=["agent-router", "mcp", "serve"], tools=["x"]),
            "server 4 of 'mcp-servers' is the router's own front end",
        ),
        (with_gateway(code_mode="on"), "then lists 'search' and 'execute' in place of its tools"),
        (with_gateway(bind="0.0.0.0"), "gateway.bind is not this machine alone"),
        (with_gateway(auth={"type": "bearer", "token": CANARY}), "is not a reference"),
        ({**good, "gateway": {}}, "gateway.auth is missing"),
        ({**good, "extends": "../mine.yaml"}, "extends another file"),
        ({**good, "mcp-servers": []}, "lists no server"),
    ):
        found = stacks.role_stack(stack, IN_FORCE, POLICY, ("reviewer",))
        assert not found.ok and why in "\n".join(found.problems), why
        assert CANARY not in "\n".join(found.lines())
    # A group, a client profile and a link are said, and are no boundary.
    grouped = {**good, "groups": {"readers": {"tools": ["zabbix__host_get"]}}, "clients": {}}
    found = stacks.role_stack(grouped, IN_FORCE, POLICY, ("reviewer",))
    assert found.ok and len([note for note in found.notes if "not a boundary" in note]) == 2
    # A server that is switched off serves nothing, whatever it lists.
    off = with_server(name="tf", tools=["apply"], enabled=False)
    found = stacks.role_stack(off, IN_FORCE, POLICY, ("reviewer",))
    assert found.ok and "server 'tf' is disabled" in found.notes[0]
    # Whatever it is set to, a 'tools' the gateway cannot read keeps it from reading the
    # file: the pinned one refuses a file with any of these before it starts a server.
    for listed in ("apply", 7, {"apply": True}, ["apply", {"more": 1}]):
        unread = with_server(name="tf", tools=listed, enabled=False)
        found = stacks.role_stack(unread, IN_FORCE, POLICY, ("reviewer",))
        assert not found.ok and len(found.problems) == 1, listed
        assert "server 'tf' has an entry in its 'tools' list that is not" in found.problems[0]
        assert "server 'tf' is disabled" in "\n".join(found.notes)
    # What the profiles then lack is said, by capability.
    less = copy.deepcopy(good)
    less["mcp-servers"] = [one for one in less["mcp-servers"] if one["name"] == "repo"]
    found = stacks.role_stack(less, IN_FORCE, POLICY, ("reviewer",))
    assert (
        found.ok and "no server of the stack serves capability 'monitoring-read'" in found.notes[0]
    )
    # A list with an entry that is no text is not a list of names, and not no list.
    for listed in ([7], ["host_get", None], "host_get"):
        found = stacks.role_stack(with_server(name="more", tools=listed), IN_FORCE, POLICY)
        said = "\n".join(found.problems)
        assert not found.ok and "'tools' list that is not written as a text" in said, listed
        assert "has no 'tools' list" not in said
    # Without a policy only what holds for every surface is checked.
    assert stacks.role_stack(with_server(name="tf", tools=["apply"])).ok
    assert not stacks.role_stack(with_gateway(code_mode="on")).ok


# --- the commands -------------------------------------------------------------------------------


@pytest.fixture
def installation(tmp_path: Path) -> Installation:
    """One person's installation. Its project narrows the reviewer to reading the repository."""
    made = _install(tmp_path / "gateway", "gateway.yaml", "alice")
    made.rewrite(TRUSTED_POLICY_FILE, lambda trusted: trusted.update(tools=RULES))
    return made


@contextlib.contextmanager
def surfaces(
    installation: Installation,
    monkeypatch: pytest.MonkeyPatch,
    more: dict[str, dict[str, Any]] | None = None,
    worker: dict[str, dict[str, Any]] | None = None,
) -> Iterator[dict[str, Fake]]:
    """The three endpoints of the bindings as gateways on this machine, each behind its token.

    ``more``: servers the endpoint of the planner and the reviewer serves besides the repository.
    """
    fakes = {
        "context": gateway({"zabbix": ZABBIX, "jira": JIRA, "openviking": OPENVIKING}),
        "reviewer-tools": gateway({"repo": REPO_READ, **(more or {})}),
        "worker-tools": gateway({"repo": REPO_READ, **(worker or {})}),
    }
    with contextlib.ExitStack() as served:
        urls = {
            name: served.enter_context(http(fake, f"{name}-{CANARY}"))
            for name, fake in fakes.items()
        }

        def bind(bindings: dict[str, Any]) -> None:
            for endpoint in bindings["endpoints"]:
                endpoint["url"] = urls[endpoint["name"]]
                variable = "TEST_" + endpoint["name"].upper().replace("-", "_")
                endpoint["credential"] = f"env:{variable}"
                monkeypatch.setenv(variable, f"{endpoint['name']}-{CANARY}")

        installation.rewrite(BINDINGS_FILE, bind)
        yield fakes


def ran(capsys: pytest.CaptureFixture[str], *arguments: str) -> tuple[int, str, str]:
    capsys.readouterr()
    status = cli.main(list(arguments))
    captured = capsys.readouterr()
    return status, captured.out, captured.err


def test_tools_check_asks_the_endpoints_of_an_installation(
    installation: Installation, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    here = ["--project", "infra", "--dir", str(installation.directory)]
    here += ["--workspace", str(installation.repository)]
    with surfaces(installation, monkeypatch) as fakes:
        status, out, err = ran(capsys, "tools", "check", *here)
        assert (status, err) == (0, "")
        assert (
            "context (gateway, streamable_http, 4 tool(s), calls itself 'gridctl-gateway')" in out
        )
        assert "  router    ok: 4 tool(s)" in out and "  worker    ok: 1 tool(s)" in out
        assert "  planner   ok: 1 tool(s)" in out and "  reviewer  ok: 1 tool(s)" in out
        # What no endpoint serves is said, and is no failure.
        assert "planner: no usable endpoint serves capability 'monitoring-read'" in out
        assert "reviewer: no usable" not in out and "NOT USED" not in out
        assert CANARY not in out
        # Every endpoint was asked what it lists, and no tool was called.
        assert all(fake.calls == [] and fake.presented for fake in fakes.values())
        status, out, err = ran(capsys, "tools", "list", *here, "--profile", "worker")
        assert (status, err) == (0, "")
        assert out.splitlines()[0].split() == [
            "repo__read_file",
            "read-repo",
            "read",
            "worker-tools",
        ]
        # What a worker holds and no MCP tool realizes is said, tool by tool or as that.
        assert out.splitlines()[1:] == [
            "missing: capability 'edit-files' (no rule classifies a tool for it)",
            "missing: capability 'terraform' (no rule classifies a tool for it)",
        ]
        status, out, err = ran(capsys, "tools", "list", *here, "--profile", "planner")
        assert status == 0 and out.splitlines()[0].split()[0::3] == [
            "repo__read_file",
            "reviewer-tools",
        ]
        assert out.splitlines()[1].startswith("missing: capability 'monitoring-read' (grafana__")
        # A credential that is not there: its endpoint is not asked, is reported as
        # one that is not used, and that fails.
        presented = len(fakes["worker-tools"].presented)
        monkeypatch.delenv("TEST_WORKER_TOOLS")
        status, out, err = ran(capsys, "tools", "check", *here)
        assert status == 1 and "FAIL endpoint worker-tools: its credential is not there" in err
        assert "worker-tools (gateway, streamable_http)\n" in out
        assert (
            "  worker    NOT USED: it could not be asked what it serves: the credential bound "
            "to the endpoint could not be read"
        ) in out
        assert "worker: no usable endpoint serves capability 'read-repo'" in out
        assert len(fakes["worker-tools"].presented) == presented
        assert CANARY not in out + err
        monkeypatch.setenv("TEST_WORKER_TOOLS", f"worker-tools-{CANARY}")
    # A tool that writes makes the worker's endpoint nobody's.
    with surfaces(installation, monkeypatch, worker={"repo": REPO_WRITE}):
        status, out, err = ran(capsys, "tools", "check", *here)
        assert status == 1 and "  worker    NOT USED: it serves 1 tool(s) a worker may not" in out
        assert "a worker is given no tool that is 'write_workspace'" in out
    # The endpoint of two profiles serves what one of them may have: it is the
    # planner's, and it is not used for the reviewer. That is the project's own
    # narrowing at work (the reviewer reads the repository and nothing else).
    with surfaces(installation, monkeypatch, {"zabbix": ZABBIX}):
        status, out, err = ran(capsys, "tools", "check", *here)
        assert status == 1 and "  planner   ok: 3 tool(s)" in out
        assert "  reviewer  NOT USED: it serves 2 tool(s) a reviewer may not have" in out
        assert "(zabbix__host_get, zabbix__problem_get)" in out
        status, out, err = ran(capsys, "tools", "list", *here, "--profile", "planner")
        assert status == 1 and [line.split()[0] for line in out.splitlines()] == [
            "repo__read_file",
            "zabbix__host_get",
            "zabbix__problem_get",
        ]
        status, out, err = ran(capsys, "tools", "list", *here, "--profile", "reviewer")
        assert status == 1 and out == "missing: capability 'read-repo' (repo__read_file)\n"
    # A tool nobody may have, and the endpoint is nobody's.
    with surfaces(installation, monkeypatch, {"tf": {"apply": said}}):
        status, out, err = ran(capsys, "tools", "check", *here)
        assert status == 1 and "a planner may not have (tf__apply)" in out
        assert "a reviewer may not have (tf__apply)" in out
    # Nothing answers: said for each endpoint and profile, and nothing hangs.
    status, out, err = ran(capsys, "tools", "check", *here, "--timeout", "2")
    assert status == 1 and out.count("it could not be asked what it serves") == 4
    # A project nobody may select here is refused as everywhere.
    status, out, err = ran(capsys, "tools", "check", "--project", "payroll", *here[2:])
    assert status == 1 and out.startswith("refused: ") and "endpoint" not in out


def test_the_gateway_commands_write_and_judge_stack_files(
    installation: Installation,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    here = ["--dir", str(installation.directory), "--workspace", str(installation.repository)]
    status, out, err = ran(capsys, "gateway", "fragment", "--dir", str(installation.directory))
    assert (status, err) == (0, "")
    (entry,) = yaml.safe_load(out)
    assert entry == stacks.fragment(str(installation.directory))
    assert out.startswith("# For the 'mcp-servers' list of your own GridCTL stack")

    def stack_for(*profiles: str) -> tuple[int, str, str]:
        chosen = [word for profile in profiles for word in ("--profile", profile)]
        return ran(capsys, "gateway", "stack", "--project", "infra", *chosen, *here)

    status, out, err = stack_for("planner")
    assert (status, err) == (0, "")
    assert yaml.safe_load(out)["mcp-servers"] == [
        {"name": "grafana", "tools": ["search_dashboards"]},
        {"name": "repo", "tools": ["read_file"]},
        {"name": "zabbix", "tools": ["host_get", "problem_get"]},
    ]
    file = tmp_path / "planner.yaml"
    file.write_text(out)
    # The project narrowed its reviewer, and the surface of a reviewer is what is left:
    # alone, and shared with the planner.
    for profiles in (("reviewer",), ("planner", "reviewer")):
        made = yaml.safe_load(stack_for(*profiles)[1])
        assert made["mcp-servers"] == [{"name": "repo", "tools": ["read_file"]}], profiles
    judged = ["gateway", "check", str(file), "--project", "infra", *here, "--profile"]
    assert ran(capsys, *judged, "planner") == (0, "0 problem(s)\n", "")
    status, out, err = ran(capsys, *judged, "reviewer")
    assert status == 1 and "server 'zabbix' lists 2 tool(s) reviewer may not all have" in out
    # A worker's surface holds no tool that writes.
    made = yaml.safe_load(stack_for("worker")[1])
    assert made["mcp-servers"] == [{"name": "repo", "tools": ["read_file"]}]
    with pytest.raises(SystemExit):
        cli.main(
            ["gateway", "stack", "--project", "infra", "--profile", "planner"]
            + ["--token-variable", "a b"]
        )
    assert "--token-variable" in capsys.readouterr().err

    # A stack with more in it, and a token written into it.
    stack = yaml.safe_load(file.read_text())
    stack["mcp-servers"].append({"name": "tf", "tools": ["apply"], "env": {"TOKEN": CANARY}})
    stack["gateway"]["auth"]["token"] = CANARY
    file.write_text(yaml.safe_dump(stack))
    status, out, err = ran(capsys, *judged, "planner")
    assert status == 1 and out.endswith("2 problem(s)\n")
    assert "problem: server 'tf' lists 1 tool(s) planner may not all have (apply)" in out
    assert "problem: gateway.auth.token is not a reference" in out
    assert CANARY not in out + err
    # Without a policy the tool is not judged, and the token still is.
    status, out, err = ran(capsys, "gateway", "check", str(file))
    assert status == 1 and out.endswith("1 problem(s)\n")
    # A person's own stack, with the router in it.
    mine = tmp_path / "mine.yaml"
    mine.write_text(yaml.safe_dump(own()))
    status, out, err = ran(capsys, "gateway", "check", "--inbound", str(mine))
    assert (status, out, err) == (0, "0 problem(s)\n", "")
    status, out, err = ran(capsys, "gateway", "check", str(mine))
    assert status == 1 and "is the router's own front end" in out
    # What cannot be read as a stack is said without a word of it.
    mine.write_text(f"gateway: [{CANARY}\n")
    status, out, err = ran(capsys, "gateway", "check", "--inbound", str(mine))
    assert status == 2 and "is not well-formed" in err and CANARY not in out + err
    mine.write_text("- a list\n")
    assert ran(capsys, "gateway", "check", str(mine))[0] == 2
    assert ran(capsys, "gateway", "check", str(tmp_path / "none.yaml"))[0] == 2
    assert ran(capsys, "gateway", "check", "--inbound", str(file), "--profile", "worker")[0] == 2
    assert ran(capsys, "gateway", "check", str(file), "--project", "infra", *here)[0] == 2

    # The installed gateway is asked what it is, and nothing else.
    mine.write_text(yaml.safe_dump(own()))
    for says, status_, line in (
        (
            "gridctl v1.0.0-rc.3-9-gc1af8634\n",
            0,
            "note: the installed gridctl is v1.0.0-rc.3-9-gc1af8634, which the fragments are "
            "written for, and it meets the stack's own requirement (>=1.0.0-rc.3)",
        ),
        ("gridctl v0.9.0\n", 1, "problem: the installed gridctl is v0.9.0, older than"),
        ("gridctl dev\n", 1, "problem: the installed gridctl names no release"),
        (None, 1, "problem: gridctl is not installed here, or does not say its version"),
    ):
        monkeypatch.setattr(cli, "_gridctl_says", lambda says=says: says)
        status, out, err = ran(capsys, "gateway", "check", "--inbound", str(mine), "--installed")
        assert status == status_ and line in out, says
    # A stack that the installed gridctl refuses by its own requirement is not approved.
    monkeypatch.setattr(cli, "_gridctl_says", lambda: "gridctl v1.0.0-rc.3-9-gc1af8634\n")
    for requires, status_, line in (
        ({"gridctl": ">=99.0.0"}, 1, "problem: the stack requires gridctl >=99.0.0, and the one"),
        ({"gridctl": ">=1.0.0"}, 1, "it refuses this stack"),
        ({"gridctl": "^1.0.0"}, 1, "is in a form that is not read here"),
        ({"gridctl": "<2.0.0\u00a0>=0.9.0"}, 1, "is in a form that is not read here"),
        ({"gridctl": "<1\uff12.0.0"}, 1, "is in a form that is not read here"),
        ({"gridctl": "<18446744073709551616.0.0"}, 1, "is in a form that is not read here"),
        ({"gridctl": ">=1.0.0-rc.3, <2.0.0"}, 0, "it meets the stack's own requirement"),
        ({}, 0, "note: no 'requires: {gridctl: "),
    ):
        mine.write_text(yaml.safe_dump(own(requires=requires)))
        status, out, err = ran(capsys, "gateway", "check", "--inbound", str(mine), "--installed")
        assert status == status_ and line in out, requires
        # Without the question about what is installed, the file's form is all that is judged.
        assert ran(capsys, "gateway", "check", "--inbound", str(mine))[0] == 0
    # A front end that starts tasks is a decision the person states for the stack.
    submitting = {**stacks.fragment(), "command": ["agent-router", "mcp", "serve", "--submit"]}
    mine.write_text(yaml.safe_dump(own(**{"mcp-servers": [submitting]})))
    status, out, err = ran(capsys, "gateway", "check", "--inbound", str(mine))
    assert status == 1 and "say --allow-submit for this stack when it is meant" in out
    status, out, err = ran(capsys, "gateway", "check", "--inbound", "--allow-submit", str(mine))
    assert status == 0 and "note: server 'agent-router' offers task_submit (--submit)" in out
    status, out, err = ran(capsys, "gateway", "check", "--allow-submit", str(mine))
    assert status == 2 and "--allow-submit is about a person's own stack" in err


def test_a_project_is_inspected_in_a_mode_it_allows(
    installation: Installation,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Looking at a project starts no run: one that only executes is looked at as that."""
    here = ["--project", "infra", "--dir", str(installation.directory)]
    here += ["--workspace", str(installation.repository)]
    installation.rewrite(
        TRUSTED_POLICY_FILE, lambda trusted: trusted.update(allowed_modes=["execute"])
    )
    status, out, err = ran(capsys, "config", "project", "infra", *here[2:], "--mode", "execute")
    assert status == 0 and "modes           execute" in out
    assert ran(capsys, "config", "project", "infra", *here[2:], "--mode", "plan")[0] == 1
    # The worker's surface is generated, judged and asked without planning being allowed.
    status, out, err = ran(capsys, "gateway", "stack", *here, "--profile", "worker")
    assert (status, err) == (0, "")
    assert yaml.safe_load(out)["mcp-servers"] == [{"name": "repo", "tools": ["read_file"]}]
    file = tmp_path / "worker.yaml"
    file.write_text(out)
    judged = ["gateway", "check", str(file), *here, "--profile", "worker"]
    assert ran(capsys, *judged) == (0, "0 problem(s)\n", "")
    with surfaces(installation, monkeypatch):
        status, out, err = ran(capsys, "tools", "check", *here)
        assert (status, err) == (0, "") and "  worker    ok: 1 tool(s)" in out
        status, out, err = ran(capsys, "tools", "list", *here, "--profile", "worker")
        assert status == 0 and out.startswith("repo__read_file")
        # A mode that is named is the one that is asked for, and is refused as everywhere.
        for command in (
            ["tools", "check", *here],
            ["tools", "list", *here, "--profile", "worker"],
            ["gateway", "stack", *here, "--profile", "worker"],
            judged,
        ):
            status, out, err = ran(capsys, *command, "--mode", "plan")
            assert status == 1 and out.startswith("refused: mode_not_allowed"), command
            assert ran(capsys, *command, "--mode", "execute")[0] == 0, command
    # A project that allows neither is refused, with the reason of the last mode tried.
    installation.rewrite(TRUSTED_POLICY_FILE, lambda trusted: trusted.update(allowed_modes=[]))
    status, out, err = ran(capsys, "gateway", "stack", *here, "--profile", "worker")
    assert status == 1 and "endpoint" not in out


def test_tools_check_and_draft_read_a_vault_credential_with_the_operator_s_program(
    installation: Installation,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """Both front ends read an endpoint's ``vault:`` credential as the supervisor does: by the
    program the bindings name, run for this command, and only for an endpoint reached through
    the router over HTTP. One handed to a client whole is not read at all (ADR 0027)."""
    # Each endpoint's token is its name and the canary, as the stand-ins want it.
    program = vault_program(
        tmp_path / "vault", f"print(sys.argv[1].rsplit('/', 1)[1] + {'-' + CANARY!r})\n"
    )
    here = ["--project", "infra", "--dir", str(installation.directory)]
    here += ["--workspace", str(installation.repository)]
    draft = ["tools", "draft", "--dir", str(installation.directory), "--endpoint"]
    with surfaces(installation, monkeypatch):

        def bind(bindings: dict[str, Any]) -> None:
            bindings["vault"] = {"program": str(program)}
            for endpoint in bindings["endpoints"]:
                if endpoint["name"] != "context":
                    endpoint["credential"] = f"vault:kv/data/team/{endpoint['name']}#token"
            # Reached through the router: its value goes into the router's own header.
            bindings["endpoints"][1]["through_router"] = True

        installation.rewrite(BINDINGS_FILE, bind)
        status, out, err = ran(capsys, "tools", "check", *here)
        assert CANARY not in out + err
        assert "reviewer-tools (gateway, streamable_http, 1 tool(s)" in out
        assert "  reviewer  ok: 1 tool(s)" in out
        assert (
            "  worker    NOT USED: its credential is a vault: reference, and a vault value is "
            "given to no program on this machine" in out
        )
        status, out, err = ran(capsys, *draft, "reviewer-tools", "--capability", "read-repo")
        assert status == 0 and CANARY not in out + err
        status, out, err = ran(capsys, *draft, "worker-tools", "--capability", "read-repo")
        assert (status, out) == (1, "") and f"FAIL endpoint worker-tools: {GIVEN_AWAY}" in err
    # Asked for the one it may read, and never for the one handed to a client whole.
    asked = [seen["arguments"] for seen in vault_seen(program)]
    assert asked == [["kv/data/team/reviewer-tools", "token"]] * 2
    # A program that fails: the endpoint is named, and nothing of what it printed.
    program.write_text(program.read_text() + "sys.exit(2)\n")
    status, out, err = ran(capsys, *draft, "reviewer-tools", "--capability", "read-repo")
    assert status == 1 and CANARY not in out + err
    failed = "FAIL endpoint reviewer-tools: its credential is not there (the vault program exited"
    assert failed in err


def test_tools_draft_prints_rules_for_the_reads_a_server_claims_and_calls_nothing(
    installation: Installation, capsys: pytest.CaptureFixture[str]
) -> None:
    """Rules for the person's own gateway (ADR 0026), for the operator to read first."""
    hints = {
        "jira__getJiraIssue": {"readOnlyHint": True},
        "jira__addCommentToJiraIssue": {"readOnlyHint": False},
        "openviking__read": {"readOnlyHint": True, "destructiveHint": False},
    }
    person = gateway(
        {"jira": JIRA | {"addCommentToJiraIssue": said}, "openviking": OPENVIKING},
        deferred=True,
        hints=hints,
    )
    with http(person, None) as url:

        def bind(bindings: dict[str, Any]) -> None:
            bindings["endpoints"].append(
                {
                    "name": "own",
                    "profiles": ["planner", "reviewer", "worker"],
                    "transport": "streamable_http",
                    "url": url,
                    "through_router": True,
                }
            )

        installation.rewrite(BINDINGS_FILE, bind)
        trusted = installation.directory / TRUSTED_POLICY_FILE
        before = trusted.read_bytes()
        draft = ["tools", "draft", "--dir", str(installation.directory), "--endpoint", "own"]
        status, out, err = ran(capsys, *draft, "--capability", "read-sources")
        assert (status, err) == (0, "")
        drafted = yaml.safe_load(out)
        assert drafted == [
            {
                "capability": "read-sources",
                "server": "jira",
                "effect": "read",
                "tools": ["getJiraIssue"],
            },
            {
                "capability": "read-sources",
                "server": "openviking",
                "effect": "read",
                "tools": ["read"],
            },
        ]
        assert '#   "jira__addCommentToJiraIssue"' in out
        # Printed, not written, and nothing was called to draft it.
        assert trusted.read_bytes() == before
        assert [call for call in person.calls if call[0] != "search_tools"] == []
        status, out, err = ran(capsys, *draft[:-1], "nobody", "--capability", "read-sources")
        assert status == 1 and "no endpoint 'nobody' is bound" in err
