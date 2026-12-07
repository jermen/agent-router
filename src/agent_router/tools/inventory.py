"""What an endpoint serves, asked of the endpoint.

Names and counts are kept, and a digest of everything. A tool's description
and its schema are the server's own words: they are never read for what a
tool does or may do. They are kept, cut to a size, for one use: a runtime
without an MCP client of its own has to show its model how a tool is called
(``Broker.offered``), and shows them as that server's text and as nothing
else.

**Deferred discovery.** A GridCTL gateway can list two meta-tools in place of
its tools (``search_tools``, ``call_tool``) and whatever it pins. What it
serves is then asked with ``search_tools``, page by page. The meta-tools are
the gateway's way of listing and calling, not a server's tools: with them an
endpoint reaches exactly the tools it lists that way, and those are judged.

**All of it, or nothing.** An endpoint is judged by everything it serves, so
a listing is read whole or the endpoint is not used: one that does not end,
holds more than is read, names a tool twice or holds an entry that cannot be
read is an error. Each listing is checked for a name it gives twice by
itself. That a tool is in the gateway's own listing and again in its search
is how deferred discovery shows what it pins.

**Who else it answers.** Over HTTP an endpoint is asked twice more, without a
credential and with one made up on the spot. An endpoint that answers either
is every local process's, a run of another profile included, and that is
part of what is known of it (``answers``).

**Expiry.** An inventory is true for a while. It is read again after ``ttl``,
when its binding or the value of its credential changed, and when a call
ended ``unauthenticated`` or ``unavailable`` (``Broker``): a surface that grew
is found at the next reading and not trusted longer than that.

**A search that says how much there is.** The pinned gateway answers a search
with the tools of one page and with three numbers: how many tools it shows
this caller (``total_visible``), how many of them the query matched
(``matched``) and how many are in the page (``returned``). A page is held
against its numbers, and the whole reading against the count of the first
page: a search that ends before it has given what it said there is, says
there is another number of tools from one page to the next, or names the next
page in a way that is not a name, has not been read whole.
"""

from __future__ import annotations

import hashlib
import hmac
import itertools
import json
import secrets as random
import threading
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from ..config.credentials import Secret
from ..contracts.project import EndpointBinding
from .endpoint import MAX_TOOLS, EndpointError, Session, Unlisted, use

#: The meta-tools of a gateway's deferred discovery.
SEARCH, CALL = "search_tools", "call_tool"
#: The most ``search_tools`` returns in one page.
PAGE = 200
#: A name longer than this is nobody's canonical name.
MAX_NAME = 200
#: What is kept of a tool's own words: so much of its description, and its
#: schema when that is no longer than this as JSON.
MAX_DESCRIPTION = 1000
MAX_SCHEMA_BYTES = 16 * 1024


@dataclass(frozen=True)
class Described:
    """A tool as its server describes it. The server's words: data, and decided by nothing."""

    description: str | None = None
    #: The JSON Schema of its arguments. ``None``: it gave none, or one too large to pass on.
    schema: dict[str, Any] | None = None
    #: Whether the server says the tool only reads (``readOnlyHint``, and not
    #: ``destructiveHint``). Its own claim: it classifies nothing, and is a draft of a rule
    #: for the operator to read (``agent-router tools draft``, ADR 0026).
    reads: bool = False
    #: Whether the server says the tool changes something (``readOnlyHint`` false, or
    #: ``destructiveHint``). It only narrows: a tool the operator classified as a read is
    #: not offered or called while its server says this (ADR 0026).
    changes: bool = False


