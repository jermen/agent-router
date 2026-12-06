"""What a Terraform plan changes, counted by the router from the plan itself (ADR 0020).

The plan is the JSON ``terraform show -json <plan file>`` writes, of format
1.x (HashiCorp's "JSON Output Format"). Anything else is no plan, and nothing
is counted from it: the same command's output for a state, which has no
``planned_values``; a format of another major version; a document without
what every plan holds (the Terraform version, the configuration and its root
module, the root module of the planned values, and the flags ``errored``,
``applyable`` and ``complete``, which Terraform 1.9.8 writes into every plan);
a field or a module of another type than the format gives it; JSON with a
constant that is no JSON (``NaN``).

Only the planned changes of resources and the provider actions the plan
invokes count. Drift the plan merely reports (``resource_drift``) is no change
of the patch. A change's actions are read as the sequence Terraform writes:
``no-op``, ``create``, ``read`` and ``update`` keep the resource; the two
orders of ``delete`` and ``create``, and ``create`` then ``forget``, replace
it. Every other sequence is destructive (``delete``, ``forget``, and any the
router does not know): what is not known to keep a resource is not known to
keep it. Every provider action the plan invokes
(``action_invocations``) counts as destructive too: what it does is the
provider's, outside any resource's state, so the change goes to a person. A
plan that is not whole (an error, a deferred change or action, ``complete``
false) is no plan.

A plan that marks any value sensitive is ``sensitive``: Terraform writes the
value in clear text beside its mark, so the plan is shown to no model.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

#: The action sequences that keep the resource they touch, as Terraform writes them.
KEEPING = frozenset({("no-op",), ("create",), ("read",), ("update",)})
#: Those that replace it: a new one is made and the old one removed (or forgotten).
REPLACING = frozenset({("delete", "create"), ("create", "delete"), ("create", "forget")})
#: The major version of the format this reads; a minor version only adds.
_FORMAT = re.compile(r"1\.[0-9]{1,6}")
#: Where the format marks a value sensitive: ``sensitive``, ``sensitive_values`` and every
#: ``<something>_sensitive`` (of a change, a state's values, an output, a variable, the
#: configuration of a provider action).
_MARKS = frozenset({"sensitive_values", "sensitive"})


class Unreadable(ValueError):
    """The bytes are not a whole plan. The message never quotes them."""


@dataclass(frozen=True)
class Counted:
    """How many resources a plan removes or replaces, and how many of them it recreates.

    ``destructive`` includes every provider action the plan invokes
    (``actions``). ``sensitive``: the plan marks a value sensitive.
    """

    destructive: int
    replacements: int
    actions: int = 0
    sensitive: bool = False


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found: dict[str, Any] = {}
    for key, value in pairs:
        if key in found:
            # Two values for one name: which one a reader takes is not known.
            raise Unreadable("the plan names a key twice")
        found[key] = value
    return found


def _flag(document: dict[str, Any], key: str) -> bool:
    """A flag Terraform writes into every plan (1.9.8 does): absent, the plan is not whole."""
    value = document.get(key)
    if not isinstance(value, bool):
        raise Unreadable(f"the plan's '{key}' is not true or false")
    return value


def _module(module: Any, where: str) -> None:
    """A module of planned values or of a state: an object, whose resources and child modules
    are lists of objects, each resource naming its address."""
    if not isinstance(module, dict):
        raise Unreadable(f"the plan's {where} is not a module")
    resources = module.get("resources", [])
    if not isinstance(resources, list) or not all(
        isinstance(one, dict) and isinstance(one.get("address"), str) for one in resources
    ):
        raise Unreadable(f"the resources of the plan's {where} are not a list of resources")
    children = module.get("child_modules", [])
    if not isinstance(children, list):
        raise Unreadable(f"the child modules of the plan's {where} are not a list")
    for child in children:
        _module(child, where)


def _list(document: dict[str, Any], key: str) -> list[Any]:
    value = document.get(key, [])
    if not isinstance(value, list):
        raise Unreadable(f"the plan's '{key}' is not a list")
    return value


def _marked(value: Any) -> bool:
    """Whether a mark of sensitivity is anywhere in a value: a ``true`` at any depth."""
    pending = [value]
    while pending:
        one = pending.pop()
        if one is True:
            return True
        if isinstance(one, dict):
            pending.extend(one.values())
        elif isinstance(one, list):
            pending.extend(one)
    return False


def marks_sensitive(document: Any) -> bool:
    """Whether a decoded plan marks any value sensitive, wherever the mark is.

    A name of the format's marks anywhere counts, also as the name of a
    resource's attribute: a plan is shown to a model only when it is certainly
    without one.
    """
    pending = [document]
    while pending:
        one = pending.pop()
        if isinstance(one, dict):
            for key, value in one.items():
                if (key in _MARKS or key.endswith("_sensitive")) and _marked(value):
                    return True
                pending.append(value)
        elif isinstance(one, list):
            pending.extend(one)
    return False


def _constant(name: str) -> Any:
    raise Unreadable("the plan holds a constant that is no JSON")


def _actions(body: Any) -> tuple[str, ...]:
    """The actions of a change, in order. Raises ``Unreadable`` when it names none."""
    actions = body.get("actions") if isinstance(body, dict) else None
    if (
        not isinstance(actions, list)
        or not actions
        or not all(isinstance(action, str) for action in actions)
    ):
        raise Unreadable("a change of the plan names no actions")
    return tuple(actions)


def count(plan: bytes) -> Counted:
    """Count a plan's destructive changes. Raises ``Unreadable`` for anything but a whole plan."""
    try:
        document = json.loads(
            plan.decode("utf-8"), object_pairs_hook=_object, parse_constant=_constant
        )
    except Unreadable:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise Unreadable("the plan is not JSON") from None
    if not isinstance(document, dict):
        raise Unreadable("the document is not a Terraform plan")
    version = document.get("format_version")
    if not isinstance(version, str) or not _FORMAT.fullmatch(version):
        raise Unreadable("the document is not a Terraform plan of format 1")
    planned = document.get("planned_values")
    if not isinstance(planned, dict):
        raise Unreadable("the document has no planned values: it is no plan (a state is not one)")
    configuration = document.get("configuration")
    if (
        not isinstance(document.get("terraform_version"), str)
        or not isinstance(configuration, dict)
        or not isinstance(configuration.get("root_module"), dict)
        or not isinstance(planned.get("root_module"), dict)
    ):
        raise Unreadable("the plan lacks what every plan holds: its version, configuration or root")
    _module(planned["root_module"], "planned values")
    prior = document.get("prior_state")
    if prior is not None:
        values = prior.get("values") if isinstance(prior, dict) else None
        if not isinstance(values, dict):
            raise Unreadable("the plan's prior state has no values")
        if "root_module" in values:
            _module(values["root_module"], "prior state")
    if _flag(document, "errored"):
        raise Unreadable("the plan ended in an error")
    _flag(document, "applyable")
    if (
        not _flag(document, "complete")
        or _list(document, "deferred_changes")
        or _list(document, "deferred_action_invocations")
    ):
        raise Unreadable("the plan is not complete: some changes are deferred")
    for drift in _list(document, "resource_drift"):
        _actions(drift.get("change") if isinstance(drift, dict) else None)
    outputs = document.get("output_changes", {})
    if not isinstance(outputs, dict):
        raise Unreadable("the plan's output changes are not an object")
    for output in outputs.values():
        _actions(output)
    destructive = replacements = 0
    for change in _list(document, "resource_changes"):
        if not isinstance(change, dict) or not isinstance(change.get("address"), str):
            raise Unreadable("a resource change of the plan names no resource")
        actions = _actions(change.get("change"))
        if actions in KEEPING:
            continue
        destructive += 1
        if actions in REPLACING:
            replacements += 1
    invoked = _list(document, "action_invocations")
    if not all(isinstance(one, dict) for one in invoked):
        raise Unreadable("an action invocation of the plan is not an object")
    return Counted(
        destructive=destructive + len(invoked),
        replacements=replacements,
        actions=len(invoked),
        sensitive=marks_sensitive(document),
    )
