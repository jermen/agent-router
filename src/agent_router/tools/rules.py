"""Which tools a profile may be given.

Three things decide it, and none of them is said by a model, a client or a
server:

* the operator's classification of the tool (``TrustedPolicy.tools``), as the
  run was pinned to it and as far as the operator still stands by it today;
* the capabilities of the profile in the project (``EffectivePolicy``);
* what a profile may do at most, whatever a rule says (``PROFILE_EFFECTS``).

A tool that no rule names is given to nobody.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from ..contracts.project import PROFILE_EFFECTS, EffectivePolicy, ToolProfile, TrustedPolicy
from ..contracts.tools import SEPARATOR, ArgumentScope, Effect, canonical


@dataclass(frozen=True)
class Classified:
    """One tool as the operator classified it."""

    server: str
    tool: str
    capability: str
    effect: Effect
    scope: ArgumentScope | None = None

    @property
    def name(self) -> str:
        """The one name of the tool across endpoints."""
        return canonical(self.server, self.tool)


def split(name: str) -> tuple[str, str] | None:
    """A canonical name as its server and its tool. ``None``: it is not one.

    A server's name holds no separator, so the first one ends it. A tool's own
    name may hold more.
    """
    server, found, tool = name.partition(SEPARATOR)
    return (server, tool) if found and server and tool else None


def classification(trusted: TrustedPolicy) -> dict[str, Classified]:
    """Every tool the operator classified, by its canonical name."""
    return {
        canonical(rule.server, tool): Classified(
            rule.server, tool, rule.capability, rule.effect, rule.scope
        )
        for rule in trusted.tools
        for tool in rule.tools
    }


def in_force(pinned: TrustedPolicy, today: TrustedPolicy | None = None) -> dict[str, Classified]:
    """The classification a run goes by.

    A run is pinned to the trusted policy it was accepted under. The operator's
    policy of today can take from it and never give: a tool counts only while
    today's policy classifies it word for word as the pinned one did. A tool
    that was reclassified since, from a read to a write for one, is in force
    under neither classification until the run ends.
    """
    rules = classification(pinned)
    if today is None:
        return rules
    now = classification(today)
    return {name: rule for name, rule in rules.items() if now.get(name) == rule}


def capabilities(policy: EffectivePolicy, profile: ToolProfile) -> frozenset[str]:
    """The capabilities a profile holds in a project.

    The router's own reads are bounded by the project's capabilities and by its
    sources. A child profile has the part the operator and the project left it.
    """
    if profile == "router":
        return frozenset(policy.allowed_capabilities)
    return frozenset(policy.capabilities_of(profile))


def refusal(
    rule: Classified, policy: EffectivePolicy, profile: ToolProfile, *, through: bool = False
) -> str | None:
    """Why a profile is not given a classified tool. ``None``: it is given it.

    ``through``: the tool is called through the router's broker, which holds each call
    against the project's grant, and is never handed to a runtime (ADR 0026).
    """
    if rule.effect not in PROFILE_EFFECTS[profile]:
        return f"a {profile} is given no tool that is '{rule.effect}'"
    if rule.capability not in capabilities(policy, profile):
        return f"the {profile} of this project does not have capability '{rule.capability}'"
    if rule.scope is not None and profile != "router" and not through:
        # The grant bounds which tickets and which documents a project reads.
        # Only the router can hold a call against it, argument by argument, so
        # such a tool is never handed to a runtime that calls it on its own.
        return "a tool that reads by the project's grant is called by the router only"
    return None


def granted(
    rules: Mapping[str, Classified],
    policy: EffectivePolicy,
    profile: ToolProfile,
    *,
    through: bool = False,
) -> dict[str, Classified]:
    """The tools a profile may be given in a project, by their canonical names."""
    return {
        name: rule
        for name, rule in rules.items()
        if refusal(rule, policy, profile, through=through) is None
    }