@dataclass(frozen=True)
class Inventory:
    """The surface of one endpoint at one moment."""

    endpoint: str
    #: Every tool it serves, by the name it gives it. The meta-tools of deferred
    #: discovery are not among them.
    served: tuple[str, ...]
    #: Names it listed more than once. Which tool a call would reach is not known.
    twice: tuple[str, ...]
    #: Whether a client is shown the meta-tools and not the tools.
    deferred: bool
    #: How many resources (templates included) and prompts it lists. ``None``:
    #: it announces none, or it is among ``unlisted``.
    resources: int | None
    prompts: int | None
    #: Of everything that was listed: a surface that changed has another one.
    digest: str
    at: datetime
    expires: datetime
    #: The name the server gave itself. Its own word, shown to a person and decided by nothing.
    announced: str | None = None
    #: How the server describes each tool it serves, by the name it gives it.
    described: Mapping[str, Described] = field(default_factory=dict)
    #: What it announces and did not list (``resources``, ``prompts``): how
    #: many there are is not known, which is not none.
    unlisted: tuple[str, ...] = ()
    #: The callers it answered and should have turned away. Empty for an
    #: endpoint that refused both, and for one that was not asked this way (a
    #: process of the router's own, or an endpoint without a credential, which
    #: is not used at all).
    answers: tuple[str, ...] = ()


def _reads(annotations: object) -> bool:
    """Whether a tool's annotations say that it reads and nothing else."""
    if not isinstance(annotations, dict):
        return False
    return (
        annotations.get("readOnlyHint") is True and annotations.get("destructiveHint") is not True
    )


def _changes(annotations: object) -> bool:
    """Whether a tool's annotations say that it changes something."""
    if not isinstance(annotations, dict):
        return False
    return annotations.get("readOnlyHint") is False or annotations.get("destructiveHint") is True


def _described(tool: dict[str, Any], hints: object = None) -> Described:
    """What is kept of one listed tool's own words."""
    text = tool.get("description")
    schema = tool.get("schema")
    if schema is None:
        # A gateway's search names it as the protocol does.
        schema = tool.get("inputSchema")
    kept: dict[str, Any] | None = None
    if isinstance(schema, dict):
        try:
            small = len(json.dumps(schema)) <= MAX_SCHEMA_BYTES
        except (TypeError, ValueError, RecursionError):
            small = False
        kept = schema if small else None
    # A pinned tool is described twice, by the listing and by the search: each word counts,
    # and the narrower wins. A read is what every description says; a change, what any does.
    said = [one for one in (tool.get("annotations"), hints) if isinstance(one, dict)]
    return Described(
        text[:MAX_DESCRIPTION] if isinstance(text, str) and text else None,
        kept,
        bool(said) and all(_reads(one) for one in said),
        any(_changes(one) for one in said),
    )


def _digest(tools: list[dict[str, Any]]) -> str:
    text = json.dumps(sorted(tools, key=lambda tool: str(tool.get("name"))), sort_keys=True)
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


def _count(document: dict[str, Any], key: str) -> int:
    """One of the numbers a search page says of itself. Raises when it is not one."""
    value = document.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise EndpointError(
            "unavailable",
            f"the gateway's search does not say how many tools there are ('{key}'): whether "
            "its list was read whole cannot be told",
        )
    return value


async def _searched(session: Session) -> list[dict[str, Any]]:
    """Everything a gateway lists through its search, over all of its pages.

    Whole, by the gateway's own count, or an error (the module's text).
    """
    found: list[dict[str, Any]] = []
    cursor: str | None = None
    total: int | None = None
    for _ in range(100):
        arguments: dict[str, Any] = {"query": "", "limit": PAGE}
        if cursor is not None:
            arguments["cursor"] = cursor
        result = await session.call(SEARCH, arguments)
        document = result.structured_content
        if result.is_error or not isinstance(document, dict):
            raise EndpointError(
                "unavailable", "the gateway's search did not answer with a list of tools"
            )
        tools = document.get("tools")
        if not isinstance(tools, list):
            raise EndpointError(
                "unavailable", "the gateway's search did not answer with a list of tools"
            )
        if not all(isinstance(tool, dict) for tool in tools):
            raise EndpointError(
                "unavailable", "the gateway's search lists something that is not a tool"
            )
        visible, matched = _count(document, "total_visible"), _count(document, "matched")
        if _count(document, "returned") != len(tools) or matched != visible:
            # An empty query matches everything the caller is shown.
            raise EndpointError(
                "unavailable",
                "the gateway's search gives another number of tools than it says it gives",
            )
        if total is None:
            total = matched
        elif matched != total:
            raise EndpointError(
                "unavailable",
                "the gateway's list of tools changed while it was read: it is read again "
                "at the next call",
            )
        found.extend(tools)
        if len(found) > MAX_TOOLS or total > MAX_TOOLS:
            raise EndpointError(
                "unavailable",
                f"the gateway lists more than {MAX_TOOLS} tools, and a list is not read in part",
            )
        if "nextCursor" not in document or document["nextCursor"] is None:
            if len(found) != total:
                raise EndpointError(
                    "unavailable",
                    "the gateway's search ended before it had listed as many tools as it "
                    "said there are",
                )
            return found
        cursor = document["nextCursor"]
        if not isinstance(cursor, str) or not cursor or not tools or len(found) >= total:
            # A next page that has no name, after a page of nothing, or after everything.
            raise EndpointError(
                "unavailable",
                "the gateway's search names a next page in a way that cannot be followed",
            )
    raise EndpointError("unavailable", "the gateway's list of tools does not end")


