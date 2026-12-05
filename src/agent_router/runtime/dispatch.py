"""One dispatch: whether it may happen, where its client is, and its run.

The router asks the rules before a dispatch (``RunConfiguration.dispatch_refusal``)
and the gate asks them again of what a run recorded. This is the way to an
adapter, and it asks them once more, immediately before anything is started:
a task's text reaches a client only when the model may receive data of the
task's sensitivity in the run's use mode, is qualified for the work and, when
it takes over from another model, is a step the operator registered and the
person agreed to pay for. A refusal starts nothing and is a run that failed
with ``policy_denied``, not an error of the caller.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType

from ..config.credentials import Secret
from ..contracts.base import RiskLevel, Sensitivity
from ..contracts.dispatch import DispatchTerms
from ..contracts.project import LocalBindings
from ..contracts.registry import ModelEntry
from ..contracts.run import NormalizedError
from .base import Adapter, Outcome, Progress, Seat, Task, error, finished
from .claude_code import ClaudeCode
from .codex import Codex

#: The adapters that start a vendor's client, by the name a registry entry gives.
ADAPTERS: Mapping[str, Callable[[], Adapter]] = MappingProxyType(
    {"claude-code": ClaudeCode, "codex": Codex}
)


def seat(entry: ModelEntry, bindings: LocalBindings, key: Secret | None = None) -> Seat | str:
    """Where and as whom a model runs on this machine, or why it cannot.

    The client is the one the bindings name for the entry's adapter. A
    subscription runs on the login bound under the account, adapter, tenant
    and credential the entry names, and on no other; a key is the caller's to
    resolve, for this one dispatch.
    """
    client = next(
        (one for one in bindings.runtimes if one.runtime_adapter == entry.runtime_adapter), None
    )
    if client is None:
        return f"no client of {entry.runtime_adapter} is bound on this machine"
    if entry.auth.mode != "native_subscription":
        return Seat(entry=entry, program=Path(client.program), key=key)
    account = next(
        (
            one
            for one in bindings.accounts
            if (one.name, one.runtime_adapter, one.tenant, one.credential)
            == (entry.account, entry.runtime_adapter, entry.tenant, entry.auth.credential)
        ),
        None,
    )
    if account is None:
        return f"the login of model '{entry.id}' is not bound on this machine"
    return Seat(entry=entry, program=Path(client.program), account=account)


@dataclass(frozen=True)
class Asked:
    """What a dispatch is judged by beyond its run: the data, the work and what it replaces."""

    #: The sensitivity of everything the child is told.
    sensitivity: Sensitivity
    risk: RiskLevel | None = None
    task_class: str | None = None
    #: The model whose failed attempt this dispatch takes over, if it is a fallback.
    replaces: str | None = None
    #: Whether the request stated a budget, which a step to a paid model needs.
    consent: bool = False


def dispatch(
    terms: DispatchTerms,
    found: Seat | str,
    task: Task,
    asked: Asked,
    *,
    adapters: Mapping[str, Callable[[], Adapter]] = ADAPTERS,
    progress: Callable[[Progress], None] | None = None,
    cancel: threading.Event | None = None,
) -> Outcome:
    """Ask the rules, then run the task with the model's adapter.

    ``found`` is what ``seat`` gave: a seat, or why the machine has none.
    Raises ``ValueError`` for what does not hold together, before anything is
    asked or started: a dispatch that records another model than the
    registry pins under its ID (by manufacturer, adapter or model), a seat of
    another model, login or route, and a takeover named on one side only. A
    run that is a fallback (``fallback_of``) is judged as one, so ``asked``
    names the model it replaces; one that is not names none. Which model the
    replaced attempt ran is the ledger's to say (TCD-69).
    """
    began = datetime.now(UTC)
    run = task.run
    if (run.fallback_of is None) != (asked.replaces is None):
        raise ValueError(
            "a dispatch that takes over from another attempt names the model it replaces, "
            "and only such a dispatch does"
        )

    def unstarted(failure: NormalizedError) -> Outcome:
        ended = datetime.now(UTC)
        return Outcome(
            run=finished(
                task,
                began=began,
                ended=ended,
                failure=failure,
                actual_model=None,
                usage=None,
                all_ended=True,
            )
        )

    model = run.model.registry_id
    refused = terms.refusal(
        model,
        run.role,
        sensitivity=asked.sensitivity,
        use_mode=run.use_mode,
        risk=asked.risk,
        task_class=asked.task_class,
        replaces=asked.replaces,
        consent=asked.consent,
    )
    if refused is not None:
        return unstarted(
            error("policy_denied", f"model '{model}' may not have this dispatch ({refused})")
        )
    pinned = terms.registry.get(model)
    assert pinned is not None  # a model the registry does not know is refused above
    if (run.model.manufacturer, run.model.runtime_adapter, run.model.requested_model) != (
        pinned.manufacturer,
        pinned.runtime_adapter,
        pinned.model,
    ):
        raise ValueError("the dispatch records another model than the registry pins")
    if isinstance(found, str):
        return unstarted(error("runtime_missing", found))
    if found.entry.id != model or not pinned.same_model(found.entry):
        raise ValueError("the seat is of another model, login or route than the run pinned")
    make = adapters.get(pinned.runtime_adapter)
    if make is None:
        return unstarted(
            error("runtime_missing", f"the router has no adapter '{pinned.runtime_adapter}'")
        )
    adapter = make()
    unbounded = unheld(pinned, adapter)
    if (
        unbounded is None
        and pinned.cost.kind != "subscription"
        and (task.input_tokens is None or task.output_tokens is None)
    ):
        unbounded = f"model '{model}' is paid by use, and the dispatch names no token limits"
    if unbounded is not None:
        return unstarted(error("policy_denied", unbounded))
    return adapter.execute(found, task, progress=progress, cancel=cancel)


def unheld(entry: ModelEntry, adapter: Adapter | None) -> str | None:
    """Why a model may not be launched through an adapter for money, or ``None``.

    What a metered dispatch may spend is what the budget held for its tokens: a
    client that cannot be held to them could spend more than anybody agreed to.
    Asked before a launch is recorded (the router's questions and ``drive``'s
    ``refuse``), and again here.
    """
    if entry.cost.kind == "subscription":
        return None
    if adapter is None or not adapter.capabilities().token_limits:
        return (
            f"model '{entry.id}' is paid by use, and its client cannot be held to the "
            "dispatch's token limits"
        )
    return None
