"""Which model does one dispatch go to: a pure function of the run's terms and what it observed.

Every model of the pinned registry is considered, in the registry's order, and
each is either excluded for a stated reason or priced. Of those that remain the
one with the least expected cost is chosen; a tie goes to the higher qualified
tier, then to the registry's order. When the task came from a client with a
manufacturer of its own (``caller``), every role but a reviewer is chosen among
that manufacturer's models while one of them remains, and among the others only
when none does: one excluded for any reason below, such as a quota the run saw
run out, leaves the choice to the rest. A reviewer is chosen by cost alone, of
another manufacturer than the work it reviews. Nothing here asks a model, reads
a clock or draws a random number: the same terms, need and signals give the
same route.

The exclusions, in the order they are asked:

1. the run's data-eligibility decision (``eligible``);
2. the dispatch rule (``DispatchTerms.refusal``): the model may have the data
   now, is qualified for the role at the risk known now and for the kind of
   work, and, for a fallback, is a registered step the person agreed to pay
   for. It is the rule the gate holds a run's records to;
3. the capabilities the work needs, which the model must have and the
   project's policy must allow the role's tool profile;
4. the model's context window and output limit: a dispatch's token limits
   are sized to the model (``sized``), and a model whose window leaves nothing
   to read beside the output, or less than the dispatch's prompt when it is
   known (``Need.reads``), or that its own question was found too large for
   (``Need.unfit``), does not fit;
5. a manufacturer the work must be independent of (a reviewer of a writer), or
   one a review that may read its work is kept for (a writer, ``Side``);
6. what the run itself observed: a model it cannot launch here (paid by use
   through a client that cannot be held to the dispatch's limits, or passed
   over unsent), a model it saw run out of quota or be rate-limited, in any
   of its dispatches, and a model whose registry concurrency its own
   dispatches fill;
7. a price: a model whose price per use is not known cannot be held in the
   budget, so it is never chosen (the budget would refuse it as ``unpriced``).

What a registry says of a model's limits (capabilities, concurrency, context
window, output limit) is taken at the stricter word of the pinned registry and
the operator's registry of the moment, as its price is.

Expected cost is the upper estimate of one attempt under the dispatch's token
limits as sized to the model (``budget.account.estimate``: input includes the
context), priced by
the worse word of the pinned registry and the operator's registry of the
moment, plus the cheapest independent review the attempt entails when the
policy demands one at this risk. A subscription costs nothing per use; its
quota is an availability question (6), answered from what the run observed.
Retries are not guessed: each one is routed and held in the budget again
before it runs, and a run without the money for one ends blocked.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Literal

from ..budget.account import entries, estimate, priced
from ..config.snapshot import ADAPTERS
from ..contracts.base import WRITING_ROLES, RiskLevel, Role, Sensitivity, UseMode, risk_rank
from ..contracts.dispatch import DispatchTerms
from ..contracts.project import CHILD_PROFILES, EffectivePolicy
from ..contracts.registry import ModelEntry
from ..contracts.run import PROFILE_FOR_ROLE
from ..contracts.task import TaskRequest
from ..contracts.telemetry import RoutingReason
from ..tools.handed import handed

#: Why a model was not chosen, in the router's words. Anything else is not a reason.
EXCLUSIONS = (
    "a retry runs on the model it retries",
    "the model it takes over from",
    "the work already failed on it",
    "not eligible for the run's data",
    "refused by the dispatch rule",
    "lacks a capability the work needs",
    "capability not allowed for the role by policy",
    "the dispatch does not fit the model's limits",
    "of a manufacturer the work must be independent of",
    "of the manufacturer its review is kept for",
    "not of the manufacturer the review is kept for",
    "cannot be launched or held here",
    "quota exhausted or rate-limited in this run",
    "registry concurrency in use",
    "price per use not known",
    "no independent reviewer for its work",
)


@dataclass(frozen=True)
class Tokens:
    """The most one dispatch may read and write: what it is priced and held by.

    On a model the limits are cut to what it can read and write (``sized``).
    What the router hands the model is held to the cut input before any client
    starts: a question before its model is chosen, a worker's prompt before it
    is dispatched.
    """

    input: int
    output: int


@dataclass(frozen=True)
class Need:
    """What one dispatch needs. Everything here is the router's, none of it a model's word."""

    role: Role
    #: The effective risk known when the dispatch is decided; ``None`` before the first one.
    risk: RiskLevel | None
    sensitivity: Sensitivity
    use_mode: UseMode
    #: Models the run's eligibility decision allowed to receive its data.
    eligible: frozenset[str]
    #: The most the dispatch may read and write, before it is sized to a model (``sized``).
    input_tokens: int
    output_tokens: int
    capabilities: tuple[str, ...] = ()
    task_class: str | None = None
    #: The model of the failed attempt this one takes over from, for a fallback.
    replaces: str | None = None
    #: What the attempt it takes over from failed with, as the run observed it.
    cause: Literal["failure", "rate_limited", "quota_exhausted"] | None = None
    #: The one model a retry may run on: the model of the attempt it retries.
    only: str | None = None
    #: Whether the request stated a budget: a step to a model that may bill needs it.
    consent: bool = False
    #: Manufacturers the chosen model must not be of: a reviewer's contributors.
    independent_of: frozenset[str] = frozenset()
    #: Models this work already failed on and fell back from: a fallback does not go back.
    tried: frozenset[str] = frozenset()
    #: A writer: the manufacturers the reviews that may read its work are kept for, which it
    #: must be of none of.
    keep_for_review: frozenset[str] = frozenset()
    #: A reviewer: the one manufacturer it must be of (the side kept for it).
    of_manufacturer: str | None = None
    #: A writer: what each review of its work needs (``ProposedNode.capabilities``), one
    #: set per review: each is routed on its own. None: one review that needs nothing more.
    review_capabilities: tuple[tuple[str, ...], ...] = ()
    #: Models the dispatch's own question was larger than they can be held to read.
    unfit: frozenset[str] = frozenset()
    #: The most the dispatch's prompt, when it is known, may take to read (every byte a
    #: token): a model whose sized input is less does not fit.
    reads: int = 0
    #: The manufacturer of the client the task came from (``caller``): any role but a
    #: reviewer goes to one of its models while one is left to choose.
    prefer: str | None = None
    #: A writer of a split plan: its work is reviewed whatever the risk (ADR 0022).
    reviewed: bool = False


@dataclass(frozen=True)
class Signals:
    """What the run itself observed about its models. Never a model's or a client's word.

    ``exhausted`` holds the models an attempt of this run failed on with
    ``quota_exhausted`` or ``rate_limited``, its own questions' attempts
    included; ``running`` the run's own dispatches in flight per model;
    ``unlaunchable`` the models it cannot launch a dispatch on here: paid by
    use through a client that cannot be held to the dispatch's limits
    (``runtime.dispatch.unheld``), or passed over before they were sent.
    """

    exhausted: frozenset[str] = frozenset()
    running: Mapping[str, int] = field(default_factory=dict)
    unlaunchable: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Considered:
    """One model as routing saw it: why it was excluded, or what it is expected to cost."""

    model: str
    excluded: str | None = None
    #: The dispatch rule's own word, when that rule excluded it.
    refusal: str | None = None
    #: One attempt and the review it entails: what the choice is made by.
    expected_usd: Decimal | None = None
    #: The reviewer its work would be reviewed by, when the policy demands a review.
    reviewer: str | None = None
    #: What of ``expected_usd`` is that review.
    review_usd: Decimal = Decimal(0)
    tier: int = 0
    #: Qualified for the role at a lower risk than the one known now.
    weaker: bool = False
    #: The dispatch's token limits on this model (``sized``), when it was priced.
    tokens: Tokens | None = None


@dataclass(frozen=True)
class Routed:
    """A route, or why there is none, with every model that was considered."""

    model: str | None
    reasons: tuple[RoutingReason, ...]
    considered: tuple[Considered, ...]
    expected_usd: Decimal | None = None
    reviewer: str | None = None
    review_usd: Decimal = Decimal(0)
    #: Why there is no route when no single model says it (a plan's review side).
    note: str | None = None
    #: The token limits the dispatch is priced, held and run by on the chosen model.
    tokens: Tokens | None = None
    #: The chosen model is of the manufacturer the dispatch prefers (``Need.prefer``).
    preferred: bool = False

    def __post_init__(self) -> None:
        if self.model is not None and self.tokens is None:
            raise ValueError("a route to a model carries the limits sized to it")

    @property
    def attempt_usd(self) -> Decimal | None:
        """One attempt of the chosen model alone, without the review it entails."""
        return None if self.expected_usd is None else self.expected_usd - self.review_usd

    @property
    def why_not(self) -> str:
        """Why no model was chosen, in the router's words: each reason with its models."""
        if self.note is not None:
            return self.note
        found: dict[str, list[str]] = {}
        for each in self.considered:
            if each.excluded is not None:
                found.setdefault(each.excluded, []).append(each.model)
        if not found:
            return "the registry has no model"
        return "; ".join(f"{reason}: {', '.join(models)}" for reason, models in found.items())


