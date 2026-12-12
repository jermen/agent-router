"""The spending account of one run, as rules over a value.

Every function takes an account and returns the account after the step,
together with the event that records the step. Nothing here reads a clock,
a file or a provider. A store applies a step and writes the event in one
transaction (``agent_router.budget.store``), which is what makes a reservation
atomic; the ledger of TCD-69 can apply the same steps inside its own.

The rules:

* A paid dispatch is given a place in the budget before it happens: an upper
  estimate of what it can cost is held. What cannot be priced cannot be held,
  and what cannot be held does not run.
* A run is accepted once, as one identity under one registry and one policy.
  The account keeps those pins. Every later step is checked against them: a
  dispatch is priced by the registry the run pinned and by no other that is
  handed in under that name, and the run ends as the run that was accepted.
* A place is given to one dispatch under the terms it was asked with: what was
  authorized, the price and the limits it runs under. Asking again with the
  same terms changes nothing. Other terms under the same dispatch id are a
  mistake and are refused, and so is a record of another dispatch at
  settlement. What was authorized includes the model the registry names: a
  dispatch that asks for another one under the same name has no place.
* A hold is replaced by what the dispatch is reported to have cost. When
  nothing is reported the hold stays, as an unresolved charge: missing usage is
  never zero. It leaves only when the charge becomes known (``reconcile``) or
  the operator closes it by name (``write_off``).
* A hold is given back only when the dispatch was never started. That is
  known, and not assumed: the router records a launch before it starts the
  runtime (``launch``), so a hold without that mark belongs to a dispatch that
  did not run. A cancellation that leaves any doubt keeps the hold, and a
  work product is such a doubt: nothing produces a diff without running.
* A run ends with the dispatches it recorded. The result it ends with names
  exactly those, each as it was settled, and its cost is their sum.
* Money kept back for a step the gate demands is not available to other work.
  When the budget runs out, further paid work is refused. No rule here ever
  answers that a review or a check may be skipped.
* A subscription has no price per use. Its dispatches hold no money and are
  never refused for money; they count toward the number of dispatches and
  toward how many run at once.
* The ceiling is hard for everything the account can decide: no hold is given
  beyond it, to a required step either. What it cannot decide is what a
  provider charges. A charge above its hold is recorded as it is, and from
  then on the account is over its ceiling and gives no further paid place.
* A run's bounds only ever go down by policy (``restrict``, when the operator
  has lowered the budget since) and up by its owner's word (``raise_ceiling``),
  never above the policy.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from typing import ClassVar, Literal, Self

from pydantic import Field, model_validator

from ..contracts.base import (
    Contract,
    Cost,
    Digest,
    Mode,
    PolicyVersion,
    RiskLevel,
    RunId,
    Slug,
    Timestamp,
    Usd,
    Version,
    VersionedContract,
    accepted_part,
    unique,
    utc,
)
from ..contracts.dispatch import DispatchTerms
from ..contracts.identity import Principal, RunIdentity
from ..contracts.project import Budget, EffectivePolicy
from ..contracts.registry import CostModel, ModelEntry, ModelRegistry
from ..contracts.result import Blocker, CostSummary, RejectionReason, TaskResult
from ..contracts.run import AgentRun
from ..contracts.task import BudgetHint
from ..contracts.telemetry import (
    MAX_DISPATCH_TOKENS,
    AnswerRejected,
    BudgetRestricted,
    CeilingRaised,
    ChargeReconciled,
    ChargeWrittenOff,
    DispatchKind,
    DispatchLaunched,
    DispatchRef,
    DispatchRefused,
    DispatchReserved,
    DispatchSettled,
    Governing,
    QuotaObservation,
    RefusalReason,
    ReserveSet,
    Resolution,
    RoutingReason,
    RunFinished,
    TokenLimit,
    held_as_quoted,
    quote,
    release,
)

ZERO = Decimal(0)


class Terms(Contract):
    """What a dispatch was given its place under. Fixed when the place is given."""

    dispatch: DispatchRef
    #: What was authorized (``AgentRun.authorization``): the step and attempt,
    #: the role, the model the registry names, the use mode, the tool profile,
    #: the workspace and the lineage. A digest, so that the comparison is kept
    #: and nothing a runtime or a plan wrote is.
    authorized: Digest
    #: The plan's name of the step. Kept here to tell attempts of one step
    #: apart; it is the planner's word and is not written into the usage log.
    node: Slug
    required: bool
    decision: DispatchKind
    replaces: Slug | None = None
    #: The most the dispatch may read and write.
    input_tokens: TokenLimit
    output_tokens: TokenLimit
    #: The rates the hold was estimated from; ``None`` under a subscription.
    input_usd_per_mtok: Usd | None = None
    output_usd_per_mtok: Usd | None = None


class Hold(Contract):
    """The place of one dispatch in the budget, from its reservation to its last word."""

    terms: Terms
    governing: Governing
    held_usd: Usd
    #: Recorded before the runtime is started. Without it the dispatch never ran.
    launched: bool = False
    #: ``open`` until the dispatch ends, then how it was resolved.
    state: Literal["open"] | Resolution
    #: The record the dispatch was settled with, by its digest. The result a
    #: run ends with names every dispatch by exactly this record.
    record: Digest | None = None
    #: What counts against the ceiling now.
    counted_usd: Usd
    #: A charge that became known later stands in place of what was counted before.
    reconciled: bool = False
    #: The operator closed what was still open: no charge is waited for any more.
    written_off: bool = False
    #: The router did not take the dispatch's answer: why, as the usage log was told (ADR 0029).
    rejected: AnswerRejected | None = None

    added_fields: ClassVar[frozenset[str]] = frozenset({"rejected"})

    @model_validator(mode="after")
    def _sound(self) -> Self:
        terms = self.terms
        metered = terms.dispatch.pricing == "metered"
        # A hold is what its own limits and rates make. One that states another
        # amount was not made by the account, whoever wrote it into the store.
        held_as_quoted(
            terms.dispatch.pricing,
            terms.input_tokens,
            terms.output_tokens,
            terms.input_usd_per_mtok,
            terms.output_usd_per_mtok,
            self.held_usd,
        )
        if (self.state == "open") != (self.record is None):
            raise ValueError("a dispatch has its record from the moment it is settled")
        if self.state in ("open", "unresolved") and self.counted_usd != self.held_usd:
            raise ValueError("an open or unresolved hold counts what was held")
        if self.state in ("subscription", "released") and self.counted_usd != 0:
            raise ValueError(f"a '{self.state}' dispatch counts nothing")
        if self.state == "unresolved" and not metered:
            raise ValueError("only a metered dispatch leaves an unresolved charge")
        if self.state == "subscription" and metered:
            raise ValueError("only a dispatch under a subscription counts as one")
        if self.state == "released" and (self.launched or not metered):
            raise ValueError("only a metered hold that was never launched is given back")
        if self.reconciled and self.state != "measured":
            raise ValueError("a reconciled charge is a measured one")
        if self.written_off and self.state not in ("unresolved", "estimated"):
            raise ValueError("only an unresolved or estimated amount is written off")
        if self.rejected is not None and (self.state == "open" or not self.launched):
            raise ValueError("only the answer of a dispatch that ran and ended is turned down")
        if self.rejected is not None and self.rejected.agent_run_id != self.agent_run_id:
            raise ValueError("a hold says only why its own dispatch's answer was turned down")
        return self

    @property
    def agent_run_id(self) -> str:
        return self.terms.dispatch.agent_run_id

    @property
    def outstanding(self) -> bool:
        """Whether something about this dispatch's cost is still open."""
        if self.state == "open":
            return True
        return self.state in ("unresolved", "estimated") and not self.written_off


