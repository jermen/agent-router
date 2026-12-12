"""The usage log: what the router records about money, capacity and outcomes.

An event is a fact made of identifiers, enumerations, numbers and times. No
event has a field for free text. A prompt, the text of a ticket, a finding, a
file path or a credential therefore has nowhere to go: what cannot be written
down cannot reach a metric, a log line or a report. Redaction is a property of
the schema and not a filter that could miss something.

An identifier is text too, so every one of them has a known origin:

* made by the router in a fixed form: run and dispatch IDs;
* an enumeration of these contracts: modes, roles, states, error and blocker
  codes, routing reasons;
* a name the operator gave in a document only the operator writes: tenant,
  project, principal, model, manufacturer, provider, adapter, account alias,
  task class, registry and trusted policy versions;
* a version of the project's own documents at the pinned revision, and the
  router's own release;
* a Jira key, in its fixed form.

Nothing a client, a runtime or a model says about itself is written down as it
came. A version a client or a runtime reports is kept when it is a plain
release number (``Release``) and is unknown otherwise; a plan node's name, a
model's own words for a reason and anything else of that kind have no field.

Money keeps its provenance in every event. An amount a provider measured, an
estimate, the use of a subscription and an amount nobody reported are four
different things, and none of them is ever turned into another. In particular
nothing that is unknown is written as zero.

Every event names its tenant and project, and whoever reads the log is given a
tenant.
"""

from __future__ import annotations

import re
from decimal import ROUND_CEILING, Decimal
from typing import Annotated, ClassVar, Literal, Self

from pydantic import Field, StringConstraints, model_validator

from .base import (
    MAX_ATTEMPTS,
    AgentRunId,
    Complexity,
    Contract,
    Cost,
    JiraKey,
    Mode,
    PolicyVersion,
    RiskLevel,
    Role,
    RunId,
    Slug,
    Timestamp,
    Usd,
    UsdSum,
    UseMode,
    Version,
    VersionedContract,
    unique,
)
from .identity import MAX_LINEAGE_DEPTH
from .result import BlockerCode, CostSummary, RejectionReason, counted
from .run import ErrorCode as DispatchError

#: How a model's use is paid for, as the pinned registry says.
Pricing = Literal["metered", "subscription", "unknown"]
#: What kind of dispatch an attempt of a node is.
DispatchKind = Literal["initial", "retry", "revision", "fallback"]
#: Why a dispatch was not given a place in the budget.
RefusalReason = Literal["ceiling", "required_reserve", "agent_runs", "parallel", "unpriced"]
#: How a dispatch ended up in the account.
Resolution = Literal["measured", "estimated", "subscription", "unresolved", "released"]
#: Why routing chose a model for a dispatch. The router's own codes: a reason
#: that is not listed here cannot be recorded, in a model's words least of all.
RoutingReason = Literal[
    "cheapest_qualified",
    "only_qualified",
    "risk_requires_stronger",
    "independent_reviewer",
    "required_control",
    "retry_after_failure",
    "revision_after_review",
    "fallback_after_failure",
    "fallback_after_rate_limit",
    "fallback_quota_exhausted",
    "operator_preference",
    "data_eligibility",
    "caller_manufacturer",
    "caller_manufacturer_unavailable",
]
#: The clients a request can come from (``ClientInfo.name``).
ClientName = Literal["claude-code", "codex", "cli", "other"]

_RELEASE = r"[0-9]{1,5}(\.[0-9]{1,5}){1,3}"
#: A plain release number such as ``2.1.334``. What a client or a runtime says
#: its version is, when it is one; digits and dots hold no words and no key.
Release = Annotated[str, StringConstraints(pattern=rf"^{_RELEASE}$")]


#: The most tokens one dispatch may be allowed to read, or to write. Far above
#: any context window; it bounds what a quote can be, so that every quote the
#: router can make is an amount an event can hold.
MAX_DISPATCH_TOKENS = 10**9
#: A limit a dispatch runs under.
TokenLimit = Annotated[int, Field(ge=0, le=MAX_DISPATCH_TOKENS)]

_MICRO = Decimal("0.000001")
_MILLION = Decimal(1_000_000)


