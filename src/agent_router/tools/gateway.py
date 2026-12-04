"""The router beside a GridCTL gateway: what goes into whose stack, and what a stack must be.

Two different things meet a gateway here, and they are kept apart.

**Inbound.** A person's own gateway can carry the router's front end as one
more of its servers (``fragment``), so that a session that speaks to the
gateway alone can follow its runs. The gateway starts the front end as a
local process under its own account. The supervisor takes the caller from the
account at the other end of its socket and from nothing a client says, so
whoever reaches that gateway acts as the person it runs for: one gateway per
person, bound to the machine and behind a credential (``inbound``). A gateway
shared by several people cannot carry the router.

**Outbound.** The router and the runtimes it starts reach tools through
endpoints of their own, one surface per profile (ADR 0007). Such a surface can
be a GridCTL stack that serves only what its profiles may have (``skeleton``,
``role_stack``). A group, a client profile or a filtered listing of a larger
stack is not such a surface: the credential that opens them opens everything
the stack serves.

What is read of a stack file is its form. Nothing the file says is printed
but for names the trusted policy itself holds (a server or a tool a rule
classifies) and a version requirement that is one: a server or a tool nobody
classified is said by where it stands in the file and by how many there are.
How the servers are reached is nobody's business here. Whether a running
gateway is what its file says is asked of the gateway itself
(``conformance``).

Checked against GridCTL ``v1.0.0-rc.3`` (the installed build is nine commits
after it): the first release that refuses a stack with a key it does not
know and enforces ``requires.gridctl``. Earlier ones read past both, so a
stack that needs a newer gateway is no protection on an older one.

A build after a tag names itself ``v1.0.0-rc.3-9-gc1af8634``. For what it
can do it is the tag's release (``version``, ``supported``). For a stack's
requirement GridCTL holds that whole name against the constraint as semver
orders versions, where it stands after every numbered candidate and before
the release: it satisfies ``>=1.0.0-rc.4`` and not ``<1.0.0-rc.4`` or
``=1.0.0-rc.3`` (asked of the pinned build). ``satisfied`` decides the same
way, for the forms of a constraint it reads.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import yaml

from .. import serving
from ..contracts.project import EffectivePolicy, ToolProfile
from ..contracts.tools import RESERVED_SERVER
from .rules import Classified, granted

#: The tools of the router's front end that follow a run. The fragment gives
#: a gateway these and not the one that starts a task: a task is started by a
#: person's explicit request in their own session (ADR 0011). A person who
#: has no hook there can add ``--submit``, and is told what that means.
FOLLOW: tuple[str, ...] = ("task_status", "task_result", "task_cancel")
SUBMIT = "task_submit"

#: The oldest GridCTL the fragments are written for, and how a stack asks for it.
FLOOR: tuple[int, int, int, int | None] = (1, 0, 0, 3)
FLOOR_NAME = "v1.0.0-rc.3"
REQUIRES = ">=1.0.0-rc.3"

#: The stack of each profile's surface (ADR 0002). Planning and review read
#: the same things and share one.
STACKS: dict[ToolProfile, str] = {
    "router": "autoroute-context",
    "planner": "autoroute-reviewer",
    "reviewer": "autoroute-reviewer",
    "worker": "autoroute-worker",
}

_LOOPBACK = ("127.0.0.1", "localhost", "::1")
_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
#: A token that is a reference and nothing else: a variable of the gateway's
#: environment, a key of its variable store, or a path at a secret provider.
#: A default or a replacement (``${NAME:-value}``) is a value written into the
#: file, and so is any text beside a reference.
_REFERENCE = re.compile(
    rf"\$(?:{_NAME}|\{{{_NAME}\}}|\{{(?:var|vault):[A-Za-z0-9_][A-Za-z0-9_.-]*\}}"
    r"|\{secret:[A-Za-z0-9_-]+/[^{}]+\})"
)
# Everything about a version is ASCII here, and said so. To Python a digit is
# also a full-width "２" and a blank also a no-break space; to GridCTL they are
# neither, and a requirement that holds one is a requirement it refuses.
_VERSION = re.compile(
    r"\bv?([0-9]{1,18})\.([0-9]{1,18})\.([0-9]{1,18})(?:-rc\.([0-9]{1,18}))?"
    r"(?:-[0-9]+-g[0-9a-f]+)?(?![\w.-])",
    re.ASCII,
)
#: A number of a version: no zero before it, and at most 18 digits. GridCTL
#: keeps one in 64 bits and refuses what does not fit; 18 digits always fit.
_NUMBER = r"(?:0|[1-9][0-9]{0,17})"
#: A part of a pre-release: such a number, or anything with a letter or a
#: hyphen in it. ``01`` is neither, and GridCTL refuses a requirement that holds one.
_PART = rf"(?:{_NUMBER}|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
_SEMVER = (
    rf"{_NUMBER}\.{_NUMBER}\.{_NUMBER}"
    rf"(?:-{_PART}(?:\.{_PART})*)?(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)
_RUNNING = re.compile(rf"(?<![\w.+-])v?({_SEMVER})(?![\w.+-])", re.ASCII)
#: What may stand between the comparisons of a requirement, and around it.
_BLANK = " \t"
#: One comparison of a requirement: an operator or none, then a whole version, with nothing
#: but blanks between them. ``> =1.0.0`` is not ``>=1.0.0``, and GridCTL refuses it.
_TERM = re.compile(rf"[{_BLANK}]*(>=|<=|!=|=|>|<)?[{_BLANK}]*v?({_SEMVER})(?=[{_BLANK}]|\Z)")


def reference(token: object) -> bool:
    """Whether a token of a stack file is a reference to a value kept elsewhere, and only that."""
    return (
        isinstance(token, str)
        and _REFERENCE.fullmatch(token) is not None
        and ":-" not in token
        and ":+" not in token
    )


@dataclass(frozen=True)
class Found:
    """What a check found: what stops the stack from being used, and what is only said."""

    problems: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.problems

    def lines(self) -> list[str]:
        return [f"problem: {problem}" for problem in self.problems] + [
            f"note: {note}" for note in self.notes
        ]


# --- the installed gateway ----------------------------------------------------------------------


def version(said: str) -> tuple[int, int, int, int | None] | None:
    """The release ``gridctl version`` names, or ``None`` when it names none (a ``dev`` build).

    The last part is the release candidate's number, ``None`` for a release.
    A build after a tag (``v1.0.0-rc.3-9-gc1af8634``) is that tag's release.
    """
    found = _VERSION.search(said)
    if found is None:
        return None
    major, minor, patch, candidate = found.groups()
    return (int(major), int(minor), int(patch), int(candidate) if candidate else None)


def supported(release: tuple[int, int, int, int | None]) -> bool:
    """Whether a release is one the fragments are written for."""

    def order(one: tuple[int, int, int, int | None]) -> tuple[int, int, int, int, int]:
        # A release comes after every candidate for it.
        return (*one[:3], 0 if one[3] is not None else 1, one[3] or 0)

    return order(release) >= order(FLOOR)


def running(said: str) -> str | None:
    """The version ``gridctl version`` names, whole, without its ``v``. ``None``: it names none."""
    found = _RUNNING.search(said)
    return found.group(1) if found is not None else None


_Precedence = tuple[int, int, int, int, tuple[tuple[int, int, str], ...]]


def _precedence(text: str) -> _Precedence:
    """Where a version stands among others, as semver orders them."""
    core = text.partition("+")[0]
    numbers, _, before = core.partition("-")
    major, minor, patch = (int(part) for part in numbers.split("."))
    # A numeric identifier comes before one that is not, and a pre-release before its release.
    identifiers = tuple(
        (0, int(part), "") if part.isdigit() else (1, 0, part)
        for part in (before.split(".") if before else ())
    )
    return (major, minor, patch, 0 if before else 1, identifiers)


def satisfied(constraint: str, version_: str) -> bool | None:
    """Whether a gridctl of this version accepts a stack that requires ``constraint``.

    ``None``: the constraint is in a form that is not read here. Read are
    comparisons with a whole version (``>=``, ``>``, ``<=``, ``<``, ``=``,
    ``!=``, or none for ``=``), joined by a comma or a space for "and" and by
    ``||`` for "or". ``~``, ``^``, a partial version and anything else GridCTL
    may accept are not read and not guessed at, and neither is anything it
    refuses: a comma with nothing on one side of it, a number in a
    pre-release that starts with a zero, a digit or a blank that is not
    ASCII's, a number of more than 18 digits. Pre-releases are compared like
    any version, as GridCTL does.

    The rule that counts: this says ``True`` only for a requirement the
    pinned GridCTL accepts. ``tests/test_gridctl_live.py`` asks the program
    itself about every row the suite has.
    """
    compare: dict[str, Callable[[_Precedence, _Precedence], bool]] = {
        ">=": lambda have, want: have >= want,
        ">": lambda have, want: have > want,
        "<=": lambda have, want: have <= want,
        "<": lambda have, want: have < want,
        "=": lambda have, want: have == want,
        "!=": lambda have, want: have != want,
    }
    have = _precedence(version_)
    either = False
    for clause in constraint.split("||"):
        every = True
        # A comma joins two requirements. With nothing on one side it joins none.
        for part in clause.split(","):
            part, at = part.rstrip(_BLANK), 0
            if not part:
                return None
            while at < len(part):
                found = _TERM.match(part, at)
                if found is None:
                    return None
                wanted = _precedence(found.group(2))
                every = every and compare[found.group(1) or "="](have, wanted)
                at = found.end()
        either = either or every
    return either


def required(stack: Mapping[str, Any]) -> tuple[str | None, str | None]:
    """A stack's own ``requires.gridctl``, and what is wrong with how it is written.

    GridCTL reads the key as text. A number or a list there is refused, or
    taken for another requirement than was meant, so it is no requirement
    that can be held against anything. Blank is none, as for GridCTL.
    """
    requires = stack.get("requires")
    if requires is None:
        return None, None
    if not isinstance(requires, dict):
        return None, "'requires' is not a table of requirements: gridctl does not load the stack"
    wanted = requires.get("gridctl")
    if wanted is None:
        return None, None
    if not isinstance(wanted, str):
        return None, (
            "'requires.gridctl' is not text (write it in quotes): gridctl refuses it, or "
            "takes it for another requirement than the one that was meant"
        )
    return (wanted if wanted.strip(_BLANK) else None), None


def installed(said: str, requires: object = None) -> Found:
    """What the installed GridCTL is for the router and for a stack, by what it says of itself.

    ``requires`` is the stack's own ``requires.gridctl``. Compatibility that
    could not be established is a problem, not a note: the question was
    whether this gateway takes this stack, and "it cannot be told" is no yes.
    """
    release = version(said)
    whole = running(said)
    if release is None or whole is None:
        return Found(
            problems=(
                "the installed gridctl names no release (a development build?): such a build "
                "does not enforce 'requires', and whether it refuses what it does not know, as "
                f"{FLOOR_NAME} and later do, cannot be told. Nothing about it is verified",
            )
        )
    name = f"v{whole}"
    if not supported(release):
        return Found(
            problems=(
                f"the installed gridctl is {name}, older than {FLOOR_NAME}: it reads past keys "
                "it does not know and past 'requires', so a stack written here can mean "
                "something else to it",
            )
        )
    written = f"the installed gridctl is {name}, which the fragments are written for"
    if requires is None or (isinstance(requires, str) and not requires.strip(_BLANK)):
        return Found(notes=(written,))
    if not isinstance(requires, str):
        return Found(
            problems=(
                "the stack's 'requires.gridctl' is not text: whether the installed gridctl "
                f"({name}) takes this stack is not verified. 'gridctl validate' says",
            ),
            notes=(written,),
        )
    held = satisfied(requires, whole)
    if held is None:
        return Found(
            problems=(
                "the stack's 'requires.gridctl' is in a form that is not read here (read are "
                "comparisons with a whole version, joined by ',' and '||'): whether the "
                f"installed gridctl ({name}) takes this stack is not verified. 'gridctl "
                "validate' says",
            ),
            notes=(written,),
        )
    asked = " ".join(requires.split())
    if not held:
        return Found(
            problems=(
                f"the stack requires gridctl {asked}, and the one installed here is {name}: "
                "it refuses this stack",
            )
        )
    return Found(notes=(f"{written}, and it meets the stack's own requirement ({asked})",))


# --- inbound: the router in a person's own gateway ----------------------------------------------


def fragment(config_dir: str | None = None) -> dict[str, Any]:
    """The server entry that puts the router's front end into a person's own stack.

    Named as the router's server is named everywhere, so that its tools read
    ``agent-router__task_status`` behind the gateway and every check knows
    them. It serves the tools that follow a run and not the one that starts
    a task.
    """
    command = ["agent-router", "mcp", "serve"]
    if config_dir is not None:
        command += ["--dir", config_dir]
    return {"name": RESERVED_SERVER, "command": command, "tools": list(FOLLOW)}


def _mapping(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _servers(stack: Mapping[str, Any]) -> list[tuple[int, dict[str, Any]]]:
    """The server entries of a stack, each with its place in the list (the first is 1)."""
    listed = stack.get("mcp-servers")
    if not isinstance(listed, list):
        return []
    return [(place, one) for place, one in enumerate(listed, 1) if isinstance(one, dict)]


def _placed(place: int) -> str:
    """A server nobody classified, said by where it stands: its name is the file's."""
    return f"server {place} of 'mcp-servers'"