class Reserve(Contract):
    """Money kept back for one step the gate demands."""

    node: Slug
    usd: Usd


class Admission(Contract):
    """What a run was accepted as. Fixed for as long as its account is kept."""

    #: The run's identity as the ledger recorded it, by its digest.
    identity: Digest
    mode: Mode
    at: Timestamp
    #: The registry the run pinned: its version, and its content by digest. A
    #: version names one content (ADR 0009); the digest is what makes a
    #: registry that is merely called the same a different one here.
    registry: Version
    registry_digest: Digest
    #: The policy the run was accepted under: ``<trusted>/<project>``.
    policy: PolicyVersion
    project_config: Version


class Ended(Contract):
    """That a run has ended: with which result, when, and what the log says of it."""

    result: Digest
    at: Timestamp
    event: RunFinished


class Account(VersionedContract):
    """What one run may spend, has held and has spent."""

    run_id: RunId
    tenant: Slug
    project: Slug
    principal: Slug
    admitted: Admission
    #: When the last record of this run was written. No later record is dated
    #: before it, so the run's history has one order, by sequence and by time.
    recorded_at: Timestamp
    #: The policy's ceiling. Nobody but the operator moves it.
    policy_ceiling_usd: Usd
    #: The run's own ceiling: the policy's, lowered by what the person stated.
    ceiling_usd: Usd
    stated_usd: Usd | None = None
    max_agent_runs: int = Field(ge=1)
    max_parallel: int = Field(ge=1)
    reserves: tuple[Reserve, ...] = ()
    holds: tuple[Hold, ...] = ()
    ended: Ended | None = None

    @model_validator(mode="after")
    def _sound(self) -> Self:
        if self.ceiling_usd > self.policy_ceiling_usd:
            raise ValueError("a run's ceiling is never above the policy's")
        if self.stated_usd is not None and self.ceiling_usd > self.stated_usd:
            raise ValueError("a run's ceiling is never above what its owner stated")
        if not unique(tuple(hold.agent_run_id for hold in self.holds)):
            raise ValueError("a dispatch has one place in the budget")
        if not unique(tuple(reserve.node for reserve in self.reserves)):
            raise ValueError("a step has one reserve")
        if self.ended is not None and any(hold.state == "open" for hold in self.holds):
            raise ValueError("a run ends when its dispatches have been settled")
        if self.ended is not None and self.ended.event.mode is not self.admitted.mode:
            raise ValueError("a run ends in the mode it was accepted in")
        if self.recorded_at < self.admitted.at:
            raise ValueError("a run has no record from before it was accepted")
        return self

    @property
    def committed(self) -> Decimal:
        """Everything that counts against the ceiling: holds, charges, unresolved charges."""
        return sum((hold.counted_usd for hold in self.holds), ZERO)

    @property
    def unresolved(self) -> Decimal:
        """Held for dispatches that ended without saying what they cost, and still waited for."""
        return sum(
            (h.counted_usd for h in self.holds if h.state == "unresolved" and not h.written_off),
            ZERO,
        )

    @property
    def reserved(self) -> Decimal:
        return sum((reserve.usd for reserve in self.reserves), ZERO)

    @property
    def free(self) -> Decimal:
        """What other work may still hold. Negative when charges went past the ceiling."""
        return self.ceiling_usd - self.committed - self.reserved

    @property
    def running(self) -> int:
        return sum(hold.state == "open" for hold in self.holds)

    @property
    def outstanding(self) -> bool:
        """Whether the last word about this run's money is still to come."""
        return self.ended is None or any(hold.outstanding for hold in self.holds)

    def hold(self, agent_run_id: str) -> Hold | None:
        return next((hold for hold in self.holds if hold.agent_run_id == agent_run_id), None)