def caller(request: TaskRequest) -> str | None:
    """The manufacturer of the client a request came from; ``None`` for any other caller.

    A native client is the maker's whose subscription it signs in to
    (``config.ADAPTERS``): Claude Code is Anthropic's, Codex OpenAI's. Which
    client asked is the request's word, so it only steers the choice among
    models the rules leave, never whether a model may be chosen.
    """
    adapter = ADAPTERS.get(request.client.name)
    return None if adapter is None else adapter.subscription_issuer


def preferred(terms: DispatchTerms, need: Need) -> frozenset[str]:
    """The models a dispatch goes to while one is left: its caller's manufacturer's.

    None for a reviewer, which is chosen by cost among those independent of the
    work it reviews, or for a dispatch without a caller of its own.
    """
    if need.prefer is None or need.role is Role.REVIEWER:
        return frozenset()
    return frozenset(
        entry.id for entry in terms.registry.models if entry.manufacturer == need.prefer
    )


def better(one: Routed, other: Routed) -> bool:
    """Whether one route is chosen over another: the preferred manufacturer's, then the cheaper."""
    return (not one.preferred, one.expected_usd or Decimal(0)) < (
        not other.preferred,
        other.expected_usd or Decimal(0),
    )


def tier(entry: ModelEntry, role: Role, risk: RiskLevel | None, task_class: str | None) -> int:
    """The highest tier the model is qualified at for this work; 0 when it is not."""
    return max(
        (
            q.tier
            for q in entry.qualifications
            if q.role is role
            and (risk is None or risk_rank(q.max_risk) >= risk_rank(risk))
            and (not q.task_classes or task_class in q.task_classes)
        ),
        default=0,
    )