def _words(value: object) -> list[str]:
    return [word for word in value if isinstance(word, str)] if isinstance(value, list) else []


def _texts(value: object) -> bool:
    """Whether a list is one of texts, every entry of it. Nothing at all is one too."""
    return value is None or (
        isinstance(value, list) and all(isinstance(word, str) for word in value)
    )


#: A 'tools' list is what a gateway keeps a server to. An entry that is no text is one
#: the gateway makes a text of its own way (the pinned one: ``7`` is the tool "7") or
#: refuses the whole file for (a mapping in the list, a 'tools' that is no list), so
#: what it then serves is not what this file says.
_NOT_NAMES = (
    "has an entry in its 'tools' list that is not written as a text (a number, true or "
    "false, nothing, a list, a mapping), or a 'tools' that is no list: the gateway makes "
    "a name of some of these its own way and refuses the whole file for others, so what "
    "it serves is not known from this file. Write every name in quotes"
)


def _is_router(server: Mapping[str, Any]) -> bool:
    """Whether a server entry starts the router's front end, whatever it is called."""
    words = _words(server.get("command"))
    return any(
        word.rsplit("/", 1)[-1] == "agent-router" and words[at + 1 : at + 3] == ["mcp", "serve"]
        for at, word in enumerate(words)
    )