class BudgetRefused(Exception):
    """The budget has no place for this. The work does not happen; nothing else gives way."""

    def __init__(self, reason: RefusalReason, needed: Decimal | None, account: Account) -> None:
        self.reason = reason
        self.needed = needed
        self.account = account
        super().__init__(f"the budget has no place for this ({reason})")

    @property
    def waits(self) -> bool:
        """Whether the same dispatch can be asked again later without anything changing hands.

        Too many dispatches at once pass. Everything else needs more money or
        the person's word, and ends the run as blocked.
        """
        return self.reason == "parallel"

    def blocker(self) -> Blocker:
        """What a run that ends here reports. Numbers and a code, nothing of the task."""
        account = self.account
        return Blocker(
            code="budget_exhausted",
            message=(
                f"budget ({self.reason}): ceiling {account.ceiling_usd} USD, counted "
                f"{account.committed} USD, kept for required steps {account.reserved} USD"
            ),
        )


class BudgetError(Exception):
    """A step that does not fit the account's own records: a caller's mistake, not a refusal."""


class NoAccount(BudgetError):
    """The run has no account: it was never accepted here, or its records were forgotten."""


def open_account(
    identity: RunIdentity,
    policy: EffectivePolicy,
    registry: ModelRegistry,
    stated: BudgetHint | None,
    at: datetime,
) -> Account:
    """The account of an accepted run, with what the run was accepted as.

    The ceiling is the policy's, lowered by the request when it states one. A
    request without a budget is bound by the policy's ceiling: not by zero and
    not by nothing (ADR 0005).

    ``policy`` is the policy the run was accepted under and ``registry`` the
    registry it pinned. Both are the ones the identity names, or the account is
    not opened: these are the pins every later step is held to.
    """
    pins = identity.config_versions
    if (policy.tenant, policy.project) != (identity.principal.tenant, identity.project):
        raise BudgetError("the policy is of another tenant or project than the run")
    if policy.restricted_by is not None or policy.version != (
        f"{pins.trusted_policy}/{pins.project_policy}"
    ):
        raise BudgetError("a run is accepted under the policy its identity names")
    if policy.config_version != pins.project_config:
        raise BudgetError("a run is accepted under the project configuration its identity names")
    if registry.version != pins.registry:
        raise BudgetError("a run is accepted under the registry its identity names")
    budget = policy.budget
    amount = None if stated is None else stated.max_cost_usd
    return Account(
        contract_version="1",
        run_id=identity.run_id,
        tenant=identity.principal.tenant,
        project=identity.project,
        principal=identity.principal.id,
        admitted=Admission(
            identity=identity.content_digest(),
            mode=identity.mode,
            at=at,
            registry=registry.version,
            registry_digest=registry.content_digest(),
            policy=policy.version,
            project_config=policy.config_version,
        ),
        recorded_at=at,
        policy_ceiling_usd=budget.max_cost_usd,
        ceiling_usd=budget.max_cost_usd if amount is None else min(amount, budget.max_cost_usd),
        stated_usd=amount,
        max_agent_runs=budget.max_agent_runs,
        max_parallel=budget.max_parallel,
    )


def governed(account: Account, policy: EffectivePolicy) -> None:
    """Refuse a policy that is not this run's. Raises ``BudgetError``.

    The run's policy is the one it was accepted under, or what a later version
    of the trusted policy has left of that one. Its name says which: the first
    two parts are the run's pins.
    """
    if (policy.tenant, policy.project) != (account.tenant, account.project):
        raise BudgetError("the policy is of another tenant or project than the run")
    admitted = account.admitted
    if accepted_part(policy.version) != admitted.policy:
        raise BudgetError("the policy is not the one the run was accepted under, nor what is left")
    if policy.config_version != admitted.project_config:
        raise BudgetError("the policy is of another project configuration than the run pinned")


def pinned(account: Account, registry: ModelRegistry) -> None:
    """Refuse a registry that is not the one the run pinned. Raises ``BudgetError``.

    By content, not by name: a registry that calls itself the pinned version
    and says something else is another registry.
    """
    admitted = account.admitted
    if registry.version != admitted.registry or registry.content_digest() != (
        admitted.registry_digest
    ):
        raise BudgetError("the registry is not the one the run pinned when it was accepted")


def current(account: Account, registry: ModelRegistry | None) -> None:
    """Refuse a registry of the moment that is the pinned version with other content.

    The operator's registry of the moment is another version, or it is the
    pinned one. Under the pinned version's name it says what the pin says, or
    one name would stand for two price lists in the same record. Raises
    ``BudgetError``.
    """
    admitted = account.admitted
    if (
        registry is not None
        and registry.version == admitted.registry
        and registry.content_digest() != admitted.registry_digest
    ):
        raise BudgetError(
            "the registry in force has the version the run pinned and says something else"
        )


def recorded(account: Account, at: datetime) -> Account:
    """The account after a record was written at a moment."""
    return _revised(account, recorded_at=at)


def priced(costs: Sequence[CostModel]) -> CostModel:
    """One price for a dispatch from every registry that is asked about it.

    The pinned registry and the operator's registry of the moment may disagree
    after a reload. The dispatch is priced by the worse word of the two: a
    price one of them does not know is unknown, a model one of them meters is
    metered, and each rate is the highest anybody states.
    """
    if not costs:
        raise BudgetError("a dispatch is priced by a registry")
    if any(cost.kind == "unknown" for cost in costs):
        return CostModel(kind="unknown")
    metered = [cost for cost in costs if cost.kind == "metered"]
    if not metered:
        return CostModel(kind="subscription")

    def highest(rates: list[Decimal | None]) -> Decimal | None:
        known = [rate for rate in rates if rate is not None]
        return max(known) if known else None

    return CostModel(
        kind="metered",
        input_usd_per_mtok=highest([cost.input_usd_per_mtok for cost in metered]),
        cached_input_usd_per_mtok=highest([cost.cached_input_usd_per_mtok for cost in metered]),
        output_usd_per_mtok=highest([cost.output_usd_per_mtok for cost in metered]),
    )