def expected(
    terms: DispatchTerms, model: str, input_tokens: int, output_tokens: int
) -> Decimal | None:
    """One attempt's upper estimate at the worse price of the registries; ``None``: unknown."""
    _, asked = entries(terms, model)
    return estimate(priced([entry.cost for entry in asked]), input_tokens, output_tokens)


def review_needed(terms: DispatchTerms, need: Need) -> bool:
    """Whether this work is owed an independent review: always when its plan is split
    (``Need.reviewed``), otherwise when the policy demands one at the risk known now."""
    return need.role in WRITING_ROLES and (
        need.reviewed or (need.risk is not None and terms.policy.controls(need.risk)[0])
    )


def allowed(policy: EffectivePolicy, role: Role) -> frozenset[str]:
    """The capabilities the policy gives the tool profile a role runs with."""
    profile = PROFILE_FOR_ROLE[role]
    for child in CHILD_PROFILES:
        if child == profile:
            return frozenset(policy.capabilities_of(child))
    return frozenset()


@dataclass(frozen=True)
class Limits:
    """What the registries say of a model's limits, at the stricter word of each."""

    capabilities: frozenset[str]
    concurrency: int
    context_window: int
    max_output_tokens: int | None


def limits(terms: DispatchTerms, model: str) -> Limits:
    """A model's limits by the pinned entry and the current one, when it is the same model."""
    pinned, asked = entries(terms, model)
    outputs = [entry.max_output_tokens for entry in asked if entry.max_output_tokens is not None]
    capabilities = frozenset(pinned.capabilities)
    for entry in asked:
        capabilities &= frozenset(entry.capabilities)
    return Limits(
        capabilities=capabilities,
        concurrency=min(entry.concurrency for entry in asked),
        context_window=min(entry.context_window for entry in asked),
        max_output_tokens=min(outputs) if outputs else None,
    )