def _gateway(stack: Mapping[str, Any], who: str) -> tuple[list[str], list[str]]:
    """What holds for every gateway the router has to do with: who reaches it."""
    problems: list[str] = []
    notes: list[str] = []
    gateway = _mapping(stack.get("gateway"))
    bind = gateway.get("bind", "127.0.0.1")
    if bind not in _LOOPBACK:
        problems.append(
            f"gateway.bind is not this machine alone (127.0.0.1): {who} would be reachable "
            "from other hosts"
        )
    if gateway.get("insecure_allow_unauthenticated"):
        problems.append(
            "gateway.insecure_allow_unauthenticated is set: the gateway may answer anybody"
        )
    auth = _mapping(gateway.get("auth"))
    if not auth:
        problems.append(
            f"gateway.auth is missing: every process on this machine, of any account, has {who}"
        )
    elif auth.get("type") != "bearer":
        problems.append(
            "gateway.auth.type is not 'bearer': a bearer token is the one credential the "
            "router and both clients can present"
        )
    elif not reference(auth.get("token")):
        problems.append(
            'gateway.auth.token is not a reference and only that ("${NAME}", "${var:KEY}" or '
            '"${secret:provider/path}", with no default and no text beside it): a token, or '
            "part of one, is written into the file, and the file is read by more than the "
            "gateway"
        )
    if "extends" in stack:
        problems.append(
            "the stack extends another file, which is not read here: check the stack as the "
            "gateway loads it, with everything the other file adds"
        )
    requires, malformed = required(stack)
    if malformed is not None:
        problems.append(malformed)
    elif requires is None:
        notes.append(
            f"no 'requires: {{gridctl: \"{REQUIRES}\"}}': a gridctl older than {FLOOR_NAME} "
            "reads past the keys it does not know"
        )
    for key in ("groups", "clients", "link"):
        if key in stack:
            notes.append(
                f"'{key}' narrows what a cooperating client is shown. It is not a boundary: "
                "the gateway's credential reaches every tool the stack serves (ADR 0007)"
            )
    return problems, notes