def rates(cost: CostModel) -> tuple[Decimal, Decimal] | None:
    """The highest rate an input token and an output token can be charged at.

    A registry may state a cached-input rate above the plain one. The estimate
    is an upper bound whatever the runtime caches, so it takes the higher.
    ``None``: there is no price per use, or it is not known.
    """
    if cost.kind != "metered":
        return None
    if cost.input_usd_per_mtok is None or cost.output_usd_per_mtok is None:
        return None
    cached = cost.cached_input_usd_per_mtok
    most = cost.input_usd_per_mtok if cached is None else max(cost.input_usd_per_mtok, cached)
    return most, cost.output_usd_per_mtok


def estimate(cost: CostModel, input_tokens: int, output_tokens: int) -> Decimal | None:
    """An upper estimate of what one dispatch can cost, from the limits it runs under.

    ``input_tokens`` and ``output_tokens`` are the most the dispatch may read
    and write. Every input token is priced at the highest input rate the
    registry states, and the amount is rounded up. A subscription has no price
    per use and costs nothing here. ``None``: the price is unknown, so there is
    nothing to estimate from. Raises ``BudgetError`` for a limit below zero or
    above ``MAX_DISPATCH_TOKENS``.
    """
    if input_tokens < 0 or output_tokens < 0:
        raise BudgetError("a dispatch's token limits are not negative")
    if max(input_tokens, output_tokens) > MAX_DISPATCH_TOKENS:
        # No dispatch runs under such a limit. Refusing it here keeps every
        # quote inside what a refusal can state (``DispatchRefused.needed_usd``).
        raise BudgetError(f"a dispatch's token limits are at most {MAX_DISPATCH_TOKENS}")
    if cost.kind == "subscription":
        return ZERO
    per_token = rates(cost)
    if per_token is None:
        return None
    return quote(input_tokens, output_tokens, per_token[0], per_token[1])


def task_class(registry: ModelRegistry, named: str | None) -> str | None:
    """A kind of work as the usage log may name it: one the registry names, or nothing.

    The classifier's word is a model's. It becomes a label only when it is one
    of the names the operator wrote into the registry's qualifications.
    """
    known = {
        name
        for entry in registry.models
        for qualification in entry.qualifications
        for name in qualification.task_classes
    }
    return named if named in known else None


def entries(terms: DispatchTerms, model: str) -> tuple[ModelEntry, tuple[ModelEntry, ...]]:
    """The pinned entry of a model, and every entry the terms price it by."""
    pinned = terms.registry.get(model)
    if pinned is None:
        raise BudgetError("the dispatch is of a model the run's registry does not know")
    asked = [pinned]
    if terms.in_force is not None:
        current = terms.in_force.get(model)
        if current is not None and pinned.same_model(current):
            asked.append(current)
    return pinned, tuple(asked)


def dispatch_ref(agent_run: AgentRun, entry: ModelEntry, cost: CostModel) -> DispatchRef:
    """A dispatch as the usage log names it, from its record and its registry entry."""
    binding = agent_run.model
    if binding.registry_id != entry.id:
        raise BudgetError("the dispatch and the registry entry are of different models")
    if (binding.requested_model, binding.manufacturer, binding.runtime_adapter) != (
        entry.model,
        entry.manufacturer,
        entry.runtime_adapter,
    ):
        # The name is the registry's, and so is what it stands for. A dispatch
        # that asks for something else under it would be priced, held and
        # logged as a model it is not.
        raise BudgetError("the dispatch asks for another model than the registry names by that id")
    return DispatchRef(
        agent_run_id=agent_run.agent_run_id,
        attempt=agent_run.attempt,
        role=agent_run.role,
        model=entry.id,
        manufacturer=entry.manufacturer,
        provider=entry.provider,
        runtime_adapter=entry.runtime_adapter,
        account=entry.account,
        auth=entry.auth.mode,
        use_mode=agent_run.use_mode,
        pricing=cost.kind,
    )


def governing(terms: DispatchTerms) -> Governing:
    return Governing(
        policy_version=terms.policy.version,
        registry_version=terms.registry.version,
        registry_in_force=None if terms.in_force is None else terms.in_force.version,
    )


def _revised(account: Account, **changes: object) -> Account:
    """The account with something changed, validated again as a whole."""
    return Account.parse(account.model_copy(update=changes).model_dump(mode="json"))


def _with_hold(account: Account, hold: Hold, **changes: object) -> Account:
    after = Hold.parse(hold.model_copy(update=changes).model_dump(mode="json"))
    holds = tuple(after if h.agent_run_id == after.agent_run_id else h for h in account.holds)
    return _revised(account, holds=holds)


def _going(account: Account) -> None:
    if account.ended is not None:
        raise BudgetError("the run has ended")


def set_reserve(account: Account, node: str, usd: Decimal) -> tuple[Account, ReserveSet]:
    """Keep money back for a step the gate demands. Raises ``BudgetRefused``.

    Set when the plan is known, before the work it protects against is
    dispatched. Setting it again replaces the amount. A reserve that does not
    fit is the same refusal as a dispatch that does not: the run cannot afford
    its own required steps and does not start the work.
    """
    after, (made,) = set_reserves(account, {node: usd})
    return after, made