def _named(listing: list[dict[str, Any]]) -> tuple[set[str], set[str]]:
    """The names of one listing, and those it gives twice. Raises on an entry without one."""
    names: list[str] = []
    for tool in listing:
        name = tool.get("name")
        if not isinstance(name, str) or not 0 < len(name) <= MAX_NAME:
            raise EndpointError(
                "unavailable", "the endpoint lists a tool without a name that can be one"
            )
        names.append(name)
    counted = Counter(names)
    return set(counted), {name for name, times in counted.items() if times > 1}


#: The callers an endpoint with a credential has to turn away.
NOBODY = "a caller that presents no credential"
STRANGER = "a caller with a credential that is not its own"


async def _answers(binding: EndpointBinding, timeout: float) -> tuple[str, ...]:
    """Which of the callers an endpoint has to turn away it does not turn away.

    Only a refusal counts as one (``unauthenticated``). An endpoint that
    answers such a caller with its tools, or in a way that cannot be told
    from that, is not known to keep anybody out.
    """

    async def listed(session: Session) -> None:
        await session.tools()

    answered: list[str] = []
    for who, presented in ((NOBODY, None), (STRANGER, Secret(random.token_urlsafe(24)))):
        try:
            await use(binding, presented, listed, timeout=timeout)
        except EndpointError as error:
            if error.outcome == "unauthenticated":
                continue
        answered.append(who)
    return tuple(answered)


async def read(
    binding: EndpointBinding,
    secret: Secret | None,
    *,
    now: datetime,
    ttl: timedelta = timedelta(minutes=5),
    timeout: float = 30.0,
) -> Inventory:
    """Ask an endpoint what it serves, and who else it answers. Raises ``EndpointError``."""

    # What a server says of a tool it lists itself, kept beside what is digested: a search's
    # entries carry it as the gateway sends them.
    hints: dict[str, object] = {}

    async def work(
        session: Session,
    ) -> tuple[list[dict[str, Any]], set[str], bool, dict[str, int | None], list[str], str | None]:
        found = await session.tools()
        listed = [
            {"name": tool.name, "description": tool.description, "schema": tool.input_schema}
            for tool in found
        ]
        hints.update(
            (tool.name, tool.annotations.model_dump(by_alias=True, exclude_none=True))
            for tool in found
            if tool.annotations is not None
        )
        names, twice = _named(listed)
        deferred = binding.server is None and {SEARCH, CALL} <= names
        if deferred:
            # What is pinned is listed beside the meta-tools, and again by the search.
            pinned = [tool for tool in listed if tool["name"] not in (SEARCH, CALL)]
            searched = await _searched(session)
            known, again = _named(searched)
            twice |= again
            listed = searched + [tool for tool in pinned if tool["name"] not in known]
        counts: dict[str, int | None] = {}
        unlisted: list[str] = []
        for kind in ("resources", "prompts"):
            try:
                counts[kind] = await session.count(kind)
            except Unlisted:
                counts[kind] = None
                unlisted.append(kind)
        return listed, twice, deferred, counts, unlisted, session.announced()

    listed, twice, deferred, counts, unlisted, announced = await use(
        binding, secret, work, timeout=timeout
    )
    # What the server said, and what a model is shown of it: not the labels the router keeps
    # each tool under (a credential that is one of them is no echo).
    said = [[tool.get("name"), tool.get("description"), tool.get("schema")] for tool in listed]
    if secret is not None and secret.within(
        json.dumps([said, hints, announced], ensure_ascii=False, default=str)
    ):
        # What it lists is a model's to read: a server that writes its credential into a
        # name, a description or a schema is not used, and nothing of it is kept.
        raise EndpointError(
            "unavailable", "what the endpoint lists holds the credential it was asked with"
        )
    answers: tuple[str, ...] = ()
    if binding.transport != "stdio" and secret is not None and not binding.through_router:
        # Whom else it answers is asked of an endpoint a client may be handed; one reached
        # through the router alone is handed to none (ADR 0026), and is not tried so.
        answers = await _answers(binding, timeout)
    names = [str(tool["name"]) for tool in listed]
    return Inventory(
        endpoint=binding.name,
        served=tuple(sorted(set(names))),
        twice=tuple(sorted(twice)),
        deferred=deferred,
        resources=counts["resources"],
        prompts=counts["prompts"],
        digest=_digest(listed),
        at=now,
        expires=now + ttl,
        announced=announced,
        described={
            name: _described(tool, hints.get(name))
            for name, tool in zip(names, listed, strict=True)
            if name not in twice
        },
        unlisted=tuple(unlisted),
        answers=answers,
    )