def inbound(stack: Mapping[str, Any], *, allow_submit: bool = False) -> Found:
    """Whether a person's own stack carries the router's front end in a way that is theirs alone.

    A front end that also starts tasks (``--submit``) is refused unless the
    person says, for this stack, that it is meant (``allow_submit``): when a
    task is started is then left to a model's reading of a prompt, which is a
    decision of its own and not a detail of a stack file.
    """
    problems, notes = _gateway(stack, "this person's runs")
    entries = [
        (place, one)
        for place, one in _servers(stack)
        if one.get("name") == RESERVED_SERVER or _is_router(one)
    ]
    if not entries:
        return Found(
            (f"the stack has no server named '{RESERVED_SERVER}'", *problems), tuple(notes)
        )
    if len(entries) > 1:
        problems.append("the stack starts the router's front end more than once")
    for place, entry in entries:
        who = (
            f"server '{RESERVED_SERVER}'"
            if entry.get("name") == RESERVED_SERVER
            else _placed(place)
        )
        if entry.get("name") != RESERVED_SERVER:
            problems.append(
                f"{who} starts the router's front end under another name: behind a "
                f"gateway its tools are known as '{RESERVED_SERVER}__...', and under another "
                "name no check finds them"
            )
        if not _is_router(entry):
            problems.append(f"{who} does not start 'agent-router mcp serve' as a local process")
        if entry.get("enabled") is False:
            notes.append(f"{who} is disabled: the gateway does not start it")
        tools = _words(entry.get("tools"))
        command = entry.get("command")
        # Every word of the command, or the command that is judged is another one than
        # the gateway starts: it makes a text of a number or a truth value its own way.
        whole = isinstance(command, list) and _texts(command)
        # As the front end itself reads its command line, and by no other reading.
        words = _words(command)
        served = serving.read(words) if whole else None
        # The router's own program, told something it does not serve for.
        ends = whole and served is None and serving.direct(words)
        submits = (
            served.submit if served is not None else whole and not ends and serving.SUBMIT in words
        )
        if not whole and isinstance(command, list):
            problems.append(
                f"{who} has a word in its command that is not written as a text (a number, "
                "true or false, nothing): what the gateway makes of it is the gateway's own, "
                "so what the front end is started with is not known from this file. Write "
                "every word in quotes"
            )
        elif ends and serving.starts(words):
            problems.append(
                f"{who} starts the router's front end with a command line the front end "
                "refuses: it serves nothing there"
            )
        elif ends:
            problems.append(
                f"{who} runs '{serving.PROGRAM}' with a command line that does not start "
                "its front end: it serves nothing there"
            )
        elif served is None and _is_router(entry) and not submits:
            unknown = (
                f"{who} reaches the router's front end through another program, whose "
                f"reading of the command line is its own: whether the front end offers "
                f"{SUBMIT} is not known from this file"
            )
            if allow_submit:
                notes.append(unknown)
            else:
                problems.append(
                    f"{unknown}. Start it as '{serving.PROGRAM} mcp serve', or say "
                    "--allow-submit for this stack when a front end that starts tasks is meant"
                )
        other = len(set(tools) - {*FOLLOW, SUBMIT})
        if other:
            problems.append(f"{who} lists {other} tool(s) the router's front end does not have")
        means = (
            f"{who} offers {SUBMIT} (--submit): whoever holds the gateway's credential starts "
            "tasks as the account the gateway runs under, and when one is started is left to "
            "a model's reading of a prompt. The hook in the person's own session is the way "
            "that is not (ADR 0011)"
        )
        if submits and allow_submit:
            notes.append(means)
        elif submits:
            problems.append(
                f"{means}. That is a decision of its own: say --allow-submit for this stack "
                "when it is meant"
            )
        elif SUBMIT in tools:
            notes.append(
                f"{who} lists {SUBMIT}, which the front end offers only when it is "
                "started with --submit"
            )
        if not _texts(entry.get("tools")):
            # Not the same as no list: the gateway holds the server to what it made of it.
            problems.append(f"{who} {_NOT_NAMES}")
        elif not tools:
            notes.append(
                f"{who} has no 'tools' list: the gateway serves whatever the front "
                f"end offers. List {', '.join(FOLLOW)}"
            )
        if "env" in entry:
            notes.append(
                f"{who} sets an environment of its own: a HOME there moves the "
                "socket the front end asks at (agent-router client status)"
            )
    if _mapping(stack.get("gateway")).get("code_mode") == "on":
        notes.append(
            "code mode is on: the gateway lists 'search' and 'execute' in place of its tools, "
            "and the router's tools are then called through 'execute'"
        )
    return Found(tuple(problems), tuple(notes))