def sized(found: Limits, input_tokens: int, output_tokens: int) -> Tokens | None:
    """A dispatch's token limits on one model, or ``None`` when the dispatch does not fit it.

    What it may write is cut to the model's output limit, and what it may read
    to what the context window leaves beside that: the limits are the most,
    and a model is not refused for a window smaller than the most. It does
    not fit a model whose window leaves nothing to read. Whether what the
    router hands the model fits the cut input is asked of that text itself.
    """
    output = output_tokens
    if found.max_output_tokens is not None:
        output = min(output, found.max_output_tokens)
    room = found.context_window - output
    if room <= 0:
        return None
    return Tokens(min(input_tokens, room), output)


def tools_handed(terms: DispatchTerms, entry: ModelEntry, role: Role) -> int:
    """What a dispatch of the role on the model is handed for the run's tools before it reads
    anything, every byte a token (``tools.handed``, ADR 0029): counted in its size with its
    question or prompt."""
    return handed(entry.runtime_adapter, terms.given(role))


def _available(signals: Signals, entry: ModelEntry, found: Limits) -> str | None:
    if entry.id in signals.unlaunchable:
        return "cannot be launched or held here"
    if entry.id in signals.exhausted:
        return "quota exhausted or rate-limited in this run"
    if signals.running.get(entry.id, 0) >= found.concurrency:
        return "registry concurrency in use"
    return None


def _consider(terms: DispatchTerms, need: Need, signals: Signals, entry: ModelEntry) -> Considered:
    model = entry.id
    if need.only is not None and model != need.only:
        return Considered(model, "a retry runs on the model it retries")
    if need.replaces is not None and model == need.replaces:
        return Considered(model, "the model it takes over from")
    if need.replaces is not None and model in need.tried:
        return Considered(model, "the work already failed on it")
    if model not in need.eligible:
        return Considered(model, "not eligible for the run's data")
    refusal = terms.refusal(
        model,
        need.role,
        sensitivity=need.sensitivity,
        use_mode=need.use_mode,
        risk=need.risk,
        task_class=need.task_class,
        replaces=need.replaces,
        consent=need.consent,
    )
    if refusal is not None:
        weaker = (
            refusal == "qualification"
            and need.risk is not None
            and terms.qualified(model, need.role, None, need.task_class)
        )
        return Considered(model, "refused by the dispatch rule", refusal=refusal, weaker=weaker)
    found = limits(terms, model)
    if not set(need.capabilities) <= found.capabilities:
        return Considered(model, "lacks a capability the work needs")
    if not set(need.capabilities) <= allowed(terms.policy, need.role):
        return Considered(model, "capability not allowed for the role by policy")
    tokens = sized(found, need.input_tokens, need.output_tokens)
    if tokens is None or model in need.unfit or tokens.input < need.reads:
        return Considered(model, "the dispatch does not fit the model's limits")
    if tokens.input < need.reads + tools_handed(terms, entry, need.role):
        # Handed to its client before it reads anything: what it may read beside it is less.
        return Considered(model, "the tools it would be handed are more than it may read")
    if entry.manufacturer in need.independent_of:
        return Considered(model, "of a manufacturer the work must be independent of")
    if entry.manufacturer in need.keep_for_review:
        return Considered(model, "of the manufacturer its review is kept for")
    if need.of_manufacturer is not None and entry.manufacturer != need.of_manufacturer:
        return Considered(model, "not of the manufacturer the review is kept for")
    busy = _available(signals, entry, found)
    if busy is not None:
        return Considered(model, busy)
    usd = expected(terms, model, tokens.input, tokens.output)
    if usd is None:
        return Considered(model, "price per use not known")
    # The tier too is the stricter word of the pinned and the current entry.
    _, asked = entries(terms, model)
    least = min(tier(each, need.role, need.risk, need.task_class) for each in asked)
    return Considered(model, expected_usd=usd, tier=least, tokens=tokens)