def quote(
    input_tokens: int, output_tokens: int, input_usd_per_mtok: Decimal, output_usd_per_mtok: Decimal
) -> Decimal:
    """The most a dispatch can cost under its limits at these rates, rounded up.

    The one arithmetic of a hold. The account makes its holds with it, and an
    event or a stored hold that states limits, rates and an amount is checked
    with it: an amount that is not this one was not made from them.
    """
    amount = (input_tokens * input_usd_per_mtok + output_tokens * output_usd_per_mtok) / _MILLION
    return amount.quantize(_MICRO, rounding=ROUND_CEILING)


def release(reported: str | None) -> str | None:
    """A version somebody else reported, when it is a plain release number.

    ``None`` for anything else: what a client or a runtime says about itself is
    not written into the log as it came. Unknown is the honest value for it.
    """
    if reported is None or re.fullmatch(_RELEASE, reported) is None:
        return None
    return reported


class DispatchRef(Contract):
    """One dispatch: which attempt of a step, on which model, login and account.

    The step's name in the plan is the planner's own word and is not here.
    """

    agent_run_id: AgentRunId
    #: Unique across a node's rounds: each round of a review has ``max_retries + 1`` attempts.
    attempt: int = Field(ge=1, le=MAX_ATTEMPTS)
    role: Role
    model: Slug
    manufacturer: Slug
    provider: Slug
    runtime_adapter: Slug
    #: The alias of the account in the registry. Never a credential.
    account: Slug
    auth: Literal["native_subscription", "api_key"]
    use_mode: UseMode
    pricing: Pricing


class QuotaObservation(Contract):
    """What a runtime said about remaining capacity. Saying nothing is ``unknown``.

    An unknown quota is not an unlimited one and not an exhausted one. It stays
    unknown in every metric and report.
    """

    state: Literal["unknown", "reported"]
    remaining: int | None = Field(ge=0, default=None)
    limit: int | None = Field(ge=1, default=None)
    resets_at: Timestamp | None = None

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        stated = (self.remaining, self.limit, self.resets_at)
        if self.state == "unknown" and any(value is not None for value in stated):
            raise ValueError("an unknown quota states nothing")
        if self.state == "reported" and self.remaining is None:
            raise ValueError("a reported quota states what remains")
        return self


def held_as_quoted(
    pricing: Pricing,
    input_tokens: int,
    output_tokens: int,
    input_usd_per_mtok: Decimal | None,
    output_usd_per_mtok: Decimal | None,
    held_usd: Decimal,
) -> None:
    """Refuse a hold that is not what its own limits and rates make. Raises ``ValueError``.

    A subscription has no price per use: no rates, and nothing held. A metered
    hold states both rates, and the amount is their quote to the micro-dollar.
    """
    if pricing == "unknown":
        raise ValueError("a dispatch whose price is unknown has no place")
    if pricing == "subscription":
        if held_usd != 0 or input_usd_per_mtok is not None or output_usd_per_mtok is not None:
            raise ValueError("nothing is held for a subscription: it has no price per use")
        return
    if input_usd_per_mtok is None or output_usd_per_mtok is None:
        raise ValueError("a metered hold states the rates it was estimated from")
    quoted = quote(input_tokens, output_tokens, input_usd_per_mtok, output_usd_per_mtok)
    if held_usd != quoted:
        raise ValueError("a metered hold is what its limits can cost at its rates")


class Pins(Contract):
    """The versions a run was pinned to when it was accepted (``ConfigVersions``).

    Each is the version of a document the operator or the project wrote, or the
    router's own release. The client bundle's version is the one the
    installation knows; it is kept when it is a release number.
    """

    router: Version
    registry: Version
    trusted_policy: Version
    project_config: Version
    project_policy: Version
    client_bundle: Release | None = None


# --- events ----------------------------------------------------------------------------------


