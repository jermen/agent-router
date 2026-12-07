"""Whether an endpoint is used for a profile now: one decision, asked the same way by everyone.

The check an operator runs (``conformance``), a call through the router
(``Broker``) and the configuration a native client is started with
(``projection``) all ask here, with the same evidence. An endpoint that the
check calls unusable is not called through and not handed out, and the other
way round.

What the decision rests on, in the order it is asked:

1. **What is bound, and each endpoint's credential, read once** (``Seen``).
   A decision begins with one reading of the machine's bindings and of every
   endpoint's credential, and everything after it uses that reading: the
   comparison between endpoints, the question of what an endpoint serves, and
   the call or the configuration the decision ends in. A credential that is
   exchanged while a decision is made is the next decision's.
2. **The binding** (``surface.misbound``): a group endpoint of a gateway, or
   an address without a credential, is not used and not asked.
3. **Its credential's value.** Two endpoints that one value opens are one
   surface, whatever they are bound for, and neither is used. A value that
   cannot be read is an endpoint that cannot be asked. And while the
   credential of any other endpoint cannot be read, whether that one is
   opened by the same value is not known: no endpoint with a credential is
   used until it is.
4. **What it serves and whom it answers** (``Inventory``), read with that
   credential and kept for a few minutes.
5. **The terms of the moment** (``Terms``): the policy a run goes on under and
   the classification in force, asked for at every decision. An operator who
   takes a tool or a capability away has taken it from the next call.

The bindings are asked for at every decision too (``Admission`` is given a
way to read them, not a copy): whoever holds the runs reloads the machine's
configuration, and an endpoint that was taken out of it is in no decision
after that.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets as random
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from types import MappingProxyType

from ..config.credentials import Secret, own
from ..contracts.project import EffectivePolicy, EndpointBinding, ToolProfile
from .endpoint import EndpointError
from .inventory import Inventories, Inventory
from .rules import Classified
from .surface import Verdict, judge, misbound

_UNREAD = "the credential bound to the endpoint could not be read"


@dataclass(frozen=True)
class Terms:
    """What the tool calls of a run are decided by at one moment.

    Made by whoever holds the run (a supervisor) each time it is asked for:
    the policy as it was last restricted and the classification the operator
    still stands by. ``admitted`` is ``False`` once the run has ended or
    today's documents no longer admit it: nothing is called for it after that.
    """

    policy: EffectivePolicy
    rules: Mapping[str, Classified]
    admitted: bool = True


@dataclass(frozen=True)
class Seen:
    """The endpoints of a machine and the credential of each, read once at one moment.

    What one decision rests on from its first check to the call it ends in.
    It holds values: it is made for a decision, used and dropped, and is not
    kept, written or shown.
    """

    endpoints: tuple[EndpointBinding, ...]
    #: Endpoints whose credential could not be read. Named, with nothing of why.
    unread: frozenset[str]
    _values: Mapping[str, Secret | None] = field(repr=False, compare=False)
    _key: bytes = field(repr=False, compare=False)

    def bound(self, profile: ToolProfile) -> tuple[EndpointBinding, ...]:
        """The endpoints of a profile, in the order they are bound."""
        return tuple(binding for binding in self.endpoints if profile in binding.profiles)

    def holds(self, binding: EndpointBinding) -> bool:
        """Whether an endpoint is bound, and bound this way, in what was read."""
        return any(one.name == binding.name and one == binding for one in self.endpoints)

    def secret(self, binding: EndpointBinding) -> Secret | None:
        """The credential the decision is made with. Raises ``EndpointError`` when there is none.

        The reference is the operator's own word and stays where the operator
        reads it: what is said here names no reference and no value.
        """
        if binding.name in self.unread or not self.holds(binding):
            raise EndpointError("unavailable", _UNREAD)
        return self._values[binding.name]

    def generation(self, binding: EndpointBinding) -> str:
        """A mark of the credential's value that says nothing of the value.

        Two readings give the same mark exactly when they read the same
        value. The key is this process's own and made when it started: a
        mark means something to the ``Admission`` that made it and to nobody
        else, and after a restart no earlier mark is equal to anything.
        """
        value = self.secret(binding)
        if value is None:
            return "none"
        return hmac.new(self._key, value.reveal().encode(), hashlib.sha256).hexdigest()

    def same(self, binding: EndpointBinding) -> str | None:
        """Another endpoint that this endpoint's credential value opens, if there is one."""
        mine = self._values.get(binding.name)
        if mine is None:
            return None
        for other in self.endpoints:
            theirs = self._values.get(other.name)
            if other.name == binding.name or theirs is None:
                continue
            if hmac.compare_digest(theirs.reveal().encode(), mine.reveal().encode()):
                return other.name
        return None

    def unknown(self, binding: EndpointBinding) -> int:
        """How many other endpoints have a credential that could not be compared with this one."""
        return len(self.unread - {binding.name})