def set_reserves(
    account: Account, wanted: Mapping[str, Decimal]
) -> tuple[Account, tuple[ReserveSet, ...]]:
    """Keep money back for several steps at once (``set_reserve``). Raises ``BudgetRefused``.

    They are measured together, against what all the reserves come to once
    every one is set: one lowered makes room for one raised, in whatever order
    they are named. Refused, none is set. Reserves that keep back nothing ask
    for no money and are not refused, also when charges have gone past the
    ceiling, as a dispatch that holds nothing is not (``reserve``).
    """
    _going(account)
    others = tuple(reserve for reserve in account.reserves if reserve.node not in wanted)
    total = sum(wanted.values(), ZERO) + sum((r.usd for r in others), ZERO)
    if total > 0 and total > account.ceiling_usd - account.committed:
        asked = sum(wanted.values(), ZERO)
        raise BudgetRefused("ceiling", asked, account)
    after = account
    made: list[ReserveSet] = []
    for node, usd in wanted.items():
        rest = tuple(reserve for reserve in after.reserves if reserve.node != node)
        after = _revised(after, reserves=(*rest, Reserve(node=node, usd=usd)))
        made.append(ReserveSet(kind="reserve_set", usd=usd, reserved_usd=after.reserved))
    return after, tuple(made)


def reserve(
    account: Account,
    agent_run: AgentRun,
    terms: DispatchTerms,
    *,
    input_tokens: int,
    output_tokens: int,
    required: bool = False,
    decision: DispatchKind = "initial",
    replaces: str | None = None,
    reasons: tuple[RoutingReason, ...] = (),
    risk: RiskLevel | None = None,
    kind_of_work: str | None = None,
    owed: int = 0,
) -> tuple[Account, DispatchReserved | DispatchRefused | None]:
    """Give a dispatch its place in the budget, or say why it has none.

    ``owed``: the places other required steps still need (the first attempt
    of each review the gate demands, ADR 0016). This dispatch has a place only
    when one is left for each of them after it, under the budget of this very
    transaction.

    Returns the account and the event to record. A refusal is an event too and
    leaves the account as it was. ``None`` for the event: this dispatch already
    has its place under these very terms, and nothing changes (a repeated call
    after a crash). The same dispatch id under other terms raises
    ``BudgetError``: what was held was held for something else.
    """
    if agent_run.run_id != account.run_id:
        raise BudgetError("the dispatch is of another run")
    governed(account, terms.policy)
    pinned(account, terms.registry)
    current(account, terms.in_force)
    entry, asked = entries(terms, agent_run.model.registry_id)
    if replaces is not None and terms.registry.get(replaces) is None:
        # The name goes into the log. It is a model of the registry or it is nothing.
        raise BudgetError("a fallback replaces a model of the run's registry")
    cost = priced([each.cost for each in asked])
    amount = estimate(cost, input_tokens, output_tokens)
    per_token = rates(cost)
    wanted = Terms(
        dispatch=dispatch_ref(agent_run, entry, cost),
        authorized=agent_run.authorization(),
        node=agent_run.node,
        required=required,
        decision=decision,
        replaces=replaces,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        input_usd_per_mtok=None if per_token is None else per_token[0],
        output_usd_per_mtok=None if per_token is None else per_token[1],
    )
    known = account.hold(agent_run.agent_run_id)
    if known is not None:
        if known.terms != wanted:
            raise BudgetError("the dispatch id already has a place, under other terms")
        return account, None
    _going(account)
    under = governing(terms)

    def refused(reason: RefusalReason, needed: Decimal | None) -> DispatchRefused:
        return DispatchRefused(
            kind="dispatch_refused",
            agent_run_id=agent_run.agent_run_id,
            role=agent_run.role,
            model=entry.id,
            pricing=cost.kind,
            required=required,
            reason=reason,
            governing=under,
            needed_usd=needed,
            committed_usd=account.committed,
            reserved_usd=account.reserved,
            ceiling_usd=account.ceiling_usd,
        )

    if amount is None:
        # Nothing to hold means nothing to bound the spending by. It is the
        # first answer, whatever else is also in the way: it does not change
        # by waiting.
        return account, refused("unpriced", None)
    if owed < 0:
        raise BudgetError("a number of places owed is never below none")
    if len(account.holds) + owed >= account.max_agent_runs:
        return account, refused("agent_runs", amount)
    if account.running >= account.max_parallel:
        return account, refused("parallel", amount)
    # What this dispatch may hold: the ceiling, less what already counts and
    # less what is kept back for other steps. Its own reserve is its own. The
    # ceiling holds for a required step too: one that cannot be paid for does
    # not run, and the run ends blocked. It is never accepted without it.
    # A dispatch that holds nothing asks for no money and is not refused for
    # any, also when charges have gone past the ceiling: a review under a
    # subscription can still run.
    own = next((r.usd for r in account.reserves if r.node == agent_run.node), ZERO)
    others = account.reserved - own
    available = account.ceiling_usd - account.committed - others
    if amount > 0 and amount > available:
        # With the reserves of other steps it would have fitted: that money is
        # kept for what the gate demands, and this work does not get it.
        return account, refused(
            "required_reserve" if amount <= available + others else "ceiling", amount
        )
    hold = Hold(terms=wanted, governing=under, held_usd=amount, state="open", counted_usd=amount)
    after = _revised(
        account,
        holds=(*account.holds, hold),
        # The step's own reserve becomes its hold. What the step did not need
        # of it is free again.
        reserves=tuple(r for r in account.reserves if r.node != agent_run.node),
    )
    return after, DispatchReserved(
        kind="dispatch_reserved",
        dispatch=wanted.dispatch,
        decision=decision,
        replaces=replaces,
        reasons=reasons,
        risk=risk,
        task_class=task_class(terms.registry, kind_of_work),
        required=required,
        governing=under,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        input_usd_per_mtok=wanted.input_usd_per_mtok,
        output_usd_per_mtok=wanted.output_usd_per_mtok,
        held_usd=amount,
        committed_usd=after.committed,
        ceiling_usd=after.ceiling_usd,
    )


def _held(account: Account, agent_run_id: str) -> Hold:
    hold = account.hold(agent_run_id)
    if hold is None:
        raise BudgetError("the dispatch has no place in this run's budget")
    return hold