def _cheapest(
    considered: Iterable[Considered], order: Mapping[str, int], mine: frozenset[str]
) -> Considered | None:
    usable = [each for each in considered if each.excluded is None]
    if not usable:
        return None
    return min(
        usable,
        key=lambda each: (
            bool(mine) and each.model not in mine,
            each.expected_usd,
            -each.tier,
            order[each.model],
            each.model,
        ),
    )


def route(terms: DispatchTerms, need: Need, signals: Signals | None = None) -> Routed:
    """The model a dispatch goes to, or none, with the reasons and every model considered.

    When the work is owed an independent review (``review_needed``: its plan
    is split, or the policy demands one at this risk), each candidate is
    priced with the cheapest reviewer of another manufacturer (of the one kept
    for the review, when one is) that may have the data, has what the review
    needs and is qualified at this risk. A
    candidate without one is excluded: a missing reviewer blocks, it is never
    a reason to go without the review. The caller's manufacturer's models go
    first (``preferred``), each priced with its review alike.
    """
    signals = signals or Signals()
    order = {entry.id: place for place, entry in enumerate(terms.registry.models)}
    considered = [_consider(terms, need, signals, entry) for entry in terms.registry.models]
    if review_needed(terms, need):
        priced_with_review = []
        for each in considered:
            if each.excluded is not None:
                priced_with_review.append(each)
                continue
            entry = terms.registry.get(each.model)
            assert entry is not None
            # Each review of its work on its own: one with what each needs, of another
            # manufacturer; priced by the dearest of them.
            reviewer: Routed | None = None
            for capabilities in need.review_capabilities or ((),):
                found = route(
                    terms,
                    Need(
                        role=Role.REVIEWER,
                        risk=need.risk,
                        sensitivity=need.sensitivity,
                        use_mode=need.use_mode,
                        eligible=need.eligible,
                        input_tokens=need.input_tokens,
                        output_tokens=need.output_tokens,
                        capabilities=capabilities,
                        consent=need.consent,
                        # Of a manufacturer kept for its reviews, when there are any.
                        independent_of=frozenset({entry.manufacturer})
                        | (
                            frozenset(manufacturers(terms)) - need.keep_for_review
                            if need.keep_for_review
                            else frozenset()
                        ),
                    ),
                    # A review comes after the work: what is in flight now does not bind it.
                    replace(signals, running={}),
                )
                if found.model is None or found.expected_usd is None:
                    reviewer = None
                    break
                if (
                    reviewer is None
                    or reviewer.expected_usd is None
                    or found.expected_usd > reviewer.expected_usd
                ):
                    reviewer = found
            if reviewer is None or reviewer.model is None or reviewer.expected_usd is None:
                priced_with_review.append(
                    Considered(each.model, "no independent reviewer for its work")
                )
                continue
            assert each.expected_usd is not None
            priced_with_review.append(
                Considered(
                    each.model,
                    expected_usd=each.expected_usd + reviewer.expected_usd,
                    reviewer=reviewer.model,
                    review_usd=reviewer.expected_usd,
                    tier=each.tier,
                    tokens=each.tokens,
                )
            )
        considered = priced_with_review
    mine = preferred(terms, need)
    chosen = _cheapest(considered, order, mine)
    if chosen is None:
        return Routed(None, (), tuple(considered))
    return Routed(
        chosen.model,
        _reasons(need, considered, chosen, mine),
        tuple(considered),
        expected_usd=chosen.expected_usd,
        reviewer=chosen.reviewer,
        review_usd=chosen.review_usd,
        tokens=chosen.tokens,
        preferred=chosen.model in mine,
    )


_FALLBACK: dict[str, RoutingReason] = {
    "failure": "fallback_after_failure",
    "rate_limited": "fallback_after_rate_limit",
    "quota_exhausted": "fallback_quota_exhausted",
}


