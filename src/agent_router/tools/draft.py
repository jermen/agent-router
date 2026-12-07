"""Rules drafted from what an endpoint's servers say of their tools, for the operator (ADR 0026).

The operator classifies tools, and nobody else does (ADR 0012): a tool is
called only under a rule of the trusted policy. Writing a rule for each read
of a Jira or OpenViking server by hand is most of the setup a person's own
sources need. So ``agent-router tools draft`` asks an endpoint what it serves
and prints a rule for the tools its servers mark as reads (``readOnlyHint``,
and not ``destructiveHint``), grouped by server, for one capability.

What is printed is a draft. A hint is the server's claim, and nothing here
takes it for the operator's: the rules count once the operator has read them
and put them into the trusted policy, where they are pinned and versioned as
any rule is. A tool a server later marks otherwise keeps the rule it was
given until the operator changes it. The router's own tools, a gateway's
meta-tools and a tool without the hint are never drafted, and are named so
the operator knows what was left out.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

import yaml
from pydantic import ValidationError

from ..contracts.project import EndpointBinding
from ..contracts.tools import ToolRule, canonical
from .inventory import Inventory
from .rules import split


@dataclass(frozen=True)
class Draft:
    """Rules for the reads an endpoint's servers claim, and what was left out."""

    rules: tuple[ToolRule, ...]
    #: Served and not drafted: its server does not say it only reads, or it is the
    #: router's own, or it is no tool of a server.
    left: tuple[str, ...]


def draft(binding: EndpointBinding, inventory: Inventory, capability: str) -> Draft:
    """Rules of ``capability`` for every tool the endpoint's servers say only reads."""
    # A capability that is no rule's is the operator's mistake, said as such, not a reason
    # to leave every tool out.
    ToolRule(capability=capability, server="probe", tools=("probe",), effect="read")
    reads: dict[str, list[str]] = {}
    left: list[str] = []
    for shown in inventory.served:
        name = canonical(binding.server, shown) if binding.server is not None else shown
        parts = split(name)
        about = inventory.described.get(shown)
        if parts is None or about is None or not about.reads:
            left.append(shown)
            continue
        try:
            # What no rule may name (the router's own, a gateway's own operation) and a name
            # a rule cannot hold (too long, odd characters) are left out, not the draft.
            ToolRule(capability=capability, server=parts[0], tools=(parts[1],), effect="read")
        except ValidationError:
            left.append(shown)
            continue
        reads.setdefault(parts[0], []).append(parts[1])
    rules = tuple(
        ToolRule(capability=capability, server=server, tools=tuple(sorted(tools)), effect="read")
        for server, tools in sorted(reads.items())
    )
    return Draft(rules, tuple(sorted(left)))


def text(drafted: Draft) -> str:
    """The draft as YAML for ``tools:`` of the trusted policy, with what it left out.

    The rules are written by the YAML emitter, so that they read back as the
    very rules drafted (a tool named ``on`` or ``123`` stays a name). What was
    left out is the endpoint's own text: each name is one comment line, quoted
    and escaped, so that none of it is read as YAML.
    """
    lines = [
        "# Drafted from what the servers say of their tools: their own claim. Read each one",
        "# before it goes into the trusted policy (tools:). Nothing is called until it is there.",
        "# A read of one Jira issue or OpenViking document needs its scope (scope: {kind: jira,",
        "# argument: issueIdOrKey}); a search of every one, a scope of its kind alone.",
    ]
    body = [rule.model_dump(mode="json", exclude_none=True) for rule in drafted.rules]
    # No rule is an empty list, which reads back as one, not as nothing.
    lines.append(yaml.safe_dump(body, sort_keys=False, allow_unicode=False).rstrip("\n"))
    if drafted.left:
        lines.append(f"# Not drafted ({len(drafted.left)}): no read-only hint, or not a server's:")
        lines += [f"#   {json.dumps(name)}" for name in drafted.left]
    return "\n".join(lines) + "\n"