def launch(account: Account, agent_run_id: str) -> tuple[Account, DispatchLaunched | None]:
    """Record that a dispatch is about to be started. Called before the runtime is.

    From this mark on the hold is never given back. ``None`` for the event: the
    mark is there already.
    """
    hold = _held(account, agent_run_id)
    if hold.launched:
        return account, None
    if hold.state != "open":
        raise BudgetError("a dispatch that has ended is not launched")
    dispatch = hold.terms.dispatch
    return _with_hold(account, hold, launched=True), DispatchLaunched(
        kind="dispatch_launched",
        agent_run_id=agent_run_id,
        role=dispatch.role,
        model=dispatch.model,
    )


def reject(
    account: Account,
    agent_run: AgentRun,
    reason: RejectionReason,
    *,
    nodes: int = 0,
    at_fault: int = 0,
    capabilities: int = 0,
    decided_at: datetime | None = None,
) -> tuple[Account, AnswerRejected | None]:
    """Record that the router did not take a dispatch's answer, and why (ADR 0029).

    ``agent_run`` is the record the dispatch was settled with, as it answered:
    one that did not succeed gave no answer to turn down. The role and the model
    are the hold's. ``None`` for the event: an answer is turned down once, and
    was before, for this reason and with these counts; for another, or on an
    account that has ended, it raises ``BudgetError``.
    """
    hold = _held(account, agent_run.agent_run_id)
    # An open hold has no record yet.
    if hold.record != agent_run.content_digest():
        raise BudgetError("only the answer of a dispatch settled with this record is turned down")
    if agent_run.state != "succeeded" or not hold.launched:
        raise BudgetError("a dispatch that did not succeed gave no answer to turn down")
    dispatch = hold.terms.dispatch
    made = AnswerRejected(
        kind="answer_rejected",
        agent_run_id=agent_run.agent_run_id,
        role=dispatch.role,
        model=dispatch.model,
        reason=reason,
        nodes=nodes,
        at_fault=at_fault,
        capabilities=capabilities,
        decided_at=decided_at,
    )
    if hold.rejected is not None:
        if hold.rejected != made:
            raise BudgetError("the answer was turned down for another reason")
        return account, None
    if account.ended is not None:
        raise BudgetError("the run has ended")
    return _with_hold(account, hold, rejected=made), made


def settle(
    account: Account,
    agent_run: AgentRun,
    *,
    quota: QuotaObservation | None = None,
    runtime_version: str | None = None,
) -> tuple[Account, DispatchSettled | None]:
    """Replace a dispatch's hold by what is known about what it cost.

    * An amount that was measured or estimated is counted as reported, also
      when it is more than was held: spending that happened is recorded as it
      is, and the account may then be past its ceiling.
    * A subscription dispatch counts nothing.
    * A metered dispatch that reported no amount keeps its hold as an
      unresolved charge. That includes a failed, a cancelled and an uncertain
      one: whether the provider charged is exactly what is not known.
    * A hold is given back only to a dispatch that was never launched, was
      cancelled, and left no trace of having run: no start time, no usage, no
      model that answered and no work product.

    The record must be of the dispatch the place was given to; another one
    raises ``BudgetError``. ``None`` for the event: the dispatch was settled
    before, with this very record. Another record for a settled dispatch
    raises ``BudgetError``.
    """
    hold = _held(account, agent_run.agent_run_id)
    dispatch = hold.terms.dispatch
    if agent_run.run_id != account.run_id or agent_run.authorization() != hold.terms.authorized:
        # Everything that was authorized, the requested model with it: the
        # record of a dispatch that asks for another engine under the same
        # name is the record of another dispatch.
        raise BudgetError("the record is not of the dispatch the place was given to")
    state = agent_run.state
    if state == "queued" or state == "running":
        raise BudgetError("only a dispatch that has ended is settled")
    if hold.state != "open":
        if hold.record != agent_run.content_digest():
            raise BudgetError("the dispatch was settled with another record")
        return account, None
    usage = agent_run.usage
    reported = usage.cost if usage is not None else Cost(basis="unknown")
    counts = (
        (None, None, None)
        if usage is None
        else (usage.input_tokens, usage.cached_input_tokens, usage.output_tokens)
    )
    actual = agent_run.model.actual_model
    traces = (
        hold.launched
        or state != "cancelled"
        or agent_run.started_at is not None
        or actual is not None
        or bool(agent_run.artifacts)
        or any(count is not None for count in counts)
    )
    resolution: Resolution
    counted = ZERO
    if reported.basis == "measured" and reported.usd is not None:
        resolution, counted = "measured", reported.usd
    elif reported.basis == "estimated" and reported.usd is not None:
        resolution, counted = "estimated", reported.usd
    elif dispatch.pricing == "subscription":
        resolution = "subscription"
    elif not traces:
        resolution = "released"
    else:
        resolution, counted = "unresolved", hold.held_usd
    latency = None
    if agent_run.started_at is not None and agent_run.finished_at is not None:
        elapsed = (agent_run.finished_at - agent_run.started_at).total_seconds()
        latency = max(int(elapsed * 1000), 0)
    after = _with_hold(
        account, hold, state=resolution, counted_usd=counted, record=agent_run.content_digest()
    )
    return after, DispatchSettled(
        kind="dispatch_settled",
        dispatch=dispatch,
        state=state,
        error=None if agent_run.error is None else agent_run.error.code,
        launched=hold.launched,
        latency_ms=latency,
        input_tokens=counts[0],
        cached_input_tokens=counts[1],
        output_tokens=counts[2],
        artifacts=len(agent_run.artifacts),
        reported=reported,
        resolution=resolution,
        held_usd=hold.held_usd,
        counted_usd=counted,
        model_answered=(
            "unreported"
            if actual is None
            else "requested"
            if actual == agent_run.model.requested_model
            else "another"
        ),
        runtime_version=release(runtime_version),
        quota=quota or QuotaObservation(state="unknown"),
    )