# --- outbound: a stack that is one profile's surface --------------------------------------------


def common(
    rules: Mapping[str, Classified], policy: EffectivePolicy, profiles: Sequence[ToolProfile]
) -> dict[str, Classified]:
    """The tools every one of some profiles may be given: what a surface they share may serve."""
    allowed = [granted(rules, policy, profile) for profile in profiles]
    return {
        name: rule
        for name, rule in (allowed[0] if allowed else {}).items()
        if all(name in other for other in allowed[1:])
    }


def skeleton(
    rules: Mapping[str, Classified],
    policy: EffectivePolicy,
    profiles: Sequence[ToolProfile],
    *,
    name: str | None = None,
    token: str = "AUTOROUTE_GATEWAY_TOKEN",
) -> dict[str, Any]:
    """The stack of one surface, as far as the policy says it: the servers and their tools.

    How each server is reached (an address, a command, an image, its own
    credential) is the operator's to add, from what they run today. Nothing
    is taken from another stack: a surface is built up from the tools its
    profiles may have, not cut down from one that serves more.
    """
    servers: dict[str, list[str]] = {}
    for rule in common(rules, policy, profiles).values():
        servers.setdefault(rule.server, []).append(rule.tool)
    title = name or STACKS[profiles[0]]
    return {
        "version": "1",
        "name": title,
        "requires": {"gridctl": REQUIRES},
        "gateway": {
            "name": title,
            "bind": "127.0.0.1",
            "auth": {"type": "bearer", "token": "${" + token + "}"},
            "code_mode": "off",
        },
        "mcp-servers": [
            {"name": server, "tools": sorted(tools)} for server, tools in sorted(servers.items())
        ],
    }