class RunAccepted(Contract):
    """A run was accepted, with everything it is correlated by and its spending ceiling."""

    kind: Literal["run_accepted"]
    mode: Mode
    principal: Slug
    ticket: JiraKey | None = None
    client: ClientName
    #: What the client said its versions are, when they are release numbers.
    client_version: Release | None = None
    bundle_version: Release | None = None
    versions: Pins
    lineage_depth: int = Field(ge=0, le=MAX_LINEAGE_DEPTH)
    #: What the run may spend: the policy's ceiling, lowered by what the person stated.
    ceiling_usd: Usd
    policy_ceiling_usd: Usd
    stated_usd: Usd | None = None
    max_agent_runs: int = Field(ge=1)
    max_parallel: int = Field(ge=1)

    @model_validator(mode="after")
    def _within_policy(self) -> Self:
        expected = self.policy_ceiling_usd
        if self.stated_usd is not None:
            expected = min(expected, self.stated_usd)
        if self.ceiling_usd != expected:
            raise ValueError(
                "a run is accepted under the policy's ceiling, lowered by what was stated"
            )
        return self


class ReserveSet(Contract):
    """Money kept back for a step the gate demands, so that other work cannot spend it."""

    kind: Literal["reserve_set"]
    usd: Usd
    #: Everything kept back for required steps after this.
    reserved_usd: UsdSum

    @model_validator(mode="after")
    def _part(self) -> Self:
        if self.usd > self.reserved_usd:
            raise ValueError("a reserve is part of what is kept back")
        return self


class Governing(Contract):
    """The documents a decision about a dispatch was made under, at that moment.

    A run is pinned to versions when it is accepted, and each dispatch is judged
    again by what the operator has in force. Two decisions that look the same
    under different documents are told apart by this.
    """

    #: The policy in force for the dispatch, as the run's records name it.
    policy_version: PolicyVersion
    #: The registry the run pinned, and the operator's registry of the moment.
    registry_version: Version
    registry_in_force: Version | None = None


class DispatchReserved(Contract):
    """A dispatch was given its place in the budget, before it happened."""

    kind: Literal["dispatch_reserved"]
    dispatch: DispatchRef
    decision: DispatchKind
    #: The model this one takes over from, for a fallback.
    replaces: Slug | None = None
    reasons: tuple[RoutingReason, ...] = ()
    risk: RiskLevel | None = None
    #: A kind of work the pinned registry names, or nothing.
    task_class: Slug | None = None
    #: A step the gate demands (a review, a reassessment), not one of the work's own.
    required: bool
    governing: Governing
    #: The most the dispatch may read and write, and the rates the hold is made of.
    input_tokens: TokenLimit
    output_tokens: TokenLimit
    input_usd_per_mtok: Usd | None = None
    output_usd_per_mtok: Usd | None = None
    #: What those limits can cost at those rates, rounded up (``quote``).
    held_usd: Usd
    #: Everything the account counts after this hold, and the ceiling it is under.
    committed_usd: UsdSum
    ceiling_usd: Usd

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if (self.decision == "fallback") != (self.replaces is not None):
            raise ValueError("a fallback names the model it replaces, and only a fallback does")
        held_as_quoted(
            self.dispatch.pricing,
            self.input_tokens,
            self.output_tokens,
            self.input_usd_per_mtok,
            self.output_usd_per_mtok,
            self.held_usd,
        )
        if self.held_usd > self.committed_usd:
            raise ValueError("a hold is part of what the account counts")
        if not unique(self.reasons):
            raise ValueError("a reason is given once")
        return self


class DispatchRefused(Contract):
    """A dispatch was not given a place in the budget, and therefore did not happen."""

    kind: Literal["dispatch_refused"]
    agent_run_id: AgentRunId
    role: Role
    model: Slug
    pricing: Pricing
    required: bool
    reason: RefusalReason
    governing: Governing
    #: What the dispatch would have held; ``None`` when it cannot be priced. A
    #: quote can be more than any one charge or ceiling: the limits of a
    #: dispatch times the highest rate a registry may state. It is refused, and
    #: the refusal says how much it was.
    needed_usd: UsdSum | None = None
    committed_usd: UsdSum
    #: Kept back for required steps at that moment.
    reserved_usd: UsdSum
    ceiling_usd: Usd

    @model_validator(mode="after")
    def _priced_or_not(self) -> Self:
        if (self.reason == "unpriced") != (self.pricing == "unknown"):
            raise ValueError("unpriced is the refusal of a model whose price is unknown")
        if (self.needed_usd is None) != (self.pricing == "unknown"):
            raise ValueError("what a dispatch needs is known exactly when its price is")
        if self.reason in ("ceiling", "required_reserve") and not self.needed_usd:
            raise ValueError("a dispatch that needs no money is not refused for money")
        return self