def _reasons(
    need: Need, considered: list[Considered], chosen: Considered, mine: frozenset[str]
) -> tuple[RoutingReason, ...]:
    """The router's own codes for a choice (``RoutingReason``), from what was considered.

    Of the caller's manufacturer's models, when the choice was among them.
    """
    usable = [each for each in considered if each.excluded is None]
    if chosen.model in mine:
        usable = [each for each in usable if each.model in mine]
    reasons: list[RoutingReason] = ["only_qualified" if len(usable) == 1 else "cheapest_qualified"]
    if any(each.weaker for each in considered):
        reasons.append("risk_requires_stronger")
    if any(each.excluded == "not eligible for the run's data" for each in considered):
        reasons.append("data_eligibility")
    if need.independent_of and need.role is Role.REVIEWER:
        reasons.append("independent_reviewer")
    if need.only is not None:
        reasons.append("retry_after_failure")
    if need.replaces is not None:
        reasons.append(_FALLBACK[need.cause or "failure"])
    if need.prefer is not None and need.role is not Role.REVIEWER:
        reasons.append(
            "caller_manufacturer" if chosen.model in mine else "caller_manufacturer_unavailable"
        )
    return tuple(reasons)


@dataclass(frozen=True)
class Side:
    """The manufacturers a run's reviews are kept for, and the routes that leave them free.

    Each review is kept one manufacturer (``kept``, in the order of the
    reviews), and routed to it. A writer is routed away from the manufacturer
    of every review that may read its work (``away``, in the order of the
    writers), so every review has a reviewer independent of every writer it
    may read, whatever each writer is routed to. The reviews' routes are what
    they are expected to cost: an upper bound, since the cheapest reviewer
    independent of the writers that did the work is never dearer than one of
    the side kept free.
    """

    kept: tuple[str, ...]
    writers: tuple[Routed, ...]
    reviews: tuple[Routed, ...]
    away: tuple[frozenset[str], ...]

    @property
    def manufacturer(self) -> str | None:
        """The one manufacturer kept for every review, or ``None`` when they differ."""
        return self.kept[0] if len(set(self.kept)) == 1 else None

    @property
    def usd(self) -> Decimal:
        return sum(
            (each.attempt_usd or Decimal(0) for each in (*self.writers, *self.reviews)),
            Decimal(0),
        )


def manufacturers(terms: DispatchTerms) -> tuple[str, ...]:
    """The manufacturers of the pinned registry, in the order it first names them."""
    return tuple(dict.fromkeys(entry.manufacturer for entry in terms.registry.models))


#: The most ways of keeping manufacturers for a plan's reviews that are tried, of those
#: that can do each review; past it, one manufacturer for every review, and the ways a
#: search finds in as many steps (``side``).
SIDES = 1024