def rendered(stack: Mapping[str, Any], profiles: Sequence[ToolProfile]) -> str:
    """A skeleton as the text of a stack file, with what is left to do said at its top."""
    head = [
        f"# The surface of: {', '.join(profiles)}. Generated by 'agent-router gateway stack'",
        "# from the tool rules of the trusted policy. It is not a whole stack yet:",
        "#   * add to each server how it is reached (url, command or image) and the",
        "#     credential it needs, as you run it today;",
        "#   * set the token's variable for the gateway, and bind the same value to",
        "#     the endpoint of these profiles in the router's bindings;",
        "#   * add no server and no tool that is not listed: an endpoint that serves",
        "#     more than its profiles may have is not used (agent-router tools check).",
    ]
    return "\n".join(head) + "\n" + yaml.safe_dump(dict(stack), sort_keys=False)


def role_stack(
    stack: Mapping[str, Any],
    rules: Mapping[str, Classified] | None = None,
    policy: EffectivePolicy | None = None,
    profiles: Sequence[ToolProfile] = (),
) -> Found:
    """Whether a stack file can be the surface of some profiles.

    Without a policy only what holds for every surface is checked. With one,
    every tool the file lists is held against what all the profiles may have.
    A file says what a gateway is meant to serve; ``conformance`` asks the
    running one.
    """
    problems, notes = _gateway(stack, "the tools of this surface")
    gateway = _mapping(stack.get("gateway"))
    if gateway.get("code_mode", "off") != "off":
        problems.append(
            "gateway.code_mode is on: the gateway then lists 'search' and 'execute' in place "
            "of its tools, which no rule classifies and through which every tool is called"
        )
    servers = _servers(stack)
    if not servers:
        problems.append("the stack lists no server ('mcp-servers')")
    allowed = common(rules, policy, profiles) if rules is not None and policy is not None else None
    # The names the policy itself holds. Every other name is the file's own text.
    classified = {rule.server for rule in rules.values()} if rules is not None else set()
    served: set[str] = set()
    for place, server in servers:
        name = server.get("name")
        if not isinstance(name, str) or not name:
            problems.append(f"{_placed(place)} has no name")
            continue
        who = f"server '{name}'" if name in classified else _placed(place)
        # Before anything else of a server, one that is switched off too: the gateway
        # reads the whole file before it starts anything, and refuses a file with a
        # 'tools' it cannot read whatever the server is set to.
        named = _texts(server.get("tools"))
        if not named:
            problems.append(f"{who} {_NOT_NAMES}")
        if server.get("enabled") is False:
            notes.append(f"{who} is disabled: the gateway does not serve it")
            continue
        if name == RESERVED_SERVER or _is_router(server):
            problems.append(
                f"{_placed(place)} is the router's own front end: a runtime that is given this "
                "surface could follow, cancel or start tasks through it"
            )
            continue
        tools = _words(server.get("tools"))
        if not named:
            continue
        if not tools:
            problems.append(
                f"{who} has no 'tools' list: the gateway then serves every tool the "
                "server has, today's and tomorrow's"
            )
            continue
        if allowed is None or rules is None:
            continue
        beyond = sorted(tool for tool in tools if f"{name}__{tool}" not in allowed)
        known = [tool for tool in beyond if f"{name}__{tool}" in rules]
        if known:
            problems.append(
                f"{who} lists {len(known)} tool(s) {', '.join(profiles)} may not all have "
                f"({', '.join(known[:5])}{' ...' if len(known) > 5 else ''})"
            )
        if len(beyond) > len(known):
            problems.append(
                f"{who} lists {len(beyond) - len(known)} tool(s) no rule classifies: a tool "
                "nobody classified is given to nobody"
            )
        served.update(f"{name}__{tool}" for tool in tools)
    if allowed is not None:
        wanted: dict[str, list[str]] = {}
        for name, rule in allowed.items():
            wanted.setdefault(rule.capability, []).append(name)
        for capability, names in sorted(wanted.items()):
            if not served & set(names):
                notes.append(
                    f"no server of the stack serves capability '{capability}' "
                    f"({', '.join(sorted(names)[:5])}): a run that needs it is told so"
                )
    return Found(tuple(problems), tuple(notes))