class DispatchLaunched(Contract):
    """A dispatch is about to be started. Recorded before the runtime is, never after.

    From here on the dispatch may have cost something whatever is reported
    later: only a hold that never got this far can be given back.
    """

    kind: Literal["dispatch_launched"]
    agent_run_id: AgentRunId
    role: Role
    model: Slug


class DispatchSettled(Contract):
    """A dispatch ended, and this is what is known about what it used."""

    kind: Literal["dispatch_settled"]
    dispatch: DispatchRef
    state: Literal["succeeded", "failed", "cancelled", "uncertain"]
    error: DispatchError | None = None
    #: Whether the dispatch was recorded as launched before it ended.
    launched: bool
    latency_ms: int | None = Field(ge=0, default=None)
    #: Token counts as the runtime reported them; ``None`` is "not reported".
    input_tokens: int | None = Field(ge=0, default=None)
    cached_input_tokens: int | None = Field(ge=0, default=None)
    output_tokens: int | None = Field(ge=0, default=None)
    #: How many work products the dispatch recorded: a diff, a log, a report.
    #: One is enough to know that it ran.
    artifacts: int = Field(ge=0)
    #: The cost as it was reported, with its basis.
    reported: Cost
    resolution: Resolution
    held_usd: Usd
    #: What the account counts for this dispatch from now on.
    counted_usd: Usd
    model_answered: Literal["requested", "another", "unreported"]
    #: The runtime's version as it reported it, when that is a release number.
    runtime_version: Release | None = None
    quota: QuotaObservation

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if (self.state == "succeeded") == (self.error is not None):
            raise ValueError("a settled dispatch has an error unless it succeeded")
        # What was held is a fact of the reservation and holds whatever was
        # reported afterwards: these come before anything about the report.
        if self.dispatch.pricing == "unknown":
            raise ValueError("a dispatch whose price is unknown was never given a place")
        metered = self.dispatch.pricing == "metered"
        if not metered and self.held_usd != 0:
            raise ValueError("nothing is held for a subscription: it has no price per use")
        amount = self.reported.usd if self.reported.basis in ("measured", "estimated") else None
        if amount is not None:
            # An amount somebody reported is what counts, whatever else is true.
            if self.resolution != self.reported.basis or self.counted_usd != amount:
                raise ValueError("a reported amount is counted as it was reported")
            return self
        if self.resolution in ("measured", "estimated"):
            raise ValueError("a dispatch is counted as reported only when an amount was reported")
        if (self.resolution == "subscription") == metered:
            raise ValueError(
                "a subscription dispatch that reported no amount counts as subscription, "
                "and only that one does"
            )
        if self.resolution == "unresolved" and self.counted_usd != self.held_usd:
            raise ValueError("an unresolved dispatch keeps what was held for it")
        if self.resolution != "unresolved" and self.counted_usd != 0:
            raise ValueError(f"a '{self.resolution}' dispatch counts nothing")
        if self.resolution == "released":
            ran = (
                self.launched
                or self.state != "cancelled"
                or self.latency_ms is not None
                or self.model_answered != "unreported"
                or self.artifacts > 0
                or any(
                    count is not None
                    for count in (self.input_tokens, self.cached_input_tokens, self.output_tokens)
                )
            )
            if ran:
                raise ValueError(
                    "a hold is given back only for a dispatch that was cancelled before it "
                    "was launched and left no trace of having run"
                )
        return self