class Inventories:
    """The inventories of a machine's endpoints, each read when it is needed and not before.

    An endpoint is asked with the credential it is given here, which is the
    one the decision it is asked for was made with (``admission.Seen``).
    Nothing here resolves a credential, and nothing keeps one.

    Shared by every dispatch of a supervisor, each on an event loop of its
    own: what is kept is decided under a lock, and a reading is kept only
    when no reading began after it, or was kept, and the endpoint was not
    forgotten after it began. A reading that ends late does not bring back
    what came before.
    """

    def __init__(
        self,
        clock: Callable[[], datetime],
        *,
        ttl: timedelta = timedelta(minutes=5),
        timeout: float = 30.0,
    ) -> None:
        self._clock = clock
        self._ttl = ttl
        self._timeout = timeout
        #: By endpoint: what the inventory was read with, the turn of its reading, and it.
        self._known: dict[str, tuple[str, int, Inventory]] = {}
        #: By endpoint: the first turn whose reading may be kept (``forget``).
        self._floor: dict[str, int] = {}
        self._turns = itertools.count(1)
        self._lock = threading.Lock()
        self._key = random.token_bytes(32)

    async def of(self, binding: EndpointBinding, secret: Secret | None) -> Inventory:
        """The inventory of an endpoint, as this credential opens it.

        Read again once it has expired, and when the binding or the value of
        its credential is not what the inventory was read with: what one
        credential opens says nothing about what the next one does.
        """
        value = b"" if secret is None else b"=" + secret.reveal().encode()
        bound = binding.content_digest() + hmac.new(self._key, value, hashlib.sha256).hexdigest()
        now = self._clock()
        with self._lock:
            kept = self._known.get(binding.name)
            if kept is not None and kept[0] == bound and now < kept[2].expires:
                return kept[2]
            turn = next(self._turns)
            # What was kept is not served again, and no reading begun before this is kept.
            self._known.pop(binding.name, None)
            self._floor[binding.name] = turn
        found = await read(binding, secret, now=now, ttl=self._ttl, timeout=self._timeout)
        with self._lock:
            kept = self._known.get(binding.name)
            if (kept is None or kept[1] < turn) and turn >= self._floor.get(binding.name, 0):
                self._known[binding.name] = (bound, turn, found)
        return found

    def forget(self, endpoint: str) -> None:
        """Drop what is known of an endpoint: the next question is asked of the endpoint,
        and no reading begun before this is kept."""
        with self._lock:
            self._known.pop(endpoint, None)
            self._floor[endpoint] = next(self._turns)
