"""Whether an endpoint may be used for a profile.

One rule: **an endpoint that serves more than a profile may have is not used
for that profile.** Not called through, and not put into a runtime's
configuration.

A runtime that is handed an endpoint and its credential can call everything the
endpoint answers, whatever list of tools it was shown. A gateway's group, a
client label and a filtered listing do not change that (ADR 0007). So the
surface of an endpoint is what it serves, and the only way to give a profile
less is an endpoint that serves less.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlsplit

from ..config.credentials import vault_held_back
from ..contracts.project import EffectivePolicy, EndpointBinding, ToolProfile
from ..contracts.tools import RESERVED_SERVER, canonical, reserved
from .endpoint import protected
from .rules import Classified, capabilities, granted, refusal, split

if TYPE_CHECKING:
    from .inventory import Described


@dataclass(frozen=True)
class Verdict:
    """What one endpoint is for one profile."""

    endpoint: str
    profile: ToolProfile
    #: The tools the profile gets from this endpoint. Empty when it is not usable.
    tools: tuple[Classified, ...] = ()
    #: Served, and no rule names it.
    unclassified: tuple[str, ...] = ()
    #: Served and classified, and not this profile's: name and reason.
    beyond: tuple[tuple[str, str], ...] = ()
    #: The router's own tools. An endpoint that serves them is nobody's.
    reserved: tuple[str, ...] = ()
    #: A gateway's own operations under a server's name (``contracts.tools.reserved``): what
    #: one reaches is named in its arguments. An endpoint that serves them is nobody's.
    operations: tuple[str, ...] = ()
    #: Classified as reads, and their server says they change something: two words, and
    #: the narrower counts (ADR 0026). Not given; an endpoint handed whole is nobody's.
    contradicted: tuple[str, ...] = ()
    #: Why the endpoint could not be asked what it serves, and which way it failed.
    unreachable: str | None = None
    failure: Literal["unauthenticated", "timeout", "unavailable"] | None = None
    #: Why the binding itself is not one that is used, whatever it serves.
    misbound: str | None = None
    #: The callers it answers and should turn away. Its tools are theirs too.
    exposed: tuple[str, ...] = ()
    #: The digest of what it listed when this was decided. ``None``: it was not asked.
    digest: str | None = None
    #: Reached through the router alone (``EndpointBinding.through_router``): judged tool by
    #: tool. What it serves beyond the profile is not offered and not called, and does not
    #: keep the rest from the profile.
    through: bool = False
    #: How the server described its tools in the inventory this was decided from, by the
    #: names it serves them by: what a listing hands on beside the tools (ADR 0026).
    described: Mapping[str, Described] = field(
        default_factory=lambda: MappingProxyType({}), compare=False, repr=False
    )

    @property
    def usable(self) -> bool:
        if self.through:
            return not (self.unreachable or self.misbound)
        return not (
            self.unclassified
            or self.beyond
            or self.reserved
            or self.operations
            or self.contradicted
            or self.unreachable
            or self.misbound
            or self.exposed
        )

    def problems(self, *, names: bool = True) -> list[str]:
        """Why the endpoint is not used for the profile.

        With the names of the tools it is about, for the operator who runs a
        check. Those names are the endpoint's own text: for anything a run or
        its model may read, ``names=False`` says how many and not which.
        """

        def which(listed: Iterable[str]) -> str:
            return f" ({_some(listed)})" if names else ""

        found = []
        if self.through:
            # What it serves beyond the profile is not this profile's, and is no problem.
            return [
                why
                for why in (
                    self.misbound,
                    self.unreachable
                    and f"it could not be asked what it serves: {self.unreachable}",
                )
                if why
            ]
        if self.misbound:
            found.append(self.misbound)
        if self.unreachable:
            found.append(f"it could not be asked what it serves: {self.unreachable}")
        found.extend(
            f"it does not refuse {who}: every process that reaches it has its tools, a run "
            "of another profile included"
            for who in self.exposed
        )
        if self.reserved:
            found.append(
                f"it serves the router's own tools{which(self.reserved)}: a runtime could "
                "follow, cancel or start tasks through it"
            )
        if self.operations:
            found.append(
                f"it serves a gateway's own operations{which(self.operations)}: a runtime could "
                "reach any tool behind it through them"
            )
        if self.contradicted:
            found.append(
                f"it serves {len(self.contradicted)} tool(s) classified as reads that their "
                f"server says change something{which(self.contradicted)}"
            )
        if self.unclassified:
            found.append(
                f"it serves {len(self.unclassified)} tool(s) no rule classifies"
                + which(self.unclassified)
            )
        if self.beyond:
            found.append(
                f"it serves {len(self.beyond)} tool(s) a {self.profile} may not have"
                f"{which(name for name, _ in self.beyond)}: {self.beyond[0][1]}"
            )
        return found


def _some(names: Iterable[str], limit: int = 5) -> str:
    listed = sorted(names)
    more = f" and {len(listed) - limit} more" if len(listed) > limit else ""
    return ", ".join(listed[:limit]) + more


_GROUP = re.compile(r"/groups/[^/]+/(mcp|sse)/?$")


def misbound(binding: EndpointBinding) -> str | None:
    """Why a binding is not used whatever its endpoint lists. ``None``: it can be judged.

    A gateway's group endpoint (``/groups/<name>/mcp``) shows a selection of
    what the gateway serves, under names the gateway's operator can change,
    and the credential that opens it opens the gateway's default endpoint
    with everything (ADR 0007). What is listed there is neither all that the
    credential reaches nor sure to be called what it is. So the default
    endpoint is what is bound and judged, and a gateway that serves more than
    a profile may have is given a stack of its own.
    """
    if binding.url is not None and _GROUP.search(urlsplit(binding.url).path):
        return (
            "it is a group endpoint of a gateway: its credential reaches everything the "
            "gateway serves at the default endpoint, and a group can show a tool under "
            "another name. Bind the gateway's default endpoint (/mcp)"
        )
    if vault_held_back(binding):
        # Its value would be in a server's environment or a client's configuration (ADR 0027).
        return (
            "its credential is a vault: reference, and a vault value is given to no program "
            "on this machine: only an endpoint reached through the router over HTTP has one"
        )
    if binding.through_router:
        if binding.url is not None and not protected(binding.url):
            # The person's tickets and documents come back over it.
            return "it is reached through the router over plain HTTP to another machine"
        return None
    if binding.transport != "stdio" and binding.credential is None:
        # Not a surface of the profiles it is bound for: a surface of everybody.
        return (
            "it is reached over the network and has no credential: every process that "
            "reaches its address has its tools, a run of another profile included"
        )
    return None


def names_of(binding: EndpointBinding, served: Iterable[str]) -> dict[str, str | None]:
    """Each served tool with its canonical name, or ``None`` when it has none.

    A direct endpoint is one server and says which: its tools are that server's.
    Any other endpoint is a gateway, which names tools ``<server>__<tool>``; a
    name that does not read that way belongs to no server the policy could mean.
    """
    if binding.server is not None:
        return {name: canonical(binding.server, name) for name in served}
    return {name: (name if split(name) else None) for name in served}


def judge(
    binding: EndpointBinding,
    served: Iterable[str],
    rules: Mapping[str, Classified],
    policy: EffectivePolicy,
    profile: ToolProfile,
    *,
    changes: Collection[str] = (),
) -> Verdict:
    """Hold what an endpoint serves against what a profile may have.

    ``changes``: the served names whose server says they change something. A
    rule's read is not given while its server says that, whatever the rule says.
    """
    wrong = misbound(binding)
    if wrong is not None:
        return Verdict(endpoint=binding.name, profile=profile, misbound=wrong)
    through = binding.through_router
    allowed = granted(rules, policy, profile, through=through)
    tools: list[Classified] = []
    unclassified: list[str] = []
    beyond: list[tuple[str, str]] = []
    kept: list[str] = []
    operations: list[str] = []
    contradicted: list[str] = []
    for shown, name in sorted(names_of(binding, served).items()):
        parts = split(name) if name is not None else None
        if parts is not None and parts[0] == RESERVED_SERVER:
            kept.append(shown)
        elif reserved(name if name is not None else shown):
            operations.append(shown)
        elif name is None or name not in rules:
            unclassified.append(shown)
        elif name not in allowed:
            beyond.append((shown, refusal(rules[name], policy, profile) or "not granted"))
        elif shown in changes:
            contradicted.append(shown)
        else:
            tools.append(allowed[name])
    verdict = Verdict(
        endpoint=binding.name,
        profile=profile,
        unclassified=tuple(unclassified),
        beyond=tuple(beyond),
        reserved=tuple(kept),
        operations=tuple(operations),
        contradicted=tuple(contradicted),
        through=through,
    )
    if not verdict.usable:
        return verdict
    return Verdict(
        endpoint=binding.name,
        profile=profile,
        tools=tuple(tools),
        unclassified=verdict.unclassified if through else (),
        beyond=verdict.beyond if through else (),
        reserved=verdict.reserved if through else (),
        operations=verdict.operations if through else (),
        contradicted=verdict.contradicted if through else (),
        through=through,
    )


def missing(
    verdicts: Iterable[Verdict],
    rules: Mapping[str, Classified],
    policy: EffectivePolicy,
    profile: ToolProfile,
    wanted: Collection[str] | None = None,
) -> dict[str, tuple[str, ...]]:
    """Capabilities no usable endpoint serves a tool for, each with the tools that would.

    Asked from the capabilities, not from the rules: of those a task needs
    (``wanted``), or of all the profile holds in the project. A capability
    with no tools beside it is one for which no rule classifies a tool this
    profile may have: there is nothing an endpoint could serve for it. A run
    that needs a capability named here cannot be given it, and is told so
    before it starts.
    """
    verdicts = list(verdicts)
    served = {tool.name for verdict in verdicts if verdict.usable for tool in verdict.tools}
    # An endpoint reached through the router gives what its broker may: a scoped read is
    # a rule for its capability too, there. So every tool a usable endpoint gives is among
    # the rules of its capability, and what it gives counts.
    through = any(verdict.through for verdict in verdicts)
    asked = capabilities(policy, profile) if wanted is None else frozenset(wanted)
    realized: dict[str, list[str]] = {capability: [] for capability in asked}
    for name, rule in granted(rules, policy, profile, through=through).items():
        if rule.capability in realized:
            realized[rule.capability].append(name)
    return {
        capability: tuple(sorted(names))
        for capability, names in sorted(realized.items())
        if not served & set(names)
    }