class AnswerRejected(Contract):
    """The router did not take a dispatch's answer, and why, in its own codes (ADR 0029).

    Of a dispatch that was settled: the answer is the model's, the decision the
    router's. Nothing of what the answer says is here: a planner's node IDs,
    titles and capability names are its own words, and only how many there were
    is recorded.
    """

    kind: Literal["answer_rejected"]
    agent_run_id: AgentRunId
    role: Role
    model: Slug
    reason: RejectionReason
    #: How many nodes the answer proposed; 0 when it is no plan.
    nodes: int = Field(ge=0, le=64)
    #: How many of them the reason is about; 0 when it is about the answer as a whole.
    at_fault: int = Field(ge=0, le=64)
    #: How many capabilities its nodes ask for that the policy does not give their roles.
    capabilities: int = Field(ge=0, default=0)
    #: When the router turned it down. The event's own time is when the log recorded it,
    #: which is later when a write failed and was made again (ADR 0029).
    decided_at: Timestamp | None = None

    #: Added after rejections were first logged (TCD-107): one logged without it keeps its digest.
    added_fields: ClassVar[frozenset[str]] = frozenset({"decided_at"})

    @model_validator(mode="after")
    def _counted(self) -> Self:
        counted(self.reason, self.nodes, self.at_fault, self.capabilities)
        return self


class ChargeReconciled(Contract):
    """A charge became known after its dispatch ended. The run's result is not rewritten."""

    kind: Literal["charge_reconciled"]
    agent_run_id: AgentRunId
    model: Slug
    charged: Cost
    previous: Literal["unresolved", "estimated"]
    previously_usd: Usd

    @model_validator(mode="after")
    def _measured(self) -> Self:
        if self.charged.basis != "measured":
            raise ValueError("a charge is reconciled with a measured amount")
        return self


class ChargeWrittenOff(Contract):
    """The operator closed an amount that was still open on a run that has ended.

    A held amount nobody reported a charge for is no longer waited for; an
    estimate stands as the last word. It is a person's decision with a name to
    it, never a side effect of forgetting old records.
    """

    kind: Literal["charge_written_off"]
    agent_run_id: AgentRunId
    model: Slug
    principal: Slug
    previous: Literal["unresolved", "estimated"]
    usd: Usd


class CeilingRaised(Contract):
    """The person who owns the run raised what it may spend, inside the policy's ceiling."""

    kind: Literal["ceiling_raised"]
    principal: Slug
    from_usd: Usd
    to_usd: Usd

    @model_validator(mode="after")
    def _raised(self) -> Self:
        if self.to_usd <= self.from_usd:
            raise ValueError("a ceiling is raised to a higher amount")
        return self


class BudgetRestricted(Contract):
    """The operator's policy of today allows the run less than it was accepted with.

    A run goes on under what is left of its accepted policy (ADR 0009). The
    account follows before the next dispatch is given a place: every bound is
    the lower of what it was and what the policy in force says.
    """

    kind: Literal["budget_restricted"]
    #: The name of the policy in force, as the run's records carry it.
    policy_version: PolicyVersion
    from_usd: Usd
    to_usd: Usd
    max_agent_runs: int = Field(ge=1)
    max_parallel: int = Field(ge=1)

    @model_validator(mode="after")
    def _lowered(self) -> Self:
        if self.to_usd > self.from_usd:
            raise ValueError("a restriction never raises a ceiling")
        return self