def side(
    terms: DispatchTerms,
    writers: Sequence[Need],
    reviews: Sequence[Need],
    *,
    fixed: frozenset[str] = frozenset(),
    signals: Signals | None = None,
    reads: Sequence[frozenset[int]] | None = None,
    fixed_by: Sequence[frozenset[str]] | None = None,
    bounded: list[bool] | None = None,
) -> Side | None:
    """The cheapest manufacturers to keep for the reviews, or ``None`` when none can be.

    ``None`` is also what a search past ``SIDES`` gives when it stopped at its
    bound with no way found: ``bounded``, when given, is then told so (``True``
    is put in it), so that a caller does not say none exists.

    ``writers`` are the writes still to be routed, ``reviews`` the reviews of
    them still to be done. ``reads`` gives, for each writer, the reviews (by
    index) that may read its work: every one when it is not given. ``fixed_by``
    gives, for each review, the manufacturers of the writes it may read that
    are done or running: ``fixed`` for every one when it is not given. A review
    is never kept a manufacturer of its own fixed ones, nor a writer routed to
    one kept for a review that may read it. A later writer may so be of the
    manufacturer of a review that comes before it.

    The side that leaves the most writers to the manufacturer they prefer
    (``preferred``) is kept, so a review is another manufacturer's than the
    caller's whenever one can do it; of those, the cheapest. A tie goes to the
    side whose writers are routed to the models the registry names first, then
    to the registry's order of manufacturers, review by review.
    """
    order = {entry.id: place for place, entry in enumerate(terms.registry.models)}
    makers = manufacturers(terms)
    reading = list(reads) if reads is not None else [frozenset(range(len(reviews)))] * len(writers)
    owned = list(fixed_by) if fixed_by is not None else [fixed] * len(reviews)
    # A route depends on one review's manufacturer, or one writer's set: each is asked once.
    checks: dict[tuple[int, str], Routed] = {}
    routes: dict[tuple[int, frozenset[str]], Routed] = {}
    # Each review is kept only a manufacturer one of whose models can do it: the ways are
    # counted after that, so a plan of many reviews keeps the mixed ones that can be had.
    able: list[list[str]] = []
    for index, need in enumerate(reviews):
        able.append([])
        for maker in makers:
            if maker in owned[index]:
                continue
            checks[index, maker] = route(
                terms,
                replace(
                    need,
                    of_manufacturer=maker,
                    independent_of=need.independent_of | owned[index],
                ),
                signals,
            )
            if checks[index, maker].model is not None:
                able[index].append(maker)

    def writer(at: int, away: frozenset[str]) -> Routed:
        if (at, away) not in routes:
            routes[at, away] = route(terms, replace(writers[at], keep_for_review=away), signals)
        return routes[at, away]

    read_by = [
        [at for at in range(len(writers)) if index in reading[at]] for index in range(len(reviews))
    ]

    stopped = [False]

    def searched() -> Iterator[tuple[str, ...]]:
        """Ways found depth first within ``SIDES`` steps: the review with the fewest makers
        first, each kept a maker another review is kept first, so the writers have fewer to
        keep away from. A way is not gone on with once a writer every review of which is
        kept a maker cannot be routed away from them: what more reviews are kept changes
        nothing for it. A writer with reviews still to keep is not judged yet: one that
        keeps a maker it needs for a review is still to come.
        """
        sequence = sorted(range(len(reviews)), key=lambda index: len(able[index]))
        kept: dict[int, str] = {}
        steps = [0]

        def deeper(depth: int) -> Iterator[tuple[str, ...]]:
            if depth == len(sequence):
                yield tuple(kept[index] for index in range(len(reviews)))
                return
            index = sequence[depth]
            used = set(kept.values())
            for maker in sorted(able[index], key=lambda one: (one not in used, makers.index(one))):
                steps[0] += 1
                if steps[0] > SIDES:
                    stopped[0] = True
                    return
                kept[index] = maker
                if all(
                    writer(at, frozenset(kept[i] for i in reading[at])).model is not None
                    for at in read_by[index]
                    if reading[at] <= kept.keys()
                ):
                    yield from deeper(depth + 1)
                del kept[index]

        yield from deeper(0)

    if math.prod(len(each) for each in able) <= SIDES:
        ways: Iterable[tuple[str, ...]] = itertools.product(*able)
    else:
        # Too many to try each: one manufacturer for every review, and what a bounded search
        # finds of the mixed ones.
        ways = itertools.chain(
            ((maker,) * len(reviews) for maker in makers if all(maker in each for each in able)),
            searched(),
        )
    best: Side | None = None
    best_key: tuple[int, Decimal, tuple[int, ...]] | None = None
    for kept in ways:
        if any(maker in owned[index] for index, maker in enumerate(kept)):
            continue
        checked = [checks[index, maker] for index, maker in enumerate(kept)]
        if any(each.model is None for each in checked):
            continue
        away = tuple(frozenset(kept[index] for index in reading[at]) for at in range(len(writers)))
        routed = [writer(at, away[at]) for at in range(len(writers))]
        if any(each.model is None for each in routed):
            continue
        found = Side(tuple(kept), tuple(routed), tuple(checked), away)
        key = (
            sum(not each.preferred for each in routed),
            found.usd,
            tuple(order[each.model] for each in routed if each.model is not None),
        )
        if best_key is None or key < best_key:
            best, best_key = found, key
    if best is None and stopped[0] and bounded is not None:
        bounded.append(True)
    return best