class Admission:
    """The endpoints of a machine, each judged for a profile when it is asked about.

    ``endpoints`` reads what is bound now and ``secret`` resolves one
    endpoint's credential now. Both are asked once for a decision (``look``).

    ``secret`` is asked only about an endpoint whose binding names a
    credential, and what it does is read one way: it gives the value, or the
    credential was not read. Whatever it raises, an answer of nothing, a
    credential with nothing in it, one that cannot be read out or written as
    UTF-8 and an answer that is no credential are the second. What it gives
    is read out once, into a value of the router's own (``credentials.own``):
    a decision does not go on with an object of the resolver's that may say
    something else the next time. A store that is away, a file that cannot
    be opened and a resolver with a mistake in it all end as an endpoint that
    is not used and a refusal that is on record, and never as a call without
    one.
    """

    def __init__(
        self,
        endpoints: Callable[[], Sequence[EndpointBinding]],
        inventories: Inventories,
        secret: Callable[[EndpointBinding], Secret | None],
    ) -> None:
        self._endpoints = endpoints
        self._inventories = inventories
        self._secret = secret
        self._key = random.token_bytes(32)

    def bound(self, profile: ToolProfile) -> tuple[str, ...]:
        """The names of the endpoints bound for a profile now. No credential is read."""
        return tuple(one.name for one in self._endpoints() if profile in one.profiles)

    def look(self, terms: Terms | None = None) -> Seen:
        """What is bound now, and every endpoint's credential, each read once.

        For a run that is not admitted any more (``terms``) no credential is
        read: nothing is decided with one, and a store is not asked on behalf
        of a run that gets nothing. Every endpoint is then one whose
        credential was not read.
        """
        endpoints = tuple(self._endpoints())
        if terms is not None and not terms.admitted:
            return Seen(endpoints, frozenset(one.name for one in endpoints), {}, self._key)
        values: dict[str, Secret | None] = {}
        unread: set[str] = set()
        for binding in endpoints:
            if binding.credential is None or misbound(binding) is not None:
                # Nothing to read, and nobody is asked for it. The credential of an endpoint
                # that is not used (``misbound``: a vault value that would be given to
                # another program, a plain connection to another machine) is not read at
                # all, and no vault program is run for nothing.
                values[binding.name] = None
                continue
            try:
                # Read from what the resolver gave, once, into a value of the router's
                # own: whatever that reading does but give a text is not read either.
                value = own(self._secret(binding))
            except Exception:
                # Not ``BaseException``: a cancellation is the caller's and goes on.
                value = None
            if value is None:
                # Nothing, a value that is none, and something that is no credential.
                unread.add(binding.name)
                # What it served with a credential that is gone says nothing now.
                self._inventories.forget(binding.name)
            else:
                values[binding.name] = value
        return Seen(endpoints, frozenset(unread), values, self._key)

    def forget(self, endpoint: str) -> None:
        """Drop what is known of an endpoint: the next decision asks the endpoint again."""
        self._inventories.forget(endpoint)

    async def inventory(self, binding: EndpointBinding, seen: Seen) -> Inventory | None:
        """What is known of an endpoint that can be asked. ``None``: it is not asked."""
        if misbound(binding) is not None:
            return None
        try:
            return await self._inventories.of(binding, seen.secret(binding))
        except EndpointError:
            return None

    async def verdict(
        self, binding: EndpointBinding, profile: ToolProfile, terms: Terms, seen: Seen
    ) -> Verdict:
        """What an endpoint is for a profile now, by what it serves and whom it answers now.

        ``seen`` is the reading the whole decision is made with. Whoever goes
        on to call the endpoint or to hand it out takes the credential from
        the same one (``Seen.secret``).
        """

        def no(**why: object) -> Verdict:
            return Verdict(endpoint=binding.name, profile=profile, **why)  # type: ignore[arg-type]

        if not terms.admitted:
            return no(misbound="the run is not admitted any more: nothing is called for it")
        if not seen.holds(binding):
            return no(misbound="it is not bound this way any more")
        wrong = misbound(binding)
        if wrong is not None:
            # Not asked either: a credential is not sent to an endpoint that is not used.
            return no(misbound=wrong)
        try:
            own = seen.secret(binding)
        except EndpointError as error:
            return no(unreachable=str(error), failure=error.outcome)
        if own is not None:
            same = seen.same(binding)
            if same is not None:
                return no(
                    misbound=f"it is opened by the same credential value as endpoint '{same}': "
                    "the two are one surface, whatever they are bound for"
                )
            unknown = seen.unknown(binding)
            if unknown:
                # Not known to be another value is not known to be another surface.
                return no(
                    unreachable=f"the credential of {unknown} other endpoint(s) could not be "
                    "read, so whether one of them is opened by this endpoint's credential is "
                    "not known",
                    failure="unavailable",
                )
        try:
            found = await self._inventories.of(binding, own)
        except EndpointError as error:
            return no(unreachable=str(error), failure=error.outcome)
        if found.twice:
            # Which of two tools of one name a call reaches is the server's choice.
            # Said as a count: a name is the server's text, and this is read by a model.
            return no(
                unreachable=f"it lists {len(found.twice)} tool name(s) more than once",
                failure="unavailable",
                digest=found.digest,
            )
        if found.answers and not binding.through_router:
            # Not a surface anybody is handed: whom else it answers takes nothing from the
            # calls the broker holds one by one (ADR 0026).
            return no(exposed=found.answers, digest=found.digest)
        # One inventory decides it all: what is listed, what is called, which endpoint
        # a call goes to, what a client is handed and what is missing (ADR 0026).
        changes = frozenset(name for name, about in found.described.items() if about.changes)
        judged = judge(binding, found.served, terms.rules, terms.policy, profile, changes=changes)
        return replace(
            judged, digest=found.digest, described=MappingProxyType(dict(found.described))
        )