class RunFinished(Contract):
    """How a run ended: outcome, quality, safety and money, in numbers and codes."""

    kind: Literal["run_finished"]
    mode: Mode
    #: How the run ended for the person: ``completed`` is a plan, a patch written into the
    #: working tree, or a run that changed nothing and answered (ADR 0023).
    status: Literal["completed", "blocked", "failed", "cancelled"]
    #: What the gate decided about the patch; ``None`` when the gate was never asked.
    #: The two are separate facts: a patch the gate accepted is still a blocked
    #: run when its delivery failed or its outcome is not known.
    gate: Literal["accepted", "blocked"] | None = None
    #: Whether the run returned a text answer (``TaskResult.answer``). Added in ADR 0023;
    #: records written before it have none.
    answered: bool = False
    blockers: tuple[BlockerCode, ...] = ()
    error: DispatchError | None = None
    claimed_risk: RiskLevel | None = None
    risk: RiskLevel | None = None
    complexity: Complexity | None = None
    task_class: Slug | None = None
    review_required: bool | None = None
    human_approval_required: bool | None = None
    dispatches: int = Field(ge=0)
    retries: int = Field(ge=0)
    revisions: int = Field(ge=0)
    fallbacks: int = Field(ge=0)
    reviews: int = Field(ge=0)
    approvals: int = Field(ge=0)
    independent_approvals: int = Field(ge=0)
    findings_blocker: int = Field(ge=0)
    findings_warning: int = Field(ge=0)
    findings_suggestion: int = Field(ge=0)
    unresolved_blockers: int = Field(ge=0)
    checks_passed: int = Field(ge=0)
    checks_failed: int = Field(ge=0)
    #: What the recorded dispatches reported, each basis apart (``CostSummary.of``).
    cost: CostSummary
    #: What the account counts, and the part of it that is held for unknown charges.
    counted_usd: UsdSum
    unresolved_usd: UsdSum
    ceiling_usd: Usd
    duration_ms: int = Field(ge=0)
    #: When the run ended, as its result says (ADR 0029). The event's own time is when the
    #: log recorded it, which a later start makes later when the run's account could not end
    #: with it; a cutoff by age is by this. Records written before it have none.
    finished_at: Timestamp | None = None

    added_fields: ClassVar[frozenset[str]] = frozenset({"answered", "finished_at"})

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.unresolved_usd > self.counted_usd:
            raise ValueError("what is held for unknown charges is part of what is counted")
        if self.mode is Mode.PLAN and self.gate is not None:
            raise ValueError("no gate decides about a plan run")
        if self.answered and (self.mode is Mode.PLAN or self.status in ("failed", "cancelled")):
            raise ValueError("only an execute run that completed or was blocked answers")
        if (
            self.mode is Mode.EXECUTE
            and self.status == "completed"
            and self.gate != "accepted"
            and not (self.answered and self.gate is None)
        ):
            raise ValueError(
                "an execute run is completed with a patch the gate accepted, or with an answer"
            )
        if self.status == "cancelled" and self.gate is not None:
            raise ValueError("a cancelled run carries no gate decision")
        if (self.status == "failed") != (self.error is not None):
            raise ValueError("a run has an error exactly when it failed")
        if self.status == "completed" and self.blockers:
            raise ValueError("a completed run has no blockers")
        if self.status == "blocked" and not self.blockers:
            raise ValueError("a blocked run names its blockers")
        if not unique(self.blockers):
            raise ValueError("a blocker code is listed once")
        return self


class ClientOverhead(Contract):
    """What the installed client bundle costs in context tokens, measured by the bundle.

    Three different numbers, each only when it was measured:

    * ``installed_context_tokens``: what the installed command and tool
      descriptions add to every prompt, routed or not;
    * ``ordinary_prompt_tokens``: what the bundle adds on top of that to a
      prompt that does not ask for routing. A measured zero is a measurement;
    * ``routed_prompt_tokens``: what an explicit activation adds to the prompt
      that asks for it.

    An ordinary prompt has no run, so this event has none either.
    """

    kind: Literal["client_overhead"]
    client: ClientName
    client_version: Release | None = None
    bundle_version: Release | None = None
    installed_context_tokens: int | None = Field(ge=0, default=None)
    ordinary_prompt_tokens: int | None = Field(ge=0, default=None)
    routed_prompt_tokens: int | None = Field(ge=0, default=None)
    basis: Literal["measured", "estimated"]

    @model_validator(mode="after")
    def _says_something(self) -> Self:
        parts = (
            self.installed_context_tokens,
            self.ordinary_prompt_tokens,
            self.routed_prompt_tokens,
        )
        if all(part is None for part in parts):
            raise ValueError("an observation states at least one number")
        return self


class UsageEvent(VersionedContract):
    """One line of the usage log."""

    at: Timestamp
    tenant: Slug
    project: Slug
    run_id: RunId | None = None
    event: Annotated[
        RunAccepted
        | ReserveSet
        | DispatchReserved
        | DispatchRefused
        | DispatchLaunched
        | DispatchSettled
        | AnswerRejected
        | ChargeReconciled
        | ChargeWrittenOff
        | CeilingRaised
        | BudgetRestricted
        | RunFinished
        | ClientOverhead,
        Field(discriminator="kind"),
    ]

    @model_validator(mode="after")
    def _of_a_run(self) -> Self:
        if (self.run_id is None) != (self.event.kind == "client_overhead"):
            raise ValueError("every event but a client's overhead belongs to a run")
        return self