def reconcile(
    account: Account, agent_run_id: str, charged: Cost
) -> tuple[Account, ChargeReconciled | None]:
    """Put a charge that became known later in the place of what was held or estimated.

    ``None`` for the event: this very charge was recorded before.
    """
    hold = _held(account, agent_run_id)
    if charged.basis != "measured" or charged.usd is None:
        raise BudgetError("a charge is reconciled with a measured amount")
    if hold.reconciled:
        if hold.counted_usd == charged.usd:
            return account, None
        raise BudgetError("another charge was recorded for this dispatch")
    if hold.written_off:
        raise BudgetError("the amount was written off: no charge is waited for")
    if hold.state not in ("unresolved", "estimated"):
        raise BudgetError("only an unresolved or estimated charge is reconciled")
    after = _with_hold(account, hold, state="measured", counted_usd=charged.usd, reconciled=True)
    return after, ChargeReconciled(
        kind="charge_reconciled",
        agent_run_id=agent_run_id,
        model=hold.terms.dispatch.model,
        charged=charged,
        previous="unresolved" if hold.state == "unresolved" else "estimated",
        previously_usd=hold.counted_usd,
    )


def write_off(
    account: Account, agent_run_id: str, principal: str
) -> tuple[Account, ChargeWrittenOff | None]:
    """Close an amount that is still open on a run that has ended: the operator's decision.

    A held amount nobody reported a charge for is no longer waited for, and an
    estimate stands as the last word. ``None`` for the event: it was closed
    before. Raises ``BudgetError`` while the run goes on, and for a dispatch
    with nothing open.
    """
    hold = _held(account, agent_run_id)
    if account.ended is None:
        raise BudgetError("nothing is written off while the run goes on")
    if hold.written_off:
        return account, None
    if hold.state not in ("unresolved", "estimated"):
        raise BudgetError("only an unresolved or estimated amount is written off")
    return _with_hold(account, hold, written_off=True), ChargeWrittenOff(
        kind="charge_written_off",
        agent_run_id=agent_run_id,
        model=hold.terms.dispatch.model,
        principal=principal,
        previous="unresolved" if hold.state == "unresolved" else "estimated",
        usd=hold.counted_usd,
    )


def restrict(
    account: Account, budget: Budget, policy_version: str
) -> tuple[Account, BudgetRestricted | None]:
    """Bring the account under the budget of the policy in force.

    Every bound becomes the lower of what it was and what the policy says. A
    policy that allows as much as before, or more, changes nothing (``None``):
    nothing that was added since a run was accepted is given to it.

    Money that already counts stays counted. When it is more than the new
    ceiling, no further paid dispatch gets a place.
    """
    policy_ceiling = min(account.policy_ceiling_usd, budget.max_cost_usd)
    bounds = {
        "policy_ceiling_usd": policy_ceiling,
        "ceiling_usd": min(account.ceiling_usd, policy_ceiling),
        "max_agent_runs": min(account.max_agent_runs, budget.max_agent_runs),
        "max_parallel": min(account.max_parallel, budget.max_parallel),
    }
    if all(getattr(account, name) == value for name, value in bounds.items()):
        return account, None
    after = _revised(account, **bounds)
    return after, BudgetRestricted(
        kind="budget_restricted",
        policy_version=policy_version,
        from_usd=account.ceiling_usd,
        to_usd=after.ceiling_usd,
        max_agent_runs=after.max_agent_runs,
        max_parallel=after.max_parallel,
    )


def raise_ceiling(
    account: Account, principal: Principal, to_usd: Decimal
) -> tuple[Account, CeilingRaised]:
    """The person who owns the run lets it spend more, inside the policy's ceiling.

    The owner is a person of a tenant: the same name in another tenant is
    somebody else. Raises ``BudgetError`` for anybody else, for an amount that
    is not higher, and for one above the policy's ceiling: that one is the
    operator's.
    """
    _going(account)
    if (principal.tenant, principal.id) != (account.tenant, account.principal):
        raise BudgetError("only the person who owns the run raises its ceiling")
    if to_usd <= account.ceiling_usd:
        raise BudgetError("a ceiling is raised to a higher amount")
    if to_usd > account.policy_ceiling_usd:
        raise BudgetError("the policy's ceiling is the operator's to raise")
    after = _revised(account, ceiling_usd=to_usd, stated_usd=to_usd)
    return after, CeilingRaised(
        kind="ceiling_raised", principal=principal.id, from_usd=account.ceiling_usd, to_usd=to_usd
    )


def write_off_open(
    account: Account, principal: str, before: datetime
) -> tuple[Account, tuple[ChargeWrittenOff, ...]]:
    """Close every amount that is still open on a run that ended before a moment.

    What is open is decided here, on the account as it is in the transaction
    that closes it. A charge that arrived a moment ago is a charge and is left
    alone; a run that has not ended, or ended later, is not touched. The
    events are the closings that were made, one for each amount.
    """
    if account.ended is None or ended_at(account.ended) >= before:
        return account, ()
    closed: list[ChargeWrittenOff] = []
    for hold in account.holds:
        if hold.state in ("unresolved", "estimated") and not hold.written_off:
            account, body = write_off(account, hold.agent_run_id, principal)
            assert body is not None
            closed.append(body)
    return account, tuple(closed)


