"""Whether an installation's endpoints are what the policy takes them for.

Asked of the endpoints themselves, with the credentials that are bound, and
changing nothing: an endpoint is connected to and asked what it lists. No
tool of a server is called. A gateway with deferred discovery lists through
its own ``search_tools``, and that one is called, with an empty query, as
the way such a gateway is asked what it serves.

The decision about each endpoint and profile is not made here. It is the one
a call through the router and a native client's configuration go by
(``admission``), with the same evidence, so what this check calls unusable
is not used and what it calls usable is:

* whether the binding is one that is used at all (not a gateway's group
  endpoint, not an address without a credential);
* whether its credential can be read and opens no other endpoint: two
  endpoints that one value opens are one surface, and neither is used. Every
  credential is read once, before anything is asked, and the whole check is
  made with that reading. While one of them cannot be read, no endpoint with
  a credential is known to be opened by another value than that one, and
  none is used;
* whether it can be asked, and lists its tools whole and each once;
* over HTTP, whether it turns away a caller without a credential and one
  with a made-up credential. An endpoint that answers either is every local
  process's, a run of another profile included;
* whether it serves only what the profile may have (``surface``): one tool
  too many and the endpoint is not used. The router's own tools are always
  too many.

And across the endpoints: a capability of a profile that no usable endpoint
serves a tool for is missing, and one for which no rule classifies a tool is
said apart. A run that needs either is told before it starts.

Resources, resource templates and prompts are counted and said (``notes``).
No rule classifies them and the router reads none. A runtime that is given
the endpoint can read them, so an operator who binds an endpoint for a
profile is told that they are there, and told when an endpoint announces
them and did not list them: how many there are is then not known.

**What is not shown.** A credential is sent to the endpoint it is bound to
and to no other one. That an endpoint turns away a made-up credential shows
that it checks one. That it turns away every value but its own, another
endpoint's included, is not tried, because trying it means presenting one
endpoint's credential to another: it rests on the endpoint comparing what it
is given with its one token, which a GridCTL gateway with bearer
authentication does.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime

from ..config.credentials import Secret
from ..contracts.project import EffectivePolicy, EndpointBinding, ToolProfile
from .admission import Admission, Terms
from .inventory import Inventories, Inventory
from .rules import Classified
from .surface import Verdict, missing

PROFILES: tuple[ToolProfile, ...] = ("router", "planner", "reviewer", "worker")


@dataclass(frozen=True)
class Checked:
    """One endpoint as it was found."""

    binding: EndpointBinding
    inventory: Inventory | None
    #: For each profile the endpoint is bound for.
    verdicts: dict[ToolProfile, Verdict]
    #: What an operator should know of it and what stops nothing.
    notes: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return all(verdict.usable for verdict in self.verdicts.values())


@dataclass(frozen=True)
class Report:
    endpoints: tuple[Checked, ...]
    #: Per profile: capabilities no usable endpoint serves, with the tools that
    #: would. No tools: no rule classifies one the profile may have.
    missing: dict[ToolProfile, dict[str, tuple[str, ...]]] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return all(checked.ok for checked in self.endpoints)


def _beside(inventory: Inventory) -> list[str]:
    """What an endpoint offers beside its tools: each kind said once, as a count or as unknown."""
    counted = {"resources": inventory.resources, "prompts": inventory.prompts}
    known = [
        f"{number} {kind[:-1]}(s)"
        for kind, number in counted.items()
        if number and kind not in inventory.unlisted
    ]
    notes: list[str] = []
    if known:
        notes.append(
            f"it also offers {' and '.join(known)}. No rule classifies those: the router "
            "reads none, and a runtime that is given the endpoint can read them all"
        )
    if inventory.unlisted:
        notes.append(
            f"it announces {' and '.join(inventory.unlisted)} and did not list them: how "
            "many a runtime that is given the endpoint can read is not known"
        )
    return notes


async def check(
    policy: EffectivePolicy,
    rules: Mapping[str, Classified],
    bindings: Sequence[EndpointBinding],
    secret: Callable[[EndpointBinding], Secret | None],
    clock: Callable[[], datetime],
    *,
    timeout: float = 30.0,
) -> Report:
    """Ask every bound endpoint, and hold what it serves against what its profiles may have.

    ``secret`` raises ``CredentialError`` for a credential that is not there.
    Such an endpoint is reported as one that could not be asked.
    """
    admission = Admission(lambda: bindings, Inventories(clock, timeout=timeout), secret)
    terms, seen = Terms(policy, rules), admission.look()
    found: list[Checked] = []
    for binding in seen.endpoints:
        verdicts = {
            profile: await admission.verdict(binding, profile, terms, seen)
            for profile in binding.profiles
        }
        inventory = (
            await admission.inventory(binding, seen)
            if any(verdict.digest is not None for verdict in verdicts.values())
            else None
        )
        notes: list[str] = []
        if inventory is not None and binding.server is None and "/" in (inventory.announced or ""):
            notes.append(
                f"it calls itself {inventory.announced!r}, as a group endpoint of a GridCTL "
                "gateway does ('<gateway>/<group>'). If it is one, however it is reached: its "
                "credential opens the gateway's default endpoint with everything the gateway "
                "serves, and it is not one profile's surface (ADR 0007)"
            )
        if inventory is not None:
            notes.extend(_beside(inventory))
        found.append(Checked(binding, inventory, verdicts, tuple(notes)))
    lacking: dict[ToolProfile, dict[str, tuple[str, ...]]] = {}
    for profile in PROFILES:
        verdicts_of = [
            checked.verdicts[profile] for checked in found if profile in checked.verdicts
        ]
        gaps = missing(verdicts_of, rules, policy, profile)
        if gaps:
            lacking[profile] = gaps
    return Report(tuple(found), lacking)


def lines(report: Report) -> list[str]:
    """A report for a person: one line per endpoint and profile, and what is wrong below it."""
    said: list[str] = []
    for checked in report.endpoints:
        binding = checked.binding
        what = f"server {binding.server}" if binding.server else "gateway"
        about = ""
        if checked.inventory is not None:
            listing = "deferred discovery, " if checked.inventory.deferred else ""
            about = f", {listing}{len(checked.inventory.served)} tool(s)"
            if checked.inventory.announced:
                about += f", calls itself {checked.inventory.announced!r}"
        said.append(f"{binding.name} ({what}, {binding.transport}{about})")
        for profile, verdict in checked.verdicts.items():
            if verdict.usable:
                said.append(f"  {profile:<9} ok: {len(verdict.tools)} tool(s)")
            else:
                said.append(f"  {profile:<9} NOT USED: {'; '.join(verdict.problems())}")
        said.extend(f"  note: {note}" for note in checked.notes)
    for profile, gaps in report.missing.items():
        for capability, tools in gaps.items():
            if tools:
                said.append(
                    f"{profile}: no usable endpoint serves capability '{capability}' "
                    f"({', '.join(tools[:5])}{' ...' if len(tools) > 5 else ''})"
                )
        unruled = sorted(capability for capability, tools in gaps.items() if not tools)
        if unruled:
            # What a runtime does with tools of its own (its editor, its shell) is
            # not decided here, and many a capability is about just that.
            said.append(
                f"{profile}: no rule classifies an MCP tool a {profile} may have for: "
                f"{', '.join(unruled)}"
            )
    return said
