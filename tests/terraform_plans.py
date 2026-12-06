"""Terraform's own plans, for every test that needs one (``tests/data/terraform/README.md``).

A plan a test needs is Terraform 1.9.8's plan without changes, given the
resource changes and top-level fields the test is about: what the router
requires of a whole plan is there unless a test takes it away.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

TERRAFORM = Path(__file__).resolve().parent / "data" / "terraform"


def real(name: str) -> bytes:
    """What Terraform 1.9.8 wrote, byte for byte."""
    return (TERRAFORM / name).read_bytes()


def plan(*actions: list[str], resource: str = "terraform_data", **top: Any) -> bytes:
    """Terraform's own plan without changes, given these changes and these top-level fields.

    Each change is the plan's own resource change, under the address
    ``<resource>.r<index>``, with the given actions.
    """
    document = json.loads(real("plan-no-change.json"))
    [own] = document["resource_changes"]
    document["resource_changes"] = [
        {
            **own,
            "address": f"{resource}.r{index}",
            "type": resource,
            "name": f"r{index}",
            "change": {**own["change"], "actions": one},
        }
        for index, one in enumerate(actions)
    ]
    document.update(top)
    return json.dumps(document).encode()