def attempts(result: TaskResult) -> tuple[int, int, int]:
    """(retries, revisions, fallbacks) among a run's dispatches.

    Read from the attempts of each node, as the gate reads them: a later attempt
    on another model is a fallback; on the same model it is a retry after a
    failure, or a revision of finished work.
    """
    retries = revisions = fallbacks = 0
    by_node: dict[str, list[AgentRun]] = {}
    for run in result.agent_runs:
        by_node.setdefault(run.node, []).append(run)
    for runs in by_node.values():
        ordered = sorted(runs, key=lambda run: run.attempt)
        for before, after in zip(ordered, ordered[1:], strict=False):
            if after.model.registry_id != before.model.registry_id:
                fallbacks += 1
            elif before.state == "succeeded":
                revisions += 1
            else:
                retries += 1
    return retries, revisions, fallbacks


def finished(
    identity: RunIdentity, result: TaskResult, account: Account, kind_of_work: str | None
) -> RunFinished:
    """A run's end as the usage log records it: counts and codes, nothing of the task.

    The run's status and the gate's decision are two facts and are recorded as
    two: a patch the gate accepted whose hand-over failed is a blocked run with
    an accepted patch. The dispatches and their cost are the recorded ones:
    ``finish`` has compared the result with the account before this is made.
    """
    retries, revisions, fallbacks = attempts(result)
    findings = [finding for review in result.reviews for finding in review.opinion.findings]
    last = max(result.reviews, key=lambda review: (review.round, review.created_at), default=None)
    approvals = [review for review in result.reviews if review.opinion.verdict == "approve"]
    risk = result.risk
    blockers = tuple(dict.fromkeys(blocker.code for blocker in result.blockers))
    elapsed = (result.finished_at - identity.created_at).total_seconds()
    return RunFinished(
        kind="run_finished",
        mode=result.mode,
        status=result.status,
        gate=None if result.gate is None else result.gate.decision,
        answered=result.answer is not None,
        blockers=blockers,
        error=None if result.error is None else result.error.code,
        claimed_risk=None if risk is None or risk.claim is None else risk.claim.risk,
        risk=None if risk is None else risk.effective.risk,
        complexity=None if risk is None else risk.effective.complexity,
        task_class=kind_of_work,
        # Owed by the policy at the risk, or by a split plan whatever the risk (ADR 0022).
        review_required=None
        if risk is None
        else risk.effective.requires_independent_review or result.is_split(),
        human_approval_required=None if risk is None else risk.effective.requires_human_approval,
        dispatches=len(result.agent_runs),
        retries=retries,
        revisions=revisions,
        fallbacks=fallbacks,
        reviews=len(result.reviews),
        approvals=len(approvals),
        independent_approvals=sum(review.independent for review in approvals),
        findings_blocker=sum(finding.severity == "blocker" for finding in findings),
        findings_warning=sum(finding.severity == "warning" for finding in findings),
        findings_suggestion=sum(finding.severity == "suggestion" for finding in findings),
        unresolved_blockers=(
            0
            if last is None
            else sum(f.severity == "blocker" and not f.resolved for f in last.opinion.findings)
        ),
        checks_passed=sum(evidence.status == "passed" for evidence in result.evidence),
        checks_failed=sum(evidence.status != "passed" for evidence in result.evidence),
        cost=CostSummary.of(result.agent_runs),
        counted_usd=account.committed,
        unresolved_usd=account.unresolved,
        ceiling_usd=account.ceiling_usd,
        duration_ms=max(int(elapsed * 1000), 0),
        finished_at=result.finished_at,
    )


def ended_at(ended: Ended) -> datetime:
    """When a run ended: as its result says, or, for a record without it, when its end was
    recorded; never after that (ADR 0029). Pruning and writing off by age go by it."""
    finished = ended.event.finished_at
    return ended.at if finished is None else min(utc(finished), ended.at)


def finish(
    account: Account,
    identity: RunIdentity,
    result: TaskResult,
    registry: ModelRegistry,
    at: datetime,
    *,
    kind_of_work: str | None = None,
) -> tuple[Account, RunFinished | None]:
    """Record that the run has ended, as the run that was accepted and with what it recorded.

    Once, with one result: saying the same again changes nothing (``None``;
    the receipt of the first time is in ``Account.ended``), and another result
    raises ``BudgetError``.

    Nothing here is taken on the caller's word. The identity is the one the
    account was opened with and the registry the one it pinned, so the run ends
    in the mode it was accepted in and a kind of work is a name of that
    registry. The result's dispatches are the ones this account gave a place
    to, each by the very record it was settled with, and its cost is what those
    records reported. A result that names a dispatch the account never saw,
    leaves one out, or describes one differently is not this run's result.
    Every dispatch has been settled by then; one that has not is a mistake of
    the caller's and is not passed over.

    The account stays, so a later charge still finds its hold. It changes the
    account and the reports, and never what was recorded here.
    """
    admitted = account.admitted
    if identity.content_digest() != admitted.identity:
        raise BudgetError("the identity is not the one the run was accepted with")
    if (result.run_id, result.project, result.mode) != (
        account.run_id,
        account.project,
        admitted.mode,
    ):
        raise BudgetError("the result is of another run, project or mode")
    digest = result.content_digest()
    if account.ended is not None:
        if account.ended.result != digest:
            raise BudgetError("the run has ended with another result")
        return account, None
    pinned(account, registry)
    if account.running:
        raise BudgetError("a run ends when its dispatches have been settled")
    settled = {hold.agent_run_id: hold.record for hold in account.holds}
    named = {run.agent_run_id: run.content_digest() for run in result.agent_runs}
    if settled != named:
        raise BudgetError("the result's dispatches are not the ones the run recorded")
    reported = CostSummary.of(result.agent_runs)
    if result.cost.canonical_json() != reported.canonical_json():
        raise BudgetError("the result's cost is not what its recorded dispatches reported")
    body = finished(identity, result, account, task_class(registry, kind_of_work))
    ended = Ended(result=digest, at=at, event=body)
    return _revised(account, ended=ended, reserves=()), body
