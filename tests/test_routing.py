"""Routing: which model a dispatch goes to, and how a plan is carried out (ADR 0016)."""

from __future__ import annotations

import itertools
import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml
from conftest import ROOT
from test_intake import INTERACTIVE, Asker, Sources, bench, claim
from test_intake import NOW as INTAKE_NOW

from agent_router.budget import Budgets, MemoryUsageStore
from agent_router.budget.account import BudgetRefused
from agent_router.config.repository import ProjectDefinition
from agent_router.config.resolve import Refused, RunConfiguration
from agent_router.config.snapshot import Snapshot
from agent_router.contracts import ErrorCode, harness
from agent_router.contracts.base import Cost, Mode, RiskLevel, Role, Sensitivity
from agent_router.contracts.dispatch import DispatchTerms
from agent_router.contracts.evaluation import EvalInput
from agent_router.contracts.identity import Lineage, RunIdentity
from agent_router.contracts.plan import (
    ExecutionPlan,
    PlanLimits,
    PlanProposal,
    ProposedNode,
    covered,
    listed,
    owed,
    part_reviews,
    parts,
    split,
)
from agent_router.contracts.project import ContextConfig, EffectivePolicy, RiskFloorRule
from agent_router.contracts.registry import ModelRegistry
from agent_router.contracts.result import Blocker
from agent_router.contracts.review import ReviewOpinion
from agent_router.contracts.run import AgentRun, ModelBinding, NormalizedError, Usage
from agent_router.contracts.task import BudgetHint, ClientInfo, TaskRequest
from agent_router.evaluation import prompts
from agent_router.intake import assess, classify
from agent_router.ledger import executor as executing
from agent_router.routing import planning, schedule
from agent_router.routing import route as route_module
from agent_router.routing import schedule as schedule_module
from agent_router.routing.route import (
    Limits,
    Need,
    Signals,
    Tokens,
    caller,
    expected,
    limits,
    route,
    side,
    sized,
)
from agent_router.routing.schedule import Attempt, Finished, Schedule, Sequential, drive
from agent_router.tools.handed import handed

JOURNEYS = dict(harness.journeys(ROOT))
FALLBACK = harness.load_journey(ROOT, JOURNEYS["execute-accepted-paid-fallback"])
NOW = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)
POLICY = FALLBACK.policy()
TERMS = DispatchTerms(policy=POLICY, registry=FALLBACK.registry)
ELIGIBLE = frozenset(FALLBACK.context.eligibility.eligible_models)
USE = FALLBACK.use_mode
RUN_TOKENS = Tokens(20_000, 4_000)
#: A client of no manufacturer. The routes most tests here are about are chosen by cost
#: alone; the caller's manufacturer is a test of its own.
CLI = {"name": "cli", "version": "0.1.0"}
REQUEST = FALLBACK.request.model_copy(update={"client": ClientInfo(**CLI)})


def registry(**models: dict[str, Any]) -> ModelRegistry:
    """The FALLBACK registry with some of its entries changed, the rest as they are."""
    document = FALLBACK.registry.model_dump(mode="json")
    for entry in document["models"]:
        for key, value in models.get(entry["id"], {}).items():
            if key == "qualify":
                entry["qualifications"].append(value)
            elif key == "max_risk":
                for qualification in entry["qualifications"]:
                    qualification["max_risk"] = value
            else:
                entry[key] = value
    return ModelRegistry.parse(document)


def policy(**changes: Any) -> EffectivePolicy:
    """The FALLBACK policy with some of its limits or budget changed (same version)."""
    limits = {k: v for k, v in changes.items() if k in type(POLICY.limits).model_fields}
    budget = {k: v for k, v in changes.items() if k in type(POLICY.budget).model_fields}
    return POLICY.model_copy(
        update={
            "limits": POLICY.limits.model_copy(update=limits),
            "budget": POLICY.budget.model_copy(update=budget),
        }
    )


def need(role: Role, risk: RiskLevel | None = RiskLevel.LOW, **more: Any) -> Need:
    return Need(
        role=role,
        risk=risk,
        sensitivity=Sensitivity.PUBLIC,
        use_mode=USE,
        eligible=more.pop("eligible", ELIGIBLE),
        input_tokens=20_000,
        output_tokens=4_000,
        **more,
    )


# --- one route --------------------------------------------------------------------------------


def test_the_cheapest_qualified_model_is_chosen_and_every_other_says_why_not() -> None:
    routed = route(TERMS, need(Role.IMPLEMENTER))
    why = {each.model: each.excluded for each in routed.considered}
    # Two subscriptions cost nothing per use: the tie goes to the registry's order.
    assert routed.model == "claude-sonnet"
    assert why["claude-haiku"] == "refused by the dispatch rule"  # not an implementer
    assert why["gemini-cli"] == "not eligible for the run's data"
    assert routed.reasons == ("cheapest_qualified", "data_eligibility")
    assert why["gpt-codex"] is None and why["kimi-coder"] is None
    priced = {each.model: each.expected_usd for each in routed.considered}
    assert priced["claude-sonnet"] == 0 and priced["kimi-coder"] == Decimal("0.022")
    # The same terms, need and signals give the same route.
    assert route(TERMS, need(Role.IMPLEMENTER)) == routed


def test_work_the_policy_has_reviewed_is_priced_with_an_independent_reviewer() -> None:
    routed = route(TERMS, need(Role.IMPLEMENTER, RiskLevel.MEDIUM))
    assert (routed.model, routed.reviewer) == ("claude-sonnet", "gpt-codex")
    assert "risk_requires_stronger" in routed.reasons  # kimi-coder is qualified only at low
    reviewer = route(
        TERMS, need(Role.REVIEWER, RiskLevel.MEDIUM, independent_of=frozenset({"anthropic"}))
    )
    assert reviewer.model == "gpt-codex" and "independent_reviewer" in reviewer.reasons
    # Without a reviewer of another manufacturer, the work has no route.
    lone = route(TERMS, need(Role.IMPLEMENTER, RiskLevel.MEDIUM, eligible={"claude-sonnet"}))
    assert lone.model is None and "no independent reviewer" in lone.why_not


def test_what_the_run_observed_and_its_data_decide_between_models() -> None:
    tired = route(TERMS, need(Role.IMPLEMENTER), Signals(exhausted=frozenset({"claude-sonnet"})))
    busy = route(TERMS, need(Role.IMPLEMENTER), Signals(running={"claude-sonnet": 2}))
    private = route(TERMS, need(Role.IMPLEMENTER, eligible=ELIGIBLE - {"claude-sonnet"}))
    assert tired.model == busy.model == private.model == "gpt-codex"
    assert "data_eligibility" in private.reasons
    tooled = route(TERMS, need(Role.IMPLEMENTER, capabilities=("terraform",)))
    assert {each.model: each.excluded for each in tooled.considered}["kimi-coder"] == (
        "lacks a capability the work needs"
    )
    denied = route(TERMS, need(Role.REVIEWER, capabilities=("terraform",)))
    assert denied.model is None and "not allowed for the role by policy" in denied.why_not


def test_a_model_is_held_to_the_stricter_word_of_its_pinned_and_current_entry() -> None:
    # The operator took a capability and lowered the concurrency of the same model since.
    today = registry(**{"claude-sonnet": {"capabilities": ["read-repo"], "concurrency": 1}})
    now = DispatchTerms(policy=POLICY, registry=FALLBACK.registry, in_force=today)
    tooled = route(now, need(Role.IMPLEMENTER, capabilities=("edit-files",)))
    why = {each.model: each.excluded for each in tooled.considered}
    assert why["claude-sonnet"] == "lacks a capability the work needs"
    busy = route(now, need(Role.IMPLEMENTER), Signals(running={"claude-sonnet": 1}))
    assert {each.model: each.excluded for each in busy.considered}["claude-sonnet"] == (
        "registry concurrency in use"
    )
    assert route(TERMS, need(Role.IMPLEMENTER), Signals(running={"claude-sonnet": 1})).model == (
        "claude-sonnet"
    )


def test_a_dispatch_is_sized_to_the_model_it_goes_to_and_priced_held_by_that() -> None:
    # kimi-coder reads 256 000 tokens and writes 32 000 at most.
    big = Need(
        role=Role.IMPLEMENTER,
        risk=RiskLevel.LOW,
        sensitivity=Sensitivity.PUBLIC,
        use_mode=USE,
        eligible=frozenset({"kimi-coder"}),
        input_tokens=300_000,
        output_tokens=33_000,
    )
    routed = route(TERMS, big)
    assert routed.model == "kimi-coder"
    assert routed.tokens == Tokens(224_000, 32_000)
    assert routed.expected_usd == expected(TERMS, "kimi-coder", 224_000, 32_000)
    assert routed.expected_usd < expected(TERMS, "kimi-coder", 300_000, 33_000)  # type: ignore[operator]
    # Less than the most is not cut.
    small = replace(big, input_tokens=20_000, output_tokens=4_000)
    assert route(TERMS, small).tokens == Tokens(20_000, 4_000)


def test_a_model_its_own_question_was_too_large_for_is_not_chosen() -> None:
    need = Need(
        role=Role.IMPLEMENTER,
        risk=RiskLevel.LOW,
        sensitivity=Sensitivity.PUBLIC,
        use_mode=USE,
        eligible=frozenset({"kimi-coder"}),
        input_tokens=20_000,
        output_tokens=4_000,
        unfit=frozenset({"kimi-coder"}),
    )
    routed = route(TERMS, need)
    assert routed.model is None and routed.tokens is None
    assert "the dispatch does not fit the model's limits: kimi-coder" in routed.why_not
    assert route(TERMS, replace(need, unfit=frozenset())).model == "kimi-coder"


def test_sizing_cuts_the_output_to_the_model_s_limit_and_the_input_to_what_the_window_leaves() -> (
    None
):
    window = Limits(frozenset(), 1, context_window=200_000, max_output_tokens=None)
    assert sized(window, 200_000, 32_000) == Tokens(168_000, 32_000)
    assert sized(window, 100_000, 32_000) == Tokens(100_000, 32_000)
    limited = replace(window, max_output_tokens=8_000)
    assert sized(limited, 200_000, 32_000) == Tokens(192_000, 8_000)
    # A window that leaves nothing to read beside the output takes nothing.
    assert sized(replace(window, context_window=32_000), 200_000, 32_000) is None


def test_every_model_of_the_example_registry_can_take_a_worker_s_dispatch() -> None:
    """The executor's limits on the registry the README installs.

    Every one of its models has a window of at most 256 000 tokens: none was
    routable while a dispatch had to fit its window whole (200 000 and 32 000).
    """
    example = ModelRegistry.parse(
        yaml.safe_load((ROOT / "examples/config/registry.yaml").read_text(encoding="utf-8"))
    )
    terms = DispatchTerms(policy=POLICY, registry=example)
    for entry in example.models:
        found = sized(limits(terms, entry.id), executing.TOKENS.input, executing.TOKENS.output)
        assert found is not None, entry.id
        assert found.input + found.output <= entry.context_window
        # The context's default budget and the framing fit what is left to read.
        budget = ContextConfig.model_fields["token_budget"].default
        assert budget + executing.FRAMING_TOKENS <= found.input


def test_writers_leave_a_reviewer_of_another_maker_for_all_of_their_work() -> None:
    # Greedily, the implementer goes to claude-sonnet and the integrator (only gpt-codex is
    # one) to gpt-codex: no reviewer is of neither. Kept for anthropic, both go to gpt-codex.
    medium = RiskLevel.MEDIUM
    kept = side(
        TERMS,
        [need(Role.IMPLEMENTER, medium), need(Role.INTEGRATOR, medium)],
        [need(Role.REVIEWER, medium)],
    )
    assert kept is not None and kept.manufacturer == "anthropic"
    assert [each.model for each in kept.writers] == ["gpt-codex", "gpt-codex"]
    assert [each.model for each in kept.reviews] == ["claude-sonnet"]
    # A writer done by openai already leaves only anthropic; one by both leaves nothing.
    done = side(TERMS, [], [need(Role.REVIEWER, medium)], fixed=frozenset({"openai"}))
    assert done is not None and done.manufacturer == "anthropic"
    both = frozenset({"openai", "anthropic"})
    assert side(TERMS, [], [need(Role.REVIEWER, medium)], fixed=both) is None
    # A review that needs what only one maker's model has is kept for that maker.
    bare = DispatchTerms(
        policy=POLICY, registry=registry(**{"claude-sonnet": {"capabilities": ["edit-files"]}})
    )
    tooled = side(
        bare,
        [need(Role.IMPLEMENTER, medium)],
        [need(Role.REVIEWER, medium, capabilities=("read-repo",))],
    )
    assert tooled is not None and tooled.manufacturer == "openai"
    assert [each.model for each in (*tooled.writers, *tooled.reviews)] == [
        "claude-sonnet",
        "gpt-codex",
    ]


def test_the_side_of_many_reviews_keeps_the_mixed_ways_that_can_do_each() -> None:
    """Each review is kept only a manufacturer that can do it before the ways are counted:
    eight reviews of three manufacturers each are more than ``SIDES`` ways, but not of
    those."""
    medium = RiskLevel.MEDIUM
    models_ = registry(
        **{
            "gpt-codex": {"capabilities": ["edit-files", "monitoring-read"]},
            "kimi-coder": {
                "capabilities": ["read-repo", "edit-files"],
                "qualify": {"role": "reviewer", "max_risk": "high", "tier": 1},
            },
        }
    )
    terms = DispatchTerms(policy=POLICY, registry=models_)
    reviews = [
        need(Role.REVIEWER, medium, capabilities=("monitoring-read",), consent=True),
        need(Role.REVIEWER, medium, capabilities=("read-repo",), consent=True),
    ] * 4
    # Unpruned, every manufacturer but Claude's for each of eight reviews is too many ways.
    assert (len(route_module.manufacturers(terms)) - 1) ** len(reviews) > route_module.SIDES
    # Claude wrote: only openai can do the first of each pair, only moonshot the second.
    kept = side(terms, [], reviews, fixed=frozenset({"anthropic"}))
    assert kept is not None
    assert kept.kept == ("openai", "moonshot") * 4


def test_the_side_of_more_reviews_than_can_each_be_tried_is_searched_for_a_mixed_way() -> None:
    """Pruned, the ways are still more than ``SIDES``, and no one manufacturer can do every
    review: a bounded search finds a mixed way all the same (ADR 0022)."""
    models_ = registry(
        **{
            "gpt-codex": {"capabilities": ["edit-files", "monitoring-read"]},
            "kimi-coder": {
                "capabilities": ["read-repo", "edit-files"],
                "qualify": {"role": "reviewer", "max_risk": "high", "tier": 1},
            },
        }
    )
    terms = DispatchTerms(policy=POLICY, registry=models_)
    # Only openai reads monitoring; eleven reviews each of anthropic or moonshot: 2^11 ways.
    reviews = [
        need(Role.REVIEWER, capabilities=("monitoring-read",), consent=True),
        *[need(Role.REVIEWER, capabilities=("read-repo",), consent=True)] * 11,
    ]
    kept = side(terms, [need(Role.IMPLEMENTER, consent=True)], reviews)
    assert kept is not None
    # The writer keeps away from every review's maker: Claude reviews, Kimi writes.
    assert kept.kept == ("openai", *("anthropic",) * 11)
    assert [each.model for each in kept.writers] == ["kimi-coder"]
    # The writer's own reviews need both: openai alone, kept first, reviews none of its
    # repository reads, the maker kept next does. A writer is judged only once each review of
    # its work is kept a maker.
    both = need(
        Role.IMPLEMENTER, consent=True, review_capabilities=(("monitoring-read",), ("read-repo",))
    )
    kept = side(terms, [both], reviews)
    assert kept is not None and kept.kept == ("openai", *("anthropic",) * 11)
    assert [each.model for each in kept.writers] == ["kimi-coder"]
    # No writer can be had: none is found, and the search says it stopped at its bound rather
    # than that none exists.
    bounded: list[bool] = []
    nobody = need(Role.IMPLEMENTER, consent=True, eligible=frozenset({"nobody"}))
    assert side(terms, [nobody], reviews, bounded=bounded) is None
    assert bounded == [True]


def test_each_review_of_a_writer_s_work_is_routed_with_what_it_needs() -> None:
    """Two reviews read the work, each needing what another manufacturer has: the writer is
    priced against each, not against one reviewer that has both (ADR 0022)."""
    models_ = registry(
        **{
            "gpt-codex": {"capabilities": ["edit-files", "monitoring-read"]},
            "kimi-coder": {
                "capabilities": ["read-repo", "edit-files"],
                "qualify": {"role": "reviewer", "max_risk": "high", "tier": 1},
            },
        }
    )
    terms = DispatchTerms(policy=POLICY, registry=models_)
    writer = need(
        Role.IMPLEMENTER,
        capabilities=("terraform",),
        consent=True,
        reviewed=True,
        review_capabilities=(("monitoring-read",), ("read-repo",)),
    )
    routed = route(terms, writer)
    # Only claude-sonnet writes it; priced with the dearer review, kimi-coder's.
    assert (routed.model, routed.reviewer) == ("claude-sonnet", "kimi-coder")
    assert routed.review_usd == Decimal("0.022")
    # One review that needed both has no reviewer of another maker.
    both = replace(writer, review_capabilities=(("monitoring-read", "read-repo"),))
    assert route(terms, both).model is None
    # A plan asks each of its reviews of a writer's work for what that review needs.
    proposal = PlanProposal(
        contract_version="1",
        nodes=(
            node("a", "implementer", capabilities=("terraform",)),
            node("check-a", "reviewer", "a", capabilities=("monitoring-read",)),
            node("b", "integrator", "check-a"),
            node("final", "reviewer", "b", capabilities=("read-repo",)),
        ),
    )
    full = planning._with_review(proposal, False)
    assert [one.id for one in full.nodes] == ["a", "check-a", "b", "final"]
    routes = planning._routes(
        full, terms, FALLBACK.context, USE, RiskLevel.LOW, RUN_TOKENS, True, None
    )
    assert [routes[one].model for one in ("a", "check-a", "b", "final")] == [
        "claude-sonnet",
        "gpt-codex",
        "gpt-codex",
        "kimi-coder",
    ]


# --- the caller's manufacturer ----------------------------------------------------------------


def from_client(name: str, request: TaskRequest = REQUEST) -> TaskRequest:
    return request.model_copy(update={"client": ClientInfo(name=name, version="1.0.0")})


def test_the_caller_s_manufacturer_is_the_maker_of_its_client() -> None:
    clients = ("claude-code", "codex", "cli", "other")
    assert [caller(from_client(name)) for name in clients] == ["anthropic", "openai", None, None]


def test_every_step_but_a_review_goes_to_the_caller_s_manufacturer_while_it_has_a_model() -> None:
    # By cost two subscriptions tie, and the tie goes to the registry's order.
    plain = route(TERMS, need(Role.IMPLEMENTER))
    assert (plain.model, plain.preferred) == ("claude-sonnet", False)
    codex = route(TERMS, need(Role.IMPLEMENTER, prefer="openai"))
    assert (codex.model, codex.preferred) == ("gpt-codex", True)
    assert codex.reasons == ("only_qualified", "data_eligibility", "caller_manufacturer")
    # Dearer than a subscription, it is still the caller's.
    dearer = route(TERMS, need(Role.IMPLEMENTER, prefer="moonshot"))
    assert (dearer.model, dearer.expected_usd) == ("kimi-coder", Decimal("0.022"))
    # Out of quota in this run, or a manufacturer the registry has no model of: the cheapest
    # of the rest.
    out = route(
        TERMS,
        need(Role.IMPLEMENTER, prefer="openai"),
        Signals(exhausted=frozenset({"gpt-codex"})),
    )
    assert (out.model, out.preferred) == ("claude-sonnet", False)
    assert out.reasons == (
        "cheapest_qualified",
        "data_eligibility",
        "caller_manufacturer_unavailable",
    )
    assert route(TERMS, need(Role.IMPLEMENTER, prefer="mistral")).model == "claude-sonnet"
    # Its review is priced with it, of another manufacturer.
    reviewed = route(TERMS, need(Role.IMPLEMENTER, RiskLevel.MEDIUM, prefer="openai"))
    assert (reviewed.model, reviewed.reviewer) == ("gpt-codex", "claude-sonnet")
    # A reviewer is chosen by cost among those independent of the work: the caller has no say.
    review = route(TERMS, need(Role.REVIEWER, prefer="openai"))
    assert (review.model, review.preferred) == ("claude-sonnet", False)
    assert not {"caller_manufacturer", "caller_manufacturer_unavailable"} & set(review.reasons)
    # Nor over what the rules leave: a model of the caller's the run may not give its data to.
    assert route(TERMS, need(Role.IMPLEMENTER, prefer="google")).model == "claude-sonnet"


def test_the_review_is_kept_for_another_manufacturer_than_the_caller_s() -> None:
    medium = RiskLevel.MEDIUM
    plain = side(TERMS, [need(Role.IMPLEMENTER, medium)], [need(Role.REVIEWER, medium)])
    assert plain is not None and plain.manufacturer == "openai"
    codex = side(
        TERMS,
        [need(Role.IMPLEMENTER, medium, prefer="openai")],
        [need(Role.REVIEWER, medium, prefer="openai")],
    )
    assert codex is not None and codex.manufacturer == "anthropic"
    assert [each.model for each in (*codex.writers, *codex.reviews)] == [
        "gpt-codex",
        "claude-sonnet",
    ]
    # A review the policy demands comes first: where only the caller's manufacturer has what
    # it needs, the review is kept for it and the writer goes to another.
    bare = DispatchTerms(
        policy=POLICY, registry=registry(**{"claude-sonnet": {"capabilities": ["edit-files"]}})
    )
    tooled = side(
        bare,
        [need(Role.IMPLEMENTER, medium, prefer="openai")],
        [need(Role.REVIEWER, medium, capabilities=("read-repo",))],
    )
    assert tooled is not None and tooled.manufacturer == "openai"
    assert [(each.model, each.preferred) for each in tooled.writers] == [("claude-sonnet", False)]


def test_the_router_s_own_question_gives_the_reasons_of_its_choice_and_of_its_fallback() -> None:
    why = executing._why
    chosen = ("only_qualified", "data_eligibility", "caller_manufacturer_unavailable")
    assert why(chosen, None) == chosen
    # A fallback says how the attempt it took over from ended, as the run saw it, in the
    # place a route gives it; a route's own guess of the cause gives way to it.
    assert why(chosen, "quota_exhausted") == (
        "only_qualified",
        "data_eligibility",
        "fallback_quota_exhausted",
        "caller_manufacturer_unavailable",
    )
    assert why(("cheapest_qualified", "fallback_after_failure"), "rate_limited") == (
        "cheapest_qualified",
        "fallback_after_rate_limit",
    )
    assert why((), "internal") == ("cheapest_qualified", "fallback_after_failure")


# --- a plan carried out -----------------------------------------------------------------------


def plan(*nodes: ProposedNode, identity: RunIdentity | None = None) -> ExecutionPlan:
    who = identity or FALLBACK.identity
    return ExecutionPlan.from_proposal(
        PlanProposal(contract_version="1", nodes=nodes),
        plan_id="plan_" + "a" * 32,
        run_id=who.run_id,
        mode=who.mode,
        planner="claude-sonnet",
        limits=PlanLimits.from_policy(POLICY),
        estimate=Cost(basis="subscription"),
    )


def reviewed_plan(*nodes: ProposedNode) -> ExecutionPlan:
    """A plan with the reviews the router adds where the policy demands none (ADR 0022)."""
    proposal = PlanProposal(contract_version="1", nodes=nodes)
    return plan(*planning._with_review(proposal, False).nodes)


def node(node_id: str, role: str, *after: str, **more: Any) -> ProposedNode:
    # A named file: a glob such as docs/** may reach docs/iam/, which a floor of the policy
    # holds to high.
    scope = (f"docs/{node_id}.md",) if role in ("implementer", "integrator") else ()
    # A review is asked in the router's words, as planning asks every review of a writer.
    asked = (
        f"{planning.REVIEW_INSTRUCTIONS} Do {node_id}." if role == "reviewer" else f"Do {node_id}."
    )
    return ProposedNode(
        id=node_id,
        role=role,
        title=node_id,
        instructions=more.pop("instructions", asked),
        depends_on=after,
        write_scope=more.pop("write_scope", scope),
        **more,
    )


def ended(
    attempt: Attempt, state: str = "succeeded", code: str = "internal", **more: Any
) -> AgentRun:
    """The end of a dispatch as a runtime reports it."""
    update: dict[str, Any] = {"state": state, "started_at": NOW, "finished_at": NOW}
    if state != "succeeded":
        update["error"] = NormalizedError(
            code=code,
            message="it ended",
            retryable=more.get("retryable", False),
        )
    return attempt.run.model_copy(update=update)


class Recorder(Sequential):
    """Runs every started dispatch when waited for, and keeps what started together."""

    def __init__(self, dispatch: Callable[[Attempt], AgentRun]) -> None:
        super().__init__(dispatch)
        self.batches: list[list[Attempt]] = []

    def wait(self) -> list[AgentRun]:
        self.batches.append(list(self._started))
        return super().wait()


def pinned(
    identity: RunIdentity, under: EffectivePolicy = POLICY, models: ModelRegistry | None = None
) -> RunConfiguration:
    """The pin of the FALLBACK run, as a ledger would have recorded it, on these documents."""
    definition = ProjectDefinition(
        revision=identity.workspace.base_revision,
        config=FALLBACK.project,
        policy=FALLBACK.project_policy,
        config_digest="0" * 64,
        policy_digest="0" * 64,
    )
    return RunConfiguration(
        principal=identity.principal,
        mode=identity.mode,
        workspace=identity.workspace,
        definition=definition,
        accepted=under,
        policy=under,
        versions=identity.config_versions,
        snapshot=Snapshot(
            models or FALLBACK.registry, FALLBACK.trusted_policy, FALLBACK.bindings, {}
        ),
    )


@dataclass(frozen=True)
class Accepted:
    """What a schedule is made from: the plan as planned, and the run it is of."""

    planned: planning.Planned
    run: RunConfiguration
    identity: RunIdentity
    request: TaskRequest
    context: Any

    def schedule(self) -> Schedule:
        return Schedule(
            self.planned,
            self.run,
            self.identity,
            self.request,
            self.context,
            use_mode=USE,
            tokens=RUN_TOKENS,
        )


def accepted(
    executed: ExecutionPlan,
    *,
    risk: RiskLevel = RiskLevel.LOW,
    eligible: Iterable[str] = ELIGIBLE,
    request: TaskRequest | None = None,
    under: EffectivePolicy = POLICY,
    models: ModelRegistry | None = None,
    lineage: Lineage | None = None,
) -> Accepted:
    request = request or REQUEST
    identity = FALLBACK.identity.model_copy(
        update={
            "request_fingerprint": request.fingerprint(),
            "mode": request.mode,
            **({"lineage": lineage} if lineage is not None else {}),
        }
    )
    run = pinned(identity, under, models)
    whole = FALLBACK.context.model_copy(update={"request_fingerprint": request.fingerprint()})
    said = claim(risk=risk.value, data_sensitivity="public")
    got = assess.assess(run, identity, whole, request, said, clock=lambda: NOW)
    judged = assess.reassess(
        run,
        identity,
        request,
        got,
        whole,
        kind="plan",
        content=planning.plan_content(executed),
        clock=lambda: NOW,
    )
    allowed = tuple(model for model in whole.eligibility.eligible_models if model in eligible)
    context = whole.model_copy(
        update={"eligibility": whole.eligibility.model_copy(update={"eligible_models": allowed})}
    )
    return Accepted(
        planning.Planned(executed, {}, assessment=judged, policy=run.policy),
        run,
        identity,
        request,
        context,
    )


def run(
    executed: ExecutionPlan, dispatch: Callable[[Attempt], AgentRun], **more: Any
) -> tuple[Finished, Recorder, Schedule]:
    given = {
        key: more.pop(key)
        for key in ("risk", "eligible", "request", "under", "models", "lineage")
        if key in more
    }
    found = accepted(executed, **given)
    budgets = Budgets(MemoryUsageStore())
    budgets.open(found.identity, found.request, found.run.policy, found.run.snapshot.registry, NOW)
    made = found.schedule()
    # What a review's dispatch said, as the runner read it (``Schedule.opinion``).
    made.opinion = more.pop("opinion", None)
    # The dispatches the run makes after its nodes, as the executor sets them.
    made.closing = more.pop("closing", 0)
    runner = more.pop("runner", Recorder)(dispatch)
    terms = more.pop("terms", lambda: found.run.terms)
    held = more.pop("budgets", lambda given: given)(budgets)
    done = drive(made, runner, held, terms, clock=lambda: NOW, **more)
    return done, runner, made


def models(done: Finished) -> list[tuple[str, str, str]]:
    return [(one.node, one.model.registry_id, one.state) for one in done.agent_runs]


def codes(done: Finished) -> list[str]:
    return [blocker.code for blocker in done.blockers]


def test_a_plan_runs_in_order_side_by_side_where_it_can_and_reviewed_by_another_maker() -> None:
    executed = plan(
        node("look-a", "investigator"),
        node("look-b", "investigator"),
        node("change", "implementer", "look-a", "look-b"),
        node("review", "reviewer", "change"),
    )
    done, runner, _ = run(executed, ended, risk=RiskLevel.MEDIUM)
    assert done.state == "completed" and done.blockers == ()
    assert [[a.node for a in batch] for batch in runner.batches] == [
        ["look-a", "look-b"],
        ["change"],
        ["review"],
    ]
    by_node = {one.node: one for one in done.agent_runs}
    assert by_node["change"].model.registry_id == "claude-sonnet"
    assert by_node["review"].model.registry_id == "gpt-codex"
    assert by_node["change"].workspace.writable and not by_node["review"].workspace.writable
    assert [a.decision for a in done.attempts] == ["initial"] * 4
    review = next(a for a in done.attempts if a.node == "review")
    assert review.required and "independent_reviewer" in review.routed.reasons
    # The IDs are the run's, the node's and the attempt's: the same after a restart.
    again, _, _ = run(executed, ended, risk=RiskLevel.MEDIUM)
    assert [a.run for a in again.attempts] == [a.run for a in done.attempts]


def test_writers_run_side_by_side_only_when_their_scopes_cannot_meet() -> None:
    def writers(runner: Recorder) -> list[list[str]]:
        found = [[a.node for a in batch if a.node in ("one", "two")] for batch in runner.batches]
        return [batch for batch in found if batch]

    executed = reviewed_plan(node("one", "implementer"), node("two", "implementer"))
    done, runner, _ = run(executed, ended)
    assert done.state == "completed"
    assert writers(runner) == [["one", "two"]]
    meeting = reviewed_plan(
        node("one", "implementer", write_scope=("docs/shared.md",)),
        node("two", "implementer", write_scope=("docs/shared.md", "docs/two.md")),
    )
    done, runner, _ = run(meeting, ended)
    assert done.state == "completed"
    assert writers(runner) == [["one"], ["two"]]


@pytest.mark.parametrize(
    ("one", "other", "apart"),
    [
        (("docs/**",), ("src/*.py",), True),
        (("docs/a.md",), ("docs/b.md",), True),
        (("docs/**",), ("docs/a.md",), False),
        (("docs/a.md",), ("docs/a.md",), False),
        (("*.md",), ("src/x.py",), False),
        (("docs/a.md", "src/**"), ("src/b/c.py",), False),
        (("docs/[ab].md",), ("docs/c.md",), False),
    ],
)
def test_write_scopes_are_apart_only_when_no_path_can_be_in_both(
    one: tuple[str, ...], other: tuple[str, ...], apart: bool
) -> None:
    assert schedule.disjoint(one, other) is apart
    assert schedule.disjoint(other, one) is apart


def test_an_attempt_starts_from_the_revision_the_run_has_reached() -> None:
    executed = plan(node("one", "implementer"), node("review", "reviewer", "one"))
    heads = iter(["a" * 40, "b" * 40])
    found = accepted(executed)
    made = Schedule(
        found.planned,
        found.run,
        found.identity,
        found.request,
        found.context,
        use_mode=USE,
        tokens=RUN_TOKENS,
        head=lambda: next(heads),
    )
    first = made.next(found.run.terms)
    assert [a.run.workspace.base_revision for a in first] == ["a" * 40]


def test_a_ready_node_goes_to_no_model_whose_limits_leave_less_than_its_prompt() -> None:
    found = accepted(plan(node("one", "implementer")))
    asked: list[tuple[str, str]] = []

    def made(reads: int | None) -> Schedule:
        schedule_ = Schedule(
            found.planned,
            found.run,
            found.identity,
            found.request,
            found.context,
            use_mode=USE,
            tokens=RUN_TOKENS,
        )
        if reads is not None:

            def read(node_id: str, start: str) -> int:
                asked.append((node_id, start))
                return reads

            schedule_.reads = read
        return schedule_

    # claude-sonnet, the cheapest, has 6 000 tokens to read beside 4 000 written.
    terms = window(found.run, "claude-sonnet", 10_000).terms
    (fits,) = made(6_000).next(terms)
    assert fits.run.model.registry_id == "claude-sonnet"
    assert fits.routed.tokens == Tokens(6_000, 4_000)
    (larger,) = made(6_001).next(terms)
    # Chosen as the first: no attempt failed for it, and nothing falls back.
    assert larger.run.model.registry_id == "gpt-codex" and larger.decision == "initial"
    assert larger.replaces is None and larger.run.fallback_of is None
    assert larger.routed.tokens == Tokens(20_000, 4_000)
    assert asked and {start for _, start in asked} == {found.identity.workspace.base_revision}
    # A prompt not known before it starts does not keep any model from it.
    (unknown,) = made(None).next(terms)
    assert unknown.run.model.registry_id == "claude-sonnet"


def test_a_decision_is_sized_routed_and_started_on_one_revision() -> None:
    found = accepted(plan(node("one", "implementer")))
    # The run branch moves while the step is decided: a writer's work was put on it.
    heads = itertools.chain(["a" * 40], itertools.repeat("b" * 40))
    made = Schedule(
        found.planned,
        found.run,
        found.identity,
        found.request,
        found.context,
        use_mode=USE,
        tokens=RUN_TOKENS,
        head=lambda: next(heads),
    )
    sizes = {"a" * 40: 6_000, "b" * 40: 6_001}
    made.reads = lambda node_id, start: sizes[start]
    # claude-sonnet, the cheapest, has 6 000 tokens to read beside 4 000 written.
    (attempt,) = made.next(window(found.run, "claude-sonnet", 10_000).terms)
    assert attempt.run.workspace.base_revision == "a" * 40
    assert attempt.run.model.registry_id == "claude-sonnet"
    assert attempt.routed.tokens == Tokens(6_000, 4_000)


def test_a_step_whose_prompt_cannot_be_made_is_blocked_before_anything_is_held() -> None:
    found = accepted(plan(node("one", "implementer")))
    made = Schedule(
        found.planned,
        found.run,
        found.identity,
        found.request,
        found.context,
        use_mode=USE,
        tokens=RUN_TOKENS,
    )
    why = Blocker(code="policy_denied", message="node 'one': the material does not fit")
    made.reads = lambda node_id, start: why
    assert made.next(found.run.terms) == ()
    assert made.blockers == [why] and made.nodes["one"].state == "blocked"


# --- the reviews a split plan owes (ADR 0022) ----------------------------------------------------


def test_a_plan_is_split_when_more_than_one_of_its_steps_writes() -> None:
    one_step = (
        node("look", "investigator"),
        node("change", "implementer", "look"),
        node("check", "reviewer", "change"),
    )
    assert not split(one_step)
    assert owed(one_step, demanded=False) == ()
    assert owed(one_step, demanded=True) == (frozenset({"change"}),)
    assert part_reviews(one_step) == {}
    readers = (node("a", "investigator"), node("b", "investigator", "a"))
    assert not split(readers) and owed(readers, demanded=True) == ()
    fan = (
        node("a", "implementer"),
        node("b", "implementer"),
        node("join", "integrator", "a", "b"),
        node("check-a", "reviewer", "a"),
        node("check", "reviewer", "join"),
    )
    assert split(fan)
    assert parts(fan) == {"a": {"a"}, "b": {"b"}, "join": {"a", "b", "join"}}
    # Each part's work, then all of it, which is also the integrator's.
    assert owed(fan, demanded=False) == ({"a"}, {"b"}, {"a", "b", "join"})
    assert part_reviews(fan) == {"check-a": {"a"}}
    # A writer that builds on another, through a review too, reads its work.
    chain = (
        node("a", "implementer"),
        node("check-a", "reviewer", "a"),
        node("b", "implementer", "check-a"),
    )
    assert parts(chain)["b"] == {"a", "b"}
    assert covered(chain) == {"check-a": {"a"}}
    assert owed(chain, demanded=False) == ({"a"}, {"a", "b"})


def test_the_router_adds_a_review_of_each_part_and_of_all_the_work() -> None:
    def full(*nodes: ProposedNode, demanded: bool = False) -> dict[str, ProposedNode]:
        proposal = PlanProposal(contract_version="1", nodes=nodes)
        return {each.id: each for each in planning._with_review(proposal, demanded).nodes}

    def added(*nodes: ProposedNode, demanded: bool = False) -> dict[str, tuple[str, ...]]:
        given = {each.id for each in nodes}
        return {
            node_id: each.depends_on
            for node_id, each in full(*nodes, demanded=demanded).items()
            if node_id not in given
        }

    fan = (
        node("a", "implementer"),
        node("b", "implementer"),
        node("join", "integrator", "a", "b"),
    )
    # A review after each part, and one of all the work after those reviews and the writer
    # whose work is all of it.
    assert added(*fan) == {
        "review-a": ("a",),
        "review-b": ("b",),
        "review": ("review-a", "review-b", "join"),
    }
    made = full(*fan)
    assert (made["review-a"].title, made["review-a"].instructions) == (
        planning.PART_TITLE,
        planning.REVIEW_INSTRUCTIONS,
    )
    assert (made["review"].title, made["review"].instructions) == (
        planning.REVIEW_TITLE,
        planning.REVIEW_INSTRUCTIONS,
    )
    # A planner's review of the same work counts, asked in the router's words: none is added
    # twice.
    planned = (*fan, node("check-a", "reviewer", "a", instructions="Look at a."))
    assert added(*planned) == {"review-b": ("b",), "review": ("check-a", "review-b", "join")}
    assert full(*planned)["check-a"].instructions.startswith(planning.REVIEW_INSTRUCTIONS)
    # The planner's review of all the work keeps its name and what it asks, and comes after
    # the reviews of the parts too: a part one sends back is done again before it reads.
    final = (*fan, node("final", "reviewer", "a", "b", "join", instructions="Read it all."))
    made = full(*final)
    assert added(*final) == {"review-a": ("a",), "review-b": ("b",)}
    assert made["final"].depends_on == ("a", "b", "join", "review-a", "review-b")
    assert made["final"].instructions.endswith("Read it all.")
    # Every review of all of it does, the planner's first as much as its last.
    two = (
        node("a", "implementer"),
        node("b", "implementer"),
        node("early", "reviewer", "a", "b"),
        node("late", "reviewer", "a", "b"),
    )
    made = full(*two)
    for name in ("early", "late"):
        assert made[name].depends_on == ("a", "b", "review-a", "review-b"), name
    # One after the other: the first is put after the reviews of the parts, the next after it.
    chained = (*two[:3], node("late", "reviewer", "early"))
    assert full(*chained)["late"].depends_on == ("early",)
    # An order the plan has already is kept as it is: nothing is added to it.
    ordered = (
        node("a", "implementer"),
        node("audit-a", "reviewer", "a"),
        node("b", "implementer", "audit-a"),
        node("whole", "reviewer", "b"),
    )
    assert added(*ordered) == {}
    assert full(*ordered)["whole"].depends_on == ("b",)
    # The router's review of all of it follows the last of that chain alone: the fan-out of
    # the part's review stays one.
    assert added(*ordered[:3]) == {"review": ("b",)}
    # Two reviews of one part, one after the other: the review of all of it follows the later.
    twice = (
        node("a", "implementer"),
        node("b", "implementer"),
        node("first", "reviewer", "a"),
        node("again", "reviewer", "first"),
        node("whole", "reviewer", "a", "b"),
    )
    assert full(*twice)["whole"].depends_on == ("a", "b", "again", "review-b")
    # A name that is taken, or too long for a node, gives the first free review-N; the review
    # of all the work keeps the bare name.
    long = "w" * 60
    taken = (
        node("a", "implementer"),
        node("review-a", "investigator"),
        node(long, "implementer"),
    )
    assert added(*taken) == {
        "review": ("review-2", "review-3"),
        "review-2": ("a",),
        "review-3": (long,),
    }
    # The planner named the review of all the work: a part's review still never takes the
    # bare name.
    named = (*taken, node("final", "reviewer", "a", long))
    assert added(*named) == {"review-2": ("a",), "review-3": (long,)}
    # One step: one review, only while the policy demands it.
    assert added(node("change", "implementer")) == {}
    assert added(node("change", "implementer"), demanded=True) == {"review": ("change",)}
    # A planner's review of one step is taken out while the policy demands none, and a step
    # after it follows what it followed; it stays, asked in full, while the policy demands one.
    audited = (
        node("look", "investigator"),
        node("change", "implementer", "look"),
        node("audit", "reviewer", "change", instructions="Audit it."),
        node("tell", "investigator", "audit"),
    )
    assert set(full(*audited)) == {"look", "change", "tell"}
    assert full(*audited)["tell"].depends_on == ("change",)
    # Reviews taken out that join and part again: each is followed through once, in order.
    diamond = (
        node("change", "implementer"),
        node("first", "reviewer", "change"),
        node("left", "reviewer", "first"),
        node("right", "reviewer", "first"),
        node("tell", "investigator", "left", "right"),
    )
    assert set(full(*diamond)) == {"change", "tell"}
    assert full(*diamond)["tell"].depends_on == ("change",)
    kept = full(*audited, demanded=True)
    assert set(kept) == {"look", "change", "audit", "tell"}
    assert kept["audit"].instructions.startswith(planning.REVIEW_INSTRUCTIONS)


def test_a_split_plan_is_reviewed_at_a_risk_the_policy_demands_no_review_at() -> None:
    assert not POLICY.controls(RiskLevel.LOW)[0]
    two = PlanProposal(
        contract_version="1",
        nodes=(node("first", "implementer"), node("then", "implementer", "first")),
    )
    full = planning._with_review(two, False)
    routes = planning._routes(
        full, TERMS, FALLBACK.context, USE, RiskLevel.LOW, RUN_TOKENS, False, None
    )
    assert set(routes) == {"first", "then", "review-first", "review"}
    # Each writer is priced with the review of its work, and the reviews are another maker's.
    assert routes["first"].reviewer is not None and routes["then"].reviewer is not None
    writers = {routes[name].model for name in ("first", "then")}
    for review in ("review-first", "review"):
        entry = TERMS.registry.get(routes[review].model or "")
        assert entry is not None
        assert entry.manufacturer not in {
            TERMS.registry.get(model).manufacturer  # type: ignore[union-attr]
            for model in writers
            if model is not None
        }
    # One writer at that risk: no review, and its writer is priced alone.
    one = PlanProposal(contract_version="1", nodes=(node("change", "implementer"),))
    alone = planning._routes(
        planning._with_review(one, False),
        TERMS,
        FALLBACK.context,
        USE,
        RiskLevel.LOW,
        RUN_TOKENS,
        False,
        None,
    )
    assert set(alone) == {"change"} and alone["change"].reviewer is None
    assert planning.ADDED[True] == "the plan is split: each part's work and all of it are reviewed"
    # Claude alone writes and reviews: no manufacturer is left for the split's reviews, which
    # say so, though the policy would review no step at this risk.
    codex = next(
        m for m in FALLBACK.registry.model_dump(mode="json")["models"] if m["id"] == "gpt-codex"
    )
    reading = [q for q in codex["qualifications"] if q["role"] == "investigator"]
    claude_only = DispatchTerms(
        policy=POLICY,
        registry=registry(
            **{"gpt-codex": {"qualifications": reading}, "kimi-coder": {"enabled": False}}
        ),
    )
    stuck = planning._routes(
        full, claude_only, FALLBACK.context, USE, RiskLevel.LOW, RUN_TOKENS, False, None
    )
    for review in ("review-first", "review"):
        assert stuck[review].model is None
        assert "no one manufacturer is left to do every review" in stuck[review].why_not


def test_a_split_plan_s_reviews_are_priced_as_the_schedule_holds_them() -> None:
    """A review reads every writer that may end before it starts (``Schedule._side``): it is
    routed and priced independent of all of them, not only of its part's (ADR 0022)."""
    models_ = registry(
        **{
            "gpt-codex": {"capabilities": ["read-repo", "edit-files", "mcp"]},
            "kimi-coder": {"qualify": {"role": "reviewer", "max_risk": "high", "tier": 1}},
        }
    )
    terms = DispatchTerms(policy=POLICY, registry=models_)
    apart = PlanProposal(
        contract_version="1",
        nodes=(node("a", "implementer", capabilities=("terraform",)), node("b", "integrator")),
    )
    full = planning._with_review(apart, False)
    routes = planning._routes(
        full, terms, FALLBACK.context, USE, RiskLevel.LOW, RUN_TOKENS, True, None
    )
    assert (routes["a"].model, routes["b"].model) == ("claude-sonnet", "gpt-codex")
    # The review of a's part may read b's work too: none is of either writer's manufacturer.
    reviews = ("review-a", "review-b", "review")
    assert [routes[name].model for name in reviews] == ["kimi-coder"] * 3
    assert (
        sum((routes[name].attempt_usd or Decimal(0) for name in reviews), Decimal(0))
        == (3 * (routes["review"].attempt_usd or Decimal(0)))
        > 0
    )


def test_a_blocker_names_a_few_nodes_and_how_many_more() -> None:
    """Node IDs may be long: a message lists four, and counts the rest."""
    assert listed(["a", "b"]) == "a, b"
    assert listed("abcdef") == "a, b, c, d and 2 more"
    # Eight writers of the longest IDs, and none of the reviews a split plan owes.
    ids = [letter * 64 for letter in "abcdefgh"]
    many = plan(
        *(
            node(one, "implementer", *([ids[at - 1]] if at % 4 else []))
            for at, one in enumerate(ids)
        )
    )
    done, _, _ = run(many, ended)
    assert done.state == "blocked" and codes(done) == ["missing_independent_review"]
    assert "and 4 more" in done.blockers[0].message


def test_a_review_of_one_part_is_held_on_the_revision_its_part_left() -> None:
    """Sized, routed and held on what it will read: the revision its part put on the run
    branch, not the head another part moved on since (ADR 0022)."""
    found = accepted(
        reviewed_plan(node("a", "implementer"), node("b", "implementer")),
        under=policy(max_parallel=1),
    )
    left = {"a": "a" * 40, "b": "b" * 40}
    head = ["0" * 40]
    put: dict[str, str] = {}

    def dispatch(attempt: Attempt) -> AgentRun:
        end = ended(attempt)
        if attempt.node in left:
            head[0] = put[end.agent_run_id] = left[attempt.node]
        return end

    made = Schedule(
        found.planned,
        found.run,
        found.identity,
        found.request,
        found.context,
        use_mode=USE,
        tokens=RUN_TOKENS,
        head=lambda: head[0],
    )
    asked: list[tuple[str, str]] = []

    def reads(node_id: str, start: str) -> int:
        asked.append((node_id, start))
        # On b's revision the review of a's part would be more than any model reads.
        return 10**9 if (node_id, start) == ("review-a", left["b"]) else 100

    made.reads = reads
    made.put = put.get
    budgets = Budgets(MemoryUsageStore())
    budgets.open(found.identity, found.request, found.run.policy, found.run.snapshot.registry, NOW)
    runner = Recorder(dispatch)
    done = drive(made, runner, budgets, lambda: found.run.terms, clock=lambda: NOW)
    assert done.state == "completed", done.blockers
    # b ran before the review of a's part; that review was sized on a's revision only.
    order = [attempt.node for batch in runner.batches for attempt in batch]
    assert order.index("b") < order.index("review-a")
    assert {start for node_id, start in asked if node_id == "review-a"} == {left["a"]}


def test_a_split_run_owes_its_reviews_whatever_the_risk() -> None:
    two = reviewed_plan(node("first", "implementer"), node("then", "implementer", "first"))
    found = accepted(two)
    made = found.schedule()
    terms = found.run.terms
    assert made.risk is RiskLevel.LOW and not terms.policy.controls(RiskLevel.LOW)[0]
    assert made.demanded(terms)
    kept = made.reserves(terms)
    assert isinstance(kept, dict) and set(kept) == {"review-first", "review"}
    (first,) = made.next(terms)
    assert first.node == "first" and first.routed.reviewer is not None
    done, _, _ = run(two, ended)
    assert done.state == "completed", done.blockers
    reviews = [each for each in done.attempts if each.run.role is Role.REVIEWER]
    assert {each.node for each in reviews} == {"review-first", "review"}
    assert all(each.required for each in reviews)
    # One step at the same risk owes none: a review it plans is no required step.
    one_step = plan(node("change", "implementer"), node("check", "reviewer", "change"))
    once = accepted(one_step).schedule()
    assert not once.demanded(terms) and once.reserves(terms) == {}
    (change,) = once.next(terms)
    assert change.routed.reviewer is None
    alone, _, _ = run(one_step, ended)
    assert alone.state == "completed" and not any(each.required for each in alone.attempts)
    # A review of a part whose opinion was not read approved nothing: the run is not done.
    part = schedule_module.attempt_id(FALLBACK.identity.run_id, "review-first", 1)
    approve = ReviewOpinion.parse({"contract_version": "1", "verdict": "approve", "findings": []})
    unread, _, _ = run(two, ended, opinion=lambda agent_run: None if agent_run == part else approve)
    assert unread.state == "blocked" and codes(unread) == ["missing_independent_review"]
    assert "the plan is split" in unread.blockers[0].message
    assert "of the work of first by" in unread.blockers[0].message
    # Read again after the review of all the work sent the part back, its second dispatch's
    # opinion not read: the approval of its first does not stand for it.
    whole_first = schedule_module.attempt_id(FALLBACK.identity.run_id, "review", 1)
    part_again = schedule_module.attempt_id(FALLBACK.identity.run_id, "review-first", 2)
    typo = {
        "id": "typo",
        "severity": "warning",
        "title": "A typo",
        "body": "Fix it.",
        "file": "docs/first.md",
        "line": 1,
        "evidence": "The line.",
        "uncertainty": "low",
    }
    fix = ReviewOpinion.parse(
        {"contract_version": "1", "verdict": "request_changes", "findings": [typo]}
    )

    def said(agent_run: str) -> ReviewOpinion | None:
        return fix if agent_run == whole_first else None if agent_run == part_again else approve

    twice, _, _ = run(two, ended, opinion=said)
    assert [one.node for one in twice.agent_runs].count("review-first") == 2
    assert twice.state == "blocked" and codes(twice) == ["missing_independent_review"]


def test_writers_are_routed_so_that_a_review_of_all_their_work_is_left() -> None:
    # The plan is split: the router adds the review of the change's own part.
    executed = reviewed_plan(
        node("change", "implementer"),
        node("join", "integrator", "change"),
        node("review", "reviewer", "join"),
    )
    done, _, _ = run(executed, ended, risk=RiskLevel.MEDIUM)
    assert done.state == "completed"
    assert {each[0]: each[1:] for each in models(done)} == {
        "change": ("gpt-codex", "succeeded"),
        "join": ("gpt-codex", "succeeded"),
        "review-change": ("claude-sonnet", "succeeded"),
        "review": ("claude-sonnet", "succeeded"),
    }


def test_a_failure_that_may_pass_is_retried_then_falls_back_within_the_nodes_attempts() -> None:
    def flaky(attempt: Attempt) -> AgentRun:
        if attempt.run.model.registry_id == "claude-sonnet":
            return ended(attempt, "failed", "internal", retryable=True)
        return ended(attempt)

    done, _, _ = run(plan(node("change", "implementer")), flaky)
    assert done.state == "completed"
    # max_retries 2: three attempts at most, the last one left for a fallback.
    assert [a.decision for a in done.attempts] == ["initial", "retry", "fallback"]
    assert [a.run.model.registry_id for a in done.attempts] == ["claude-sonnet"] * 2 + ["gpt-codex"]
    last = done.attempts[-1].run
    assert last.fallback_of == done.attempts[1].run.agent_run_id and last.attempt == 3
    assert "fallback_after_failure" in done.attempts[-1].routed.reasons


def test_a_writer_s_next_attempt_leaves_the_place_of_the_final_assessment() -> None:
    """No review is owed at the risk, but the final diff is assessed after the work: a next
    attempt that would take that place is not started, and the budget says why (ADR 0022)."""
    failed: list[str] = []

    def once(attempt: Attempt) -> AgentRun:
        if not failed:
            failed.append(attempt.node)
            return ended(attempt, "failed", "internal", retryable=True)
        return ended(attempt)

    for closing, state in ((0, "completed"), (1, "blocked")):
        failed.clear()
        done, _, _ = run(
            plan(node("change", "implementer")),
            once,
            under=policy(max_agent_runs=2),
            closing=closing,
        )
        assert done.state == state, closing
    assert len(done.attempts) == 1 and codes(done) == ["budget_exhausted"]


def test_a_node_has_no_more_attempts_than_the_policy_of_the_moment_allows() -> None:
    def failing(attempt: Attempt) -> AgentRun:
        return ended(attempt, "failed", "internal", retryable=True)

    none, _, _ = run(plan(node("change", "implementer")), failing, under=policy(max_retries=0))
    assert none.state == "blocked" and len(none.attempts) == 1
    assert codes(none) == ["no_eligible_model"] and "allows (1)" in none.blockers[0].message
    # Tightened after the first attempt: the fallback it would have had is not started.
    first = pinned(FALLBACK.identity).terms
    tight = DispatchTerms(policy=policy(max_retries=0), registry=FALLBACK.registry)
    # Asked for the round and again once the first attempt is held.
    answers = iter([first, first])
    later, _, _ = run(
        plan(node("change", "implementer")), failing, terms=lambda: next(answers, tight)
    )
    assert later.state == "blocked" and len(later.attempts) == 1


def test_a_step_to_a_model_that_bills_needs_the_persons_budget() -> None:
    def broken(attempt: Attempt) -> AgentRun:
        if attempt.run.model.registry_id != "kimi-coder":
            return ended(attempt, "failed", "internal")
        return ended(attempt)

    paid, _, _ = run(plan(node("change", "implementer")), broken)
    assert models(paid) == [
        ("change", "claude-sonnet", "failed"),
        ("change", "gpt-codex", "failed"),
        ("change", "kimi-coder", "succeeded"),
    ]
    unstated = REQUEST.model_copy(update={"budget": None})
    blocked, runner, _ = run(plan(node("change", "implementer")), broken, request=unstated)
    assert blocked.state == "blocked"
    assert codes(blocked) == ["paid_fallback_consent"]
    assert len(blocked.agent_runs) == 2


def test_a_model_out_of_quota_is_not_used_again_by_the_run() -> None:
    def limited(attempt: Attempt) -> AgentRun:
        if attempt.node == "first" and attempt.run.model.registry_id == "claude-sonnet":
            return ended(attempt, "failed", "rate_limited", retryable=True)
        return ended(attempt)

    done, _, _ = run(
        plan(node("first", "implementer"), node("then", "investigator", "first")), limited
    )
    assert models(done) == [
        ("first", "claude-sonnet", "failed"),
        ("first", "gpt-codex", "succeeded"),
        ("then", "gpt-codex", "succeeded"),
    ]
    assert "fallback_after_rate_limit" in done.attempts[1].routed.reasons


def test_an_end_that_is_not_known_is_not_repeated() -> None:
    done, _, _ = run(
        plan(node("change", "implementer"), node("after", "investigator", "change")),
        lambda attempt: ended(attempt, "uncertain", "timeout", retryable=True),
    )
    assert done.state == "blocked" and len(done.attempts) == 1
    assert codes(done) == ["uncertain_external_action"]


def test_nothing_starts_after_a_cancellation() -> None:
    # Asked before the round, before the launch and once it is held.
    asked = iter([False, False, False])
    done, runner, _ = run(
        plan(node("one", "investigator"), node("two", "investigator", "one")),
        ended,
        cancelled=lambda: next(asked, True),
    )
    assert done.state == "cancelled" and runner.cancelled
    assert [one.node for one in done.agent_runs] == ["one"]


def test_a_round_launches_nothing_more_once_the_run_is_cancelled_or_blocked() -> None:
    stopped: list[bool] = []

    class Stopping(Recorder):
        def start(self, attempt: Attempt) -> None:
            super().start(attempt)
            stopped.append(True)

    two = plan(node("a", "investigator"), node("b", "investigator"))
    done, runner, _ = run(two, ended, runner=Stopping, cancelled=lambda: bool(stopped))
    assert done.state == "cancelled" and [one.node for one in done.agent_runs] == ["a"]
    assert [unsent.attempt.node for unsent in done.unsent] == ["b"]

    class Ceiling:
        """A budget that refuses the first place for good."""

        def __init__(self, budgets: Budgets) -> None:
            self.budgets, self.refused = budgets, False

        def __getattr__(self, name: str) -> Any:
            return getattr(self.budgets, name)

        def reserve(self, run_id: str, agent_run: AgentRun, *args: Any, **more: Any) -> Any:
            if not self.refused:
                self.refused = True
                raise BudgetRefused("ceiling", Decimal(1), self.budgets.account(run_id))
            return self.budgets.reserve(run_id, agent_run, *args, **more)

    blocked, runner, _ = run(two, ended, budgets=Ceiling)
    assert blocked.state == "blocked" and codes(blocked) == ["budget_exhausted"]
    assert blocked.agent_runs == () and runner.batches == []
    assert [(u.attempt.node, u.why) for u in blocked.unsent] == [
        ("a", "budget: ceiling"),
        ("b", "the round was given up"),
    ]


def test_a_runner_that_cannot_say_what_it_started_leaves_it_unresolved_and_held() -> None:
    class Broken(Recorder):
        def start(self, attempt: Attempt) -> None:
            raise OSError("the runtime went away")

    two = plan(node("a", "investigator"), node("b", "investigator"))
    held: list[Budgets] = []

    def keep(budgets: Budgets) -> Budgets:
        held.append(budgets)
        return budgets

    done, _, _ = run(two, ended, runner=Broken, budgets=keep)
    assert done.state == "blocked" and codes(done) == ["uncertain_external_action"]
    assert [a.node for a in done.unresolved] == ["a"] and [a.node for a in done.attempts] == ["a"]
    assert [u.attempt.node for u in done.unsent] == ["b"]
    hold = held[0].account(FALLBACK.identity.run_id).hold(done.unresolved[0].run.agent_run_id)
    assert hold is not None and hold.state == "open"

    class Silent(Recorder):
        def wait(self) -> list[AgentRun]:
            raise OSError("no ends")

    quiet, _, _ = run(two, ended, runner=Silent)
    assert quiet.state == "blocked" and [a.node for a in quiet.unresolved] == ["a", "b"]


class Crowded:
    """A run's budget that once says too many dispatches run at once."""

    def __init__(self, budgets: Budgets) -> None:
        self.budgets = budgets
        self.refused: list[str] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self.budgets, name)

    def reserve(self, run_id: str, agent_run: AgentRun, *args: Any, **more: Any) -> Any:
        if not self.refused:
            self.refused.append(agent_run.node)
            raise BudgetRefused("parallel", None, self.budgets.account(run_id))
        return self.budgets.reserve(run_id, agent_run, *args, **more)


def test_an_attempt_with_no_place_yet_waits_for_one() -> None:
    crowded: list[Crowded] = []

    def wrap(budgets: Budgets) -> Crowded:
        crowded.append(Crowded(budgets))
        return crowded[0]

    done, runner, _ = run(
        plan(node("look-a", "investigator"), node("look-b", "investigator")),
        ended,
        budgets=wrap,
    )
    assert crowded[0].refused == ["look-a"]
    assert done.state == "completed"
    assert [[a.node for a in batch] for batch in runner.batches] == [["look-b"], ["look-a"]]
    # Each launched attempt once; the decision that had no place apart.
    assert [a.node for a in done.attempts] == ["look-b", "look-a"]
    assert len({a.run.agent_run_id for a in done.attempts}) == 2
    assert [(u.attempt.node, u.why) for u in done.unsent] == [("look-a", "budget: parallel")]
    # Alone, it would wait for ever: the run ends blocked instead.
    alone, _, _ = run(plan(node("look-a", "investigator")), ended, budgets=Crowded)
    assert alone.state == "blocked" and codes(alone) == ["budget_exhausted"]


def test_a_round_with_a_node_that_cannot_go_starts_none_of_its_nodes() -> None:
    executed = plan(node("look", "investigator"), node("change", "implementer"))
    done, runner, made = run(executed, ended, eligible={"claude-haiku"})
    assert done.state == "blocked" and codes(done) == ["no_eligible_model"]
    assert runner.batches == [] and done.attempts == () and made.running == {}


def test_a_model_the_runs_own_work_fills_makes_a_node_wait_not_fail() -> None:
    four = plan(*(node(f"look-{n}", "investigator") for n in "abcd"))
    wide, runner, _ = run(
        four,
        ended,
        eligible={"claude-haiku"},
        models=registry(**{"claude-haiku": {"concurrency": 4}}),
    )
    assert wide.state == "completed" and len(runner.batches) == 1 and len(runner.batches[0]) == 4
    two = plan(node("a", "investigator"), node("b", "investigator"))
    pair, runner, _ = run(two, ended, eligible={"claude-haiku"})
    assert pair.state == "completed" and [len(b) for b in runner.batches] == [2]
    narrow = registry(**{"claude-haiku": {"concurrency": 1}})
    one, runner, _ = run(two, ended, eligible={"claude-haiku"}, models=narrow)
    assert one.state == "completed" and [len(b) for b in runner.batches] == [1, 1]


def test_a_run_whose_terms_are_gone_starts_nothing_more() -> None:
    answers = iter([pinned(FALLBACK.identity).terms] * 2)
    done, _, _ = run(
        plan(node("one", "investigator"), node("two", "investigator", "one")),
        ended,
        terms=lambda: next(answers, None),
    )
    assert done.state == "blocked" and codes(done) == ["policy_denied"]
    assert [one.node for one in done.agent_runs] == ["one"]


def test_a_run_dispatches_nothing_in_plan_mode_or_past_its_depth() -> None:
    planning_request = REQUEST.model_copy(update={"mode": Mode.PLAN})
    deep = Lineage(root_run_id="run_" + "c" * 32, parent_run_id="run_" + "d" * 32, depth=1)
    planned = plan(
        node("change", "implementer"),
        identity=FALLBACK.identity.model_copy(update={"mode": Mode.PLAN}),
    )
    with pytest.raises(Refused) as refused:
        accepted(planned, request=planning_request).schedule()
    assert refused.value.code == ErrorCode.MODE_NOT_ALLOWED
    with pytest.raises(Refused) as refused:
        accepted(plan(node("change", "implementer")), lineage=deep).schedule()
    assert refused.value.code == ErrorCode.RECURSION_DENIED
    # Allowed when it was made; a refresh that lowers the depth is another policy than
    # the plan was assessed under, and stops the next node.
    two = plan(node("one", "investigator"), node("two", "investigator", "one"))
    deeper = policy(max_lineage_depth=2)
    answers = iter([DispatchTerms(policy=deeper, registry=FALLBACK.registry)] * 2)
    lower = DispatchTerms(policy=POLICY, registry=FALLBACK.registry)
    done, _, _ = run(two, ended, lineage=deep, under=deeper, terms=lambda: next(answers, lower))
    assert done.state == "blocked" and codes(done) == ["stale_evidence"]
    assert [one.node for one in done.agent_runs] == ["one"]
    assert all(one.lineage.depth == 2 for one in done.agent_runs)


def test_a_schedule_is_made_only_from_a_plan_without_blockers_and_its_own_assessment() -> None:
    executed = plan(node("change", "implementer"))
    found = accepted(executed)
    blocker = Blocker(code="no_eligible_model", message="node 'change': nobody")
    with pytest.raises(Refused) as refused:
        replace(found, planned=replace(found.planned, blockers=(blocker,))).schedule()
    assert refused.value.code == ErrorCode.DISPATCH_DENIED
    other = accepted(plan(node("other", "implementer"))).planned.assessment
    with pytest.raises(ValueError, match="assessment is not of this plan"):
        replace(found, planned=replace(found.planned, assessment=other)).schedule()
    stale = found.planned.assessment
    assert stale is not None
    elsewhere = stale.model_copy(
        update={"effective": stale.effective.model_copy(update={"policy_version": "9/9"})}
    )
    with pytest.raises(Refused, match="another policy"):
        replace(found, planned=replace(found.planned, assessment=elsewhere)).schedule()
    # Its risk is the plan's assessment, its models those the context may be shown to.
    made = accepted(executed, risk=RiskLevel.MEDIUM, eligible={"gpt-codex"}).schedule()
    assert made.risk == RiskLevel.MEDIUM and made.eligible == {"gpt-codex"}
    assert made.base_revision == FALLBACK.identity.workspace.base_revision


def test_a_dispatch_the_budget_has_no_place_for_does_not_start() -> None:
    poor = REQUEST.model_copy(update={"budget": BudgetHint(max_cost_usd=Decimal("0.01"))})
    done, runner, _ = run(
        plan(node("change", "implementer")), ended, eligible={"kimi-coder"}, request=poor
    )
    assert done.state == "blocked" and codes(done) == ["budget_exhausted"]
    assert runner.batches == [] and done.agent_runs == ()


def test_the_review_the_policy_demands_is_paid_for_and_given_a_place_before_the_work() -> None:
    # kimi-coder reviews at medium and bills: the only reviewer left of another maker.
    paid = registry(
        **{"kimi-coder": {"qualify": {"role": "reviewer", "max_risk": "medium", "tier": 1}}}
    )
    poor = REQUEST.model_copy(update={"budget": BudgetHint(max_cost_usd=Decimal("0.01"))})
    executed = plan(node("change", "implementer"), node("review", "reviewer", "change"))
    done, runner, _ = run(
        executed,
        ended,
        risk=RiskLevel.MEDIUM,
        eligible={"claude-sonnet", "kimi-coder"},
        request=poor,
        models=paid,
    )
    assert done.state == "blocked" and codes(done) == ["budget_exhausted"]
    assert runner.batches == [] and done.agent_runs == ()
    # With the money for it, the review is kept back, then held.
    rich, _, _ = run(
        executed,
        ended,
        risk=RiskLevel.MEDIUM,
        eligible={"claude-sonnet", "kimi-coder"},
        models=paid,
    )
    assert rich.state == "completed"
    assert models(rich) == [
        ("change", "claude-sonnet", "succeeded"),
        ("review", "kimi-coder", "succeeded"),
    ]
    # Two places for three nodes and a review: nothing starts, not even the read before the
    # writer, which would leave no place for the work and its review (ADR 0022).
    three = plan(
        node("look", "investigator"),
        node("change", "implementer", "look"),
        node("review", "reviewer", "change"),
    )
    short, _, _ = run(three, ended, risk=RiskLevel.MEDIUM, under=policy(max_agent_runs=2))
    assert short.state == "blocked" and codes(short) == ["budget_exhausted"]
    assert short.agent_runs == ()


def test_work_by_a_model_not_qualified_at_a_risk_found_later_blocks_the_run() -> None:
    done, _, made = run(
        plan(node("change", "implementer"), node("check", "investigator", "change")),
        ended,
        eligible={"kimi-coder", "claude-haiku"},
        reassess=lambda _: RiskLevel.MEDIUM,
    )
    assert made.risk == RiskLevel.MEDIUM
    assert done.state == "blocked" and codes(done) == ["policy_denied"]
    assert [one.node for one in done.agent_runs] == ["change"]


def test_work_that_ends_after_the_risk_was_raised_is_held_to_it() -> None:
    # gpt-codex takes one at a time, so the second reader goes to claude-haiku (low only).
    models_ = registry(**{"gpt-codex": {"concurrency": 1}, "claude-haiku": {"max_risk": "low"}})
    done, runner, _ = run(
        plan(node("a", "investigator"), node("b", "investigator")),
        ended,
        eligible={"gpt-codex", "claude-haiku"},
        models=models_,
        reassess=lambda end: RiskLevel.MEDIUM if end.node == "a" else None,
    )
    assert [[a.run.model.registry_id for a in batch] for batch in runner.batches] == [
        ["gpt-codex", "claude-haiku"]
    ]
    assert done.state == "blocked" and codes(done) == ["policy_denied"]
    assert "'b' was done by 'claude-haiku'" in done.blockers[0].message


def test_a_raised_risk_that_demands_a_review_the_plan_lacks_never_completes() -> None:
    done, _, made = run(
        plan(node("change", "implementer"), node("after", "investigator", "change")),
        ended,
        reassess=lambda _: RiskLevel.HIGH,
    )
    assert made.risk == RiskLevel.HIGH
    assert done.state == "blocked" and codes(done) == ["missing_independent_review"]
    assert [one.node for one in done.agent_runs] == ["change"]
    # The same at the last node: it does not complete unreviewed either.
    alone, _, _ = run(plan(node("change", "implementer")), ended, reassess=lambda _: RiskLevel.HIGH)
    assert alone.state == "blocked" and codes(alone) == ["missing_independent_review"]


def test_a_schedule_takes_only_the_ends_of_what_it_launched() -> None:
    executed = plan(node("change", "implementer"))
    _, _, made = run(executed, ended)
    first = made.attempts[0]
    with pytest.raises(ValueError, match="did not launch"):
        made.ended(ended(first))
    other = replace(first, run=first.run.model_copy(update={"agent_run_id": "arun_" + "9" * 32}))
    with pytest.raises(ValueError, match="did not launch"):
        made.ended(ended(other))
    assert schedule.attempt_id(FALLBACK.identity.run_id, "change", 1) == first.run.agent_run_id
    # A refused end changes nothing: the real one is still taken.
    fresh = accepted(executed).schedule()
    (attempt,) = fresh.next(fresh.terms)
    fresh.launched(attempt)
    forged = ended(attempt).model_copy(
        update={
            "model": ModelBinding(
                registry_id="gpt-codex",
                manufacturer="openai",
                runtime_adapter=attempt.run.model.runtime_adapter,
                requested_model="gpt",
            )
        }
    )
    with pytest.raises(ValueError, match="another one than was authorized"):
        fresh.ended(forged)
    with pytest.raises(ValueError, match="has not ended"):
        fresh.ended(attempt.run.model_copy(update={"state": "running"}))
    assert list(fresh.running) == [attempt.run.agent_run_id]
    fresh.ended(ended(attempt))
    assert fresh.done and fresh.finished().state == "completed"
    with pytest.raises(ValueError, match="launched before"):
        fresh.launched(attempt)


def qualified_as(model: str, role: str, **change: Any) -> ModelRegistry:
    """The FALLBACK registry with one qualification of one model changed."""
    entry = FALLBACK.registry.get(model)
    assert entry is not None
    found = [each.model_dump(mode="json") for each in entry.qualifications]
    for each in found:
        if each["role"] == role:
            each.update(change)
    return registry(**{model: {"qualifications": found}})


def restricted(**changes: Any) -> EffectivePolicy:
    """The FALLBACK policy as a later trusted version left it: its budget, or more, lowered."""
    return policy(**changes).model_copy(update={"restricted_by": "38"})


def test_a_tie_between_equal_prices_goes_by_the_stricter_tier() -> None:
    lowered = qualified_as("claude-sonnet", "implementer", tier=1)
    now = DispatchTerms(policy=POLICY, registry=FALLBACK.registry, in_force=lowered)
    assert route(TERMS, need(Role.IMPLEMENTER)).model == "claude-sonnet"
    assert route(now, need(Role.IMPLEMENTER)).model == "gpt-codex"


def test_a_raised_risk_is_kept_when_the_terms_cannot_be_had_at_that_moment() -> None:
    base = pinned(FALLBACK.identity).terms
    # The round's terms (asked again once it is held), then none when the risk is raised,
    # then the run's again.
    answers = iter([base, base, None])
    done, _, made = run(
        plan(node("change", "implementer")),
        ended,
        reassess=lambda _: RiskLevel.HIGH,
        terms=lambda: next(answers, base),
    )
    assert made.risk == RiskLevel.HIGH
    assert done.state == "blocked" and codes(done) == ["missing_independent_review"]


def test_a_policy_changed_since_the_plan_was_assessed_starts_nothing_more() -> None:
    floor = RiskFloorRule(
        id="calendar", min_risk=RiskLevel.HIGH, reason="x", paths=("docs/change.md",)
    )
    floored = POLICY.model_copy(update={"restricted_by": "38", "later_floors": (floor,)})
    for changed in (floored, policy(max_nodes=1, max_depth=1)):
        done, runner, _ = run(
            plan(node("look", "investigator"), node("change", "implementer", "look")),
            ended,
            terms=lambda changed=changed: DispatchTerms(policy=changed, registry=FALLBACK.registry),
        )
        assert done.state == "blocked" and codes(done) == ["stale_evidence"]
        assert runner.batches == [] and done.agent_runs == ()
    # A budget the operator lowered binds from the next dispatch on: no new plan for it.
    poorer = DispatchTerms(policy=restricted(max_agent_runs=8), registry=FALLBACK.registry)
    fine, _, _ = run(plan(node("change", "implementer")), ended, terms=lambda: poorer)
    assert fine.state == "completed"


def test_a_review_counts_only_as_asked_and_by_a_model_still_qualified_for_it() -> None:
    # A review the router did not ask in its words is not the one the gate demands.
    narrow = node("review", "reviewer", "change", instructions="Do check.")
    done, runner, _ = run(plan(node("change", "implementer"), narrow), ended, risk=RiskLevel.MEDIUM)
    assert done.state == "blocked" and codes(done) == ["missing_independent_review"]
    assert runner.batches == []
    # Its reviewer's qualification lowered after the review: it no longer discharges it.
    reviewers: list[str] = []

    def recorded(attempt: Attempt) -> AgentRun:
        if attempt.run.role is Role.REVIEWER:
            reviewers.append(attempt.run.model.registry_id)
        return ended(attempt)

    base = pinned(FALLBACK.identity).terms

    def now() -> DispatchTerms:
        if not reviewers:
            return base
        lowered = qualified_as(reviewers[0], "reviewer", max_risk="low")
        return DispatchTerms(policy=POLICY, registry=FALLBACK.registry, in_force=lowered)

    late, _, _ = run(
        plan(node("change", "implementer"), node("review", "reviewer", "change")),
        recorded,
        risk=RiskLevel.MEDIUM,
        terms=now,
    )
    assert late.state == "blocked" and codes(late) == ["missing_independent_review"]
    assert "'review' was done by" in late.blockers[0].message


def test_an_attempt_is_launched_only_on_the_terms_and_authority_it_was_decided_on() -> None:
    two = plan(node("a", "investigator"), node("b", "investigator"))
    base = pinned(FALLBACK.identity).terms
    started: list[str] = []

    class Noting(Recorder):
        def start(self, attempt: Attempt) -> None:
            super().start(attempt)
            started.append(attempt.node)

    # The terms are gone once the first one started: the second is not launched.
    gone, runner, _ = run(two, ended, runner=Noting, terms=lambda: None if started else base)
    assert gone.state == "blocked" and codes(gone) == ["policy_denied"]
    assert [one.node for one in gone.agent_runs] == ["a"]
    assert [(u.attempt.node, u.why) for u in gone.unsent] == [
        ("b", "the run can no longer go on here")
    ]
    # Other terms: the rest of the round is decided again on them.
    started.clear()
    other = DispatchTerms(policy=POLICY, registry=FALLBACK.registry, in_force=FALLBACK.registry)
    moved, runner, _ = run(two, ended, runner=Noting, terms=lambda: other if started else base)
    assert moved.state == "completed" and [[a.node for a in b] for b in runner.batches] == [
        ["a"],
        ["b"],
    ]
    assert [(u.attempt.node, u.why) for u in moved.unsent] == [
        ("b", "the terms changed: decided again")
    ]
    # Cancelled while its place was being held: not launched, and the hold goes back.
    held: list[Budgets] = []

    class Holding:
        def __init__(self, budgets: Budgets) -> None:
            self.budgets = budgets
            held.append(budgets)

        def __getattr__(self, name: str) -> Any:
            return getattr(self.budgets, name)

        def reserve(self, *args: Any, **more: Any) -> Any:
            got = self.budgets.reserve(*args, **more)
            started.append("held")
            return got

    started.clear()
    stopped, runner, _ = run(
        plan(node("a", "implementer")),
        ended,
        eligible={"kimi-coder"},
        budgets=Holding,
        cancelled=lambda: bool(started),
    )
    assert stopped.state == "cancelled" and runner.batches == [] and stopped.attempts == ()
    (unsent,) = stopped.unsent
    hold = held[0].account(FALLBACK.identity.run_id).hold(unsent.attempt.run.agent_run_id)
    assert hold is not None and hold.state == "released" and not hold.launched


def test_a_writer_never_takes_the_place_or_the_money_of_a_review_under_a_lowered_budget() -> None:
    three = plan(
        node("look", "investigator"),
        node("change", "implementer", "look"),
        node("review", "reviewer", "change"),
    )
    base = pinned(FALLBACK.identity).terms
    ran: list[str] = []

    def noted(attempt: Attempt) -> AgentRun:
        ran.append(attempt.node)
        return ended(attempt)

    # Two places in all once the read ran: the second is the review's.
    fewer = DispatchTerms(policy=restricted(max_agent_runs=2), registry=FALLBACK.registry)
    short, _, _ = run(three, noted, risk=RiskLevel.MEDIUM, terms=lambda: fewer if ran else base)
    assert short.state == "blocked" and codes(short) == ["budget_exhausted"]
    assert [one.node for one in short.agent_runs] == ["look"]
    assert "no dispatch left for the steps and the reviews" in short.blockers[0].message
    # Three: the writer and the review fit, the assessment of the final diff after them not.
    three_left = DispatchTerms(policy=restricted(max_agent_runs=3), registry=FALLBACK.registry)
    for closing, nodes in ((0, ["look", "change", "review"]), (1, ["look"])):
        ran.clear()
        done, _, _ = run(
            three,
            noted,
            risk=RiskLevel.MEDIUM,
            terms=lambda: three_left if ran else base,
            closing=closing,
        )
        assert [one.node for one in done.agent_runs] == nodes, closing
    assert done.state == "blocked" and codes(done) == ["budget_exhausted"]
    # A ceiling lowered below what is kept for the review: the free writer does not start.
    ran.clear()
    paid = registry(
        **{"kimi-coder": {"qualify": {"role": "reviewer", "max_risk": "medium", "tier": 1}}}
    )
    lower = DispatchTerms(policy=restricted(max_cost_usd=Decimal("0.01")), registry=paid)
    poor, _, _ = run(
        three,
        noted,
        risk=RiskLevel.MEDIUM,
        eligible={"claude-haiku", "claude-sonnet", "kimi-coder"},
        models=paid,
        terms=lambda: lower if ran else DispatchTerms(policy=POLICY, registry=paid),
    )
    assert poor.state == "blocked" and codes(poor) == ["budget_exhausted"]
    assert [one.node for one in poor.agent_runs] == ["look"]


def test_the_places_owed_to_reviews_are_counted_in_the_reservations_transaction() -> None:
    found = accepted(plan(node("change", "implementer"), node("review", "reviewer", "change")))
    budgets = Budgets(MemoryUsageStore())
    budgets.open(found.identity, found.request, found.run.policy, found.run.snapshot.registry, NOW)
    made = found.schedule()
    (attempt,) = made.next(made.terms)
    # The policy in force is applied in the same transaction that counts the places.
    few = DispatchTerms(policy=restricted(max_agent_runs=1), registry=FALLBACK.registry)
    with pytest.raises(BudgetRefused) as refused:
        budgets.reserve(
            found.identity.run_id, attempt.run, few, NOW, input_tokens=1, output_tokens=1, owed=1
        )
    assert refused.value.reason == "agent_runs"
    assert budgets.account(found.identity.run_id).max_agent_runs == 1


def test_a_busy_model_the_reserve_was_priced_on_is_waited_for_not_paid_around() -> None:
    models_ = registry(
        **{
            "claude-sonnet": {"concurrency": 1},
            "kimi-coder": {"qualify": {"role": "reviewer", "max_risk": "medium", "tier": 1}},
        }
    )
    poor = REQUEST.model_copy(update={"budget": BudgetHint(max_cost_usd=Decimal("0.01"))})
    executed = plan(
        node("integrate", "integrator"),
        node("review-a", "reviewer", "integrate"),
        node("review-b", "reviewer", "integrate"),
    )
    for parallel in (4, 1):
        done, runner, _ = run(
            executed,
            ended,
            risk=RiskLevel.MEDIUM,
            eligible={"claude-sonnet", "gpt-codex", "kimi-coder"},
            request=poor,
            models=models_,
            under=policy(max_parallel=parallel),
        )
        assert done.state == "completed", parallel
        assert models(done) == [
            ("integrate", "gpt-codex", "succeeded"),
            ("review-a", "claude-sonnet", "succeeded"),
            ("review-b", "claude-sonnet", "succeeded"),
        ]


def test_a_review_retry_leaves_the_first_place_of_every_other_review() -> None:
    executed = plan(
        node("change", "implementer"),
        node("review-a", "reviewer", "change"),
        node("review-b", "reviewer", "change"),
    )

    def once(attempt: Attempt) -> AgentRun:
        if attempt.node == "review-a" and attempt.run.attempt == 1:
            return ended(attempt, "failed", "internal", retryable=True)
        return ended(attempt)

    three, _, _ = run(
        executed, once, risk=RiskLevel.MEDIUM, under=policy(max_agent_runs=3, max_parallel=1)
    )
    assert three.state == "blocked" and codes(three) == ["budget_exhausted"]
    assert [one.node for one in three.agent_runs] == ["change", "review-a"]
    four, _, _ = run(
        executed, once, risk=RiskLevel.MEDIUM, under=policy(max_agent_runs=4, max_parallel=1)
    )
    assert four.state == "completed"
    assert [one.node for one in four.agent_runs] == ["change", "review-a", "review-a", "review-b"]


def test_a_failure_that_may_pass_is_retried_when_no_fallback_can_be_had() -> None:
    def once(attempt: Attempt) -> AgentRun:
        if attempt.run.attempt == 1:
            return ended(attempt, "failed", "internal", retryable=True)
        return ended(attempt)

    done, _, _ = run(
        plan(node("look", "investigator")),
        once,
        eligible={"claude-haiku"},
        under=policy(max_retries=1),
    )
    assert done.state == "completed"
    assert [a.decision for a in done.attempts] == ["initial", "retry"]
    assert done.attempts[-1].run.fallback_of is None


def test_ends_are_checked_before_the_budget_hears_of_them() -> None:
    two = plan(node("a", "investigator"), node("b", "investigator"))

    # The start of the second was queued, and its acknowledgement lost.
    class Unacknowledged(Recorder):
        def start(self, attempt: Attempt) -> None:
            super().start(attempt)
            if attempt.node == "b":
                raise OSError("the acknowledgement was lost")

    held: list[Budgets] = []

    def keep(budgets: Budgets) -> Budgets:
        held.append(budgets)
        return budgets

    late, _, _ = run(two, ended, runner=Unacknowledged, budgets=keep)
    assert late.state == "blocked" and codes(late) == ["uncertain_external_action"]
    assert [one.node for one in late.agent_runs] == ["a", "b"] and late.unresolved == ()
    hold = held[0].account(FALLBACK.identity.run_id).hold(late.attempts[1].run.agent_run_id)
    assert hold is not None and hold.state != "open"

    # An end of nothing launched blocks the run; the real ends of the batch are taken.
    class Foreign(Recorder):
        def wait(self) -> list[AgentRun]:
            ends = super().wait()
            return [ends[0].model_copy(update={"agent_run_id": "arun_" + "9" * 32}), *ends]

    foreign, _, _ = run(two, ended, runner=Foreign)
    assert foreign.state == "blocked" and codes(foreign) == ["router_error"]
    assert [one.node for one in foreign.agent_runs] == ["a", "b"]

    # A wait that gives no end leaves what runs unresolved.
    class Empty(Recorder):
        def wait(self) -> list[AgentRun]:
            return []

    empty, _, _ = run(two, ended, runner=Empty)
    assert empty.state == "blocked" and [a.node for a in empty.unresolved] == ["a", "b"]


def test_an_attempt_the_budget_holds_under_other_terms_is_not_launched() -> None:
    found = accepted(plan(node("look", "investigator")))
    budgets = Budgets(MemoryUsageStore())
    budgets.open(found.identity, found.request, found.run.policy, found.run.snapshot.registry, NOW)
    first = drive(
        found.schedule(), Recorder(ended), budgets, lambda: found.run.terms, clock=lambda: NOW
    )
    assert first.state == "completed"
    for tokens in (RUN_TOKENS, Tokens(19_999, 4_000)):
        again = Schedule(
            found.planned,
            found.run,
            found.identity,
            found.request,
            found.context,
            use_mode=USE,
            tokens=tokens,
        )
        runner = Recorder(ended)
        second = drive(again, runner, budgets, lambda: found.run.terms, clock=lambda: NOW)
        assert second.state == "blocked" and codes(second) == ["uncertain_external_action"]
        assert second.attempts == () and runner.batches == []


def test_the_review_that_counts_is_one_of_all_the_work_by_a_maker_that_wrote_none_of_it() -> None:
    # A review after each of two independent writers is no review of the revision.
    halves = plan(
        node("one", "implementer"),
        node("check-one", "reviewer", "one"),
        node("two", "implementer"),
        node("check-two", "reviewer", "two"),
    )
    early, runner, _ = run(halves, ended, risk=RiskLevel.MEDIUM)
    assert early.state == "blocked" and codes(early) == ["missing_independent_review"]
    assert runner.batches == []
    # One step and a reader: no review is owed until the risk is raised to one the policy
    # demands a review at, and then the plan has none of the work.
    one_step = plan(
        node("one", "implementer"),
        node("look", "investigator", "one"),
    )
    late, _, made = run(
        one_step, ended, reassess=lambda end: RiskLevel.HIGH if end.node == "one" else None
    )
    assert made.risk == RiskLevel.HIGH
    assert late.state == "blocked" and codes(late) == ["missing_independent_review"]
    assert "one" in [each.node for each in late.agent_runs]
    assert "look" not in [each.node for each in late.agent_runs]
    # With a review of each part and of both, by a maker that wrote neither, it completes.
    whole = plan(
        node("one", "implementer"),
        node("check-one", "reviewer", "one"),
        node("two", "implementer", "one"),
        node("check", "reviewer", "one", "two"),
    )
    done, _, _ = run(whole, ended, risk=RiskLevel.MEDIUM)
    assert done.state == "completed"
    # Both reviewed together and the first part not on its own: the plan owes that review.
    unparted = plan(
        node("one", "implementer"),
        node("two", "implementer", "one"),
        node("check", "reviewer", "one", "two"),
    )
    missing, runner, _ = run(unparted, ended)
    assert missing.state == "blocked" and codes(missing) == ["missing_independent_review"]
    assert "of the work of one, which the plan does not have" in missing.blockers[0].message
    assert runner.batches == []
    makers = {each.node: each.model.manufacturer for each in done.agent_runs}
    assert makers["check"] not in {makers["one"], makers["two"]}
    assert makers["check-one"] != makers["one"]


def test_a_review_counts_only_while_its_registry_id_still_names_the_model_that_did_it() -> None:
    reviewers: list[str] = []

    def recorded(attempt: Attempt) -> AgentRun:
        if attempt.run.role is Role.REVIEWER:
            reviewers.append(attempt.run.model.registry_id)
        return ended(attempt)

    base = pinned(FALLBACK.identity).terms

    def now() -> DispatchTerms:
        if not reviewers:
            return base
        renamed = registry(**{reviewers[0]: {"model": "another-model"}})
        return DispatchTerms(policy=POLICY, registry=FALLBACK.registry, in_force=renamed)

    done, _, _ = run(
        plan(node("change", "implementer"), node("review", "reviewer", "change")),
        recorded,
        risk=RiskLevel.MEDIUM,
        terms=now,
    )
    assert done.state == "blocked" and codes(done) == ["missing_independent_review"]
    assert "or is another model now" in done.blockers[0].message


def test_terms_withdrawn_while_an_attempt_is_held_launch_nothing() -> None:
    base = pinned(FALLBACK.identity).terms
    held: list[Budgets] = []

    class Withdrawing:
        def __init__(self, budgets: Budgets) -> None:
            self.budgets = budgets
            held.append(budgets)

        def __getattr__(self, name: str) -> Any:
            return getattr(self.budgets, name)

        def reserve(self, *args: Any, **more: Any) -> Any:
            got = self.budgets.reserve(*args, **more)
            held.append(self.budgets)
            return got

    done, runner, _ = run(
        plan(node("change", "implementer")),
        ended,
        eligible={"kimi-coder"},
        budgets=Withdrawing,
        terms=lambda: None if len(held) > 1 else base,
    )
    assert done.state == "blocked" and codes(done) == ["policy_denied"]
    assert runner.batches == [] and done.attempts == ()
    (unsent,) = done.unsent
    hold = held[0].account(FALLBACK.identity.run_id).hold(unsent.attempt.run.agent_run_id)
    assert hold is not None and hold.state == "released" and not hold.launched


def test_a_charge_that_takes_the_money_kept_for_a_review_stops_the_free_work_after_it() -> None:
    paid = registry(
        **{
            "kimi-coder": {
                "qualifications": [
                    {"role": "investigator", "max_risk": "medium", "tier": 1},
                    {"role": "reviewer", "max_risk": "medium", "tier": 1},
                ]
            }
        }
    )
    budget = FALLBACK.request.model_copy(
        update={"budget": BudgetHint(max_cost_usd=Decimal("0.05"))}
    )
    three = plan(
        node("look", "investigator"),
        node("change", "implementer", "look"),
        node("review", "reviewer", "change"),
    )

    def charged(usd: str) -> Callable[[Attempt], AgentRun]:
        def end(attempt: Attempt) -> AgentRun:
            done = ended(attempt)
            if attempt.run.model.registry_id != "kimi-coder":
                return done
            cost = Cost(basis="measured", usd=Decimal(usd))
            return done.model_copy(update={"usage": Usage(cost=cost)})

        return end

    for usd, state in (("0.040", "blocked"), ("0.010", "completed")):
        done, _, _ = run(
            three,
            charged(usd),
            risk=RiskLevel.MEDIUM,
            eligible={"claude-sonnet", "kimi-coder"},
            request=budget,
            models=paid,
        )
        assert done.state == state, usd
        if state == "blocked":
            assert codes(done) == ["budget_exhausted"]
            assert [one.node for one in done.agent_runs] == ["look"]
        else:
            assert models(done) == [
                ("look", "kimi-coder", "succeeded"),
                ("change", "claude-sonnet", "succeeded"),
                ("review", "kimi-coder", "succeeded"),
            ]


def test_the_last_retry_is_there_for_a_writer_and_a_reviewer_the_review_waits_for() -> None:
    executed = plan(node("merge", "integrator"), node("review", "reviewer", "merge"))
    for failing in ("merge", "review"):

        def once(attempt: Attempt, failing: str = failing) -> AgentRun:
            if attempt.node == failing and attempt.run.attempt == 1:
                return ended(attempt, "failed", "internal", retryable=True)
            return ended(attempt)

        done, _, _ = run(
            executed,
            once,
            risk=RiskLevel.MEDIUM,
            eligible={"gpt-codex", "claude-sonnet"},
            under=policy(max_retries=1),
        )
        assert done.state == "completed", failing
        assert models(done) == [
            ("merge", "gpt-codex", "failed" if failing == "merge" else "succeeded"),
            *([("merge", "gpt-codex", "succeeded")] if failing == "merge" else []),
            ("review", "claude-sonnet", "failed" if failing == "review" else "succeeded"),
            *([("review", "claude-sonnet", "succeeded")] if failing == "review" else []),
        ]


def test_a_runner_that_cannot_be_asked_to_stop_leaves_what_it_runs_unresolved() -> None:
    started: list[str] = []
    held: list[Budgets] = []

    class Unstoppable(Recorder):
        def start(self, attempt: Attempt) -> None:
            super().start(attempt)
            started.append(attempt.node)

        def cancel(self) -> None:
            raise OSError("the runtime went away")

    def keep(budgets: Budgets) -> Budgets:
        held.append(budgets)
        return budgets

    two = plan(node("a", "investigator"), node("b", "investigator"))
    done, _, _ = run(two, ended, runner=Unstoppable, budgets=keep, cancelled=lambda: bool(started))
    assert done.state == "blocked" and codes(done) == ["uncertain_external_action"]
    assert [a.node for a in done.unresolved] == ["a"] and [u.attempt.node for u in done.unsent] == [
        "b"
    ]
    hold = held[0].account(FALLBACK.identity.run_id).hold(done.unresolved[0].run.agent_run_id)
    assert hold is not None and hold.state == "open"


def test_a_runner_whose_ends_make_no_progress_leaves_what_runs_unresolved() -> None:
    class Repeating(Recorder):
        def __init__(self, dispatch: Callable[[Attempt], AgentRun]) -> None:
            super().__init__(dispatch)
            self.given: list[AgentRun] = []

        def wait(self) -> list[AgentRun]:
            if not self.given:
                self.given = [self._dispatch(self._started[0])]
            return list(self.given)

    two = plan(node("a", "investigator"), node("b", "investigator"))
    done, _, _ = run(two, ended, runner=Repeating)
    assert done.state == "blocked"
    assert codes(done) == ["router_error", "uncertain_external_action"]
    assert [one.node for one in done.agent_runs] == ["a"]
    assert [a.node for a in done.unresolved] == ["b"]


def test_a_budget_alone_lowered_since_the_plan_was_assessed_is_no_new_plan() -> None:
    found = accepted(plan(node("change", "implementer")))
    fewer = pinned(found.identity, restricted(max_agent_runs=8))
    made = replace(found, run=fewer).schedule()
    assert made.policy == found.run.policy
    floor = RiskFloorRule(id="x", min_risk=RiskLevel.HIGH, reason="x", paths=("docs/x.md",))
    floored = POLICY.model_copy(update={"restricted_by": "38", "later_floors": (floor,)})
    with pytest.raises(Refused, match="another policy"):
        replace(found, run=pinned(found.identity, floored)).schedule()
    unbound = replace(found, planned=replace(found.planned, policy=None))
    with pytest.raises(Refused, match="another policy"):
        unbound.schedule()


# --- a plan made ------------------------------------------------------------------------------

PROPOSAL: dict[str, Any] = {
    "contract_version": "1",
    "nodes": [
        {
            "id": "look",
            "role": "investigator",
            "title": "Look",
            "instructions": "Read the deploy notes.",
            "capabilities": ["read-repo"],
        },
        {
            "id": "change",
            "role": "implementer",
            "title": "Change",
            "instructions": "Tidy them.",
            "depends_on": ["look"],
            "write_scope": ["docs/deploy.md"],
            "capabilities": ["edit-files"],
        },
    ],
}
TOKENS = Tokens(20_000, 4_000)
CHECK = {
    "id": "check",
    "role": "reviewer",
    "title": "Check",
    "instructions": "Do check.",
    "depends_on": ["change"],
}


def planners(run: RunConfiguration) -> RunConfiguration:
    """``gpt-codex`` a planner too, so the registered edge from ``claude-sonnet`` leads to one."""
    document = run.snapshot.registry.model_dump(mode="json")
    for entry in document["models"]:
        if entry["id"] == "gpt-codex":
            entry["qualifications"].append({"role": "planner", "max_risk": "high", "tier": 1})
    return replace(run, snapshot=replace(run.snapshot, registry=ModelRegistry.parse(document)))


def window(run: RunConfiguration, model: str, tokens: int) -> RunConfiguration:
    """``model`` with a context window of ``tokens`` and no output limit of its own."""
    document = run.snapshot.registry.model_dump(mode="json")
    for entry in document["models"]:
        if entry["id"] == model:
            entry["context_window"] = tokens
            entry["max_output_tokens"] = None
    return replace(run, snapshot=replace(run.snapshot, registry=ModelRegistry.parse(document)))


def proposed(*changes: dict[str, Any], extra: tuple[dict[str, Any], ...] = ()) -> str:
    padded = (*changes, *({},) * (len(PROPOSAL["nodes"]) - len(changes)))
    nodes = [dict(one, **change) for one, change in zip(PROPOSAL["nodes"], padded, strict=True)]
    return json.dumps({**PROPOSAL, "nodes": [*nodes, *extra]})


def make(
    run: RunConfiguration,
    who: RunIdentity,
    built: Any,
    request: Any,
    got: Any,
    asker: Any,
    **more: Any,
) -> planning.Planned:
    return planning.make_plan(
        run,
        who,
        built,
        request,
        got,
        asker,
        use_mode=INTERACTIVE,
        tokens=more.pop("tokens", TOKENS),
        clock=lambda: INTAKE_NOW,
        **more,
    )


def test_a_low_simple_request_goes_to_one_worker_without_a_planner(tmp_path: Path) -> None:
    named = "Tidy the deploy notes in docs/deploy.md."
    for policy_, direct, text in (
        ("infra-inherit.yaml", True, named),
        (None, False, named),
        ("infra-inherit.yaml", False, "Tidy the deploy notes."),
    ):
        with bench(
            tmp_path / f"{direct}-{len(text)}-{policy_}",
            Sources(),
            policy=policy_,
            files={"docs/deploy.md": "# Deploy\n"},
        ) as found:
            request = found.request("execute-text.json", client=CLI, task={"text": text})
            built = found.context(request)
            run, who = found.run, found.identity(request)
            got = assess.assess(run, who, built, request, claim(), clock=lambda: INTAKE_NOW)
            asker = Asker({"claude-sonnet": proposed()})
            made = make(run, who, built, request, got, asker)
        assert made.plan is not None and made.blockers == ()
        assert made.assessment is not None and made.assessment.subject.kind == "plan"
        if direct:
            # The project reviews from medium: a low, simple request needs no planner.
            assert asker.asked == [] and made.plan.origin.source == "direct"
            (only,) = made.plan.nodes
            assert (only.id, only.role, only.write_scope) == (
                "implement",
                "implementer",
                ("docs/deploy.md",),
            )
            assert only.routing is not None and only.routing.model == "claude-sonnet"
            assert made.assessment.effective.risk == "low"
        elif policy_ is None:
            # The same request where the project reviews everything is planned and reviewed.
            assert [model for model, _ in asker.asked] == ["claude-sonnet"]
            assert [node.id for node in made.plan.nodes] == ["look", "change", "review"]
        else:
            # Naming no file, what it changes is a planner's to say.
            assert made.rejected[0] == (
                "router",
                "the requirements do not name the one file they change",
            )
            assert [model for model, _ in asker.asked] == ["claude-sonnet"]
            assert made.plan.origin.source == "model"


def test_a_planner_plans_and_the_router_adds_the_review_the_policy_demands(
    tmp_path: Path,
) -> None:
    with bench(tmp_path, Sources(), policy="infra-inherit.yaml") as found:
        request = found.request(
            "execute-text.json", client=CLI, task={"text": "Tidy the deploy notes."}
        )
        built = found.context(request)
        run, who = found.run, found.identity(request)
        got = assess.assess(
            run, who, built, request, claim(risk="medium"), clock=lambda: INTAKE_NOW
        )
        made = {}
        first = {**CHECK, "depends_on": ["change"]}
        taken = (
            {"id": "review", "role": "investigator", "title": "R", "instructions": "Read."},
            {"id": "review-2", "role": "investigator", "title": "R", "instructions": "Read."},
        )
        for name, answer in (
            ("lacking", proposed()),
            ("reviewed", proposed(extra=(CHECK,))),
            ("taken", proposed(extra=taken)),
        ):
            asker = Asker({"claude-sonnet": answer})
            made[name] = make(run, who, built, request, got, asker)
        # The same plan, its reviewer listed first.
        nodes = json.loads(proposed())["nodes"]
        flipped = json.dumps({**PROPOSAL, "nodes": [first, *nodes]})
        made["flipped"] = make(run, who, built, request, got, Asker({"claude-sonnet": flipped}))
    question = asker.asked[0][1]
    assert question.input.role == "planner" and question.input.answer == "PlanProposal"
    assert question.instructions == prompts.INSTRUCTIONS["planner"]
    plan = made["lacking"].plan
    assert plan is not None and plan.origin.model == "claude-sonnet"
    by_id = {node.id: node for node in plan.nodes}
    assert list(by_id) == ["look", "change", "review"]
    review = by_id["review"]
    assert review.depends_on == ("change",) and review.routing is not None
    assert review.routing.reason.startswith("added by the router")
    assert review.routing.manufacturer != by_id["change"].routing.manufacturer  # type: ignore[union-attr]
    assert review.instructions == planning.REVIEW_INSTRUCTIONS
    # A review the planner already put after every writer is not doubled, and asks it all.
    kept = made["reviewed"].plan
    assert kept is not None and [node.id for node in kept.nodes] == ["look", "change", "check"]
    check = kept.nodes[2]
    assert check.instructions.startswith(planning.REVIEW_INSTRUCTIONS)
    assert check.instructions.endswith("Do check.")
    # Routed in the order of the dependencies, however the plan lists them.
    flipped_plan = made["flipped"].plan
    assert flipped_plan is not None
    routed = {n.id: n.routing.model for n in flipped_plan.nodes if n.routing}
    assert routed == {n.id: n.routing.model for n in kept.nodes if n.routing}
    # The router's review takes an ID no node of the plan has.
    taken_plan = made["taken"].plan
    assert taken_plan is not None and taken_plan.nodes[-1].id == "review-3"


def test_a_proposal_is_a_claim_held_to_the_policy(tmp_path: Path) -> None:
    with bench(tmp_path, Sources(), policy="infra-inherit.yaml") as found:
        request = found.request(
            "execute-text.json", client=CLI, task={"text": "Tidy the deploy notes."}
        )
        built = found.context(request)
        run, who = found.run, found.identity(request)
        got = assess.assess(
            run, who, built, request, claim(risk="medium"), clock=lambda: INTAKE_NOW
        )

        def made(answers: dict[str, Any], under: RunConfiguration = run, **more: Any) -> Any:
            asker = Asker(answers)
            return make(under, who, built, request, more.pop("got", got), asker, **more), asker

        beyond, _ = made({"claude-sonnet": proposed({"capabilities": ["deploy"]})})
        unrouted, _ = made({"claude-sonnet": proposed({"capabilities": ["monitoring-read"]})})
        circle, _ = made({"claude-sonnet": proposed({"depends_on": ["change"]})})
        alone, lone = made({"claude-sonnet": "no plan, sorry"})
        small, tiny = made({"claude-sonnet": proposed()}, tokens=Tokens(1, 1))
        two = planners(run)
        # claude-sonnet, the cheapest, has 1 000 tokens to read beside 4 000 written.
        cramped = window(two, "claude-sonnet", 5_000)
        over, passed = made(
            {"claude-sonnet": proposed(), "gpt-codex": proposed()},
            cramped,
            refresh=lambda: cramped,
            tokens=TOKENS,
        )
        second, both = made(
            {"claude-sonnet": "no", "gpt-codex": proposed()}, two, refresh=lambda: two
        )
        once, one = made(
            {"claude-sonnet": "no", "gpt-codex": proposed()}, two, refresh=lambda: two, tries=1
        )
        # Passed over by the asker under newer terms: no try, and the next is asked first,
        # on the run as it is then, which is what the plan is offered under.
        newer = window(two, "kimi-coder", 300_000)
        skipped, skipper = made(
            {"claude-sonnet": classify.UNFIT, "gpt-codex": proposed()},
            two,
            refresh=lambda: newer,
            tries=1,
        )
        # Withdrawn while the first was asked, or no run to ask it on: nobody else is asked.
        gone, withdrawn = made(
            {"claude-sonnet": "no", "gpt-codex": proposed()}, two, refresh=lambda: run
        )
        stopped, none = made({"claude-sonnet": "no", "gpt-codex": proposed()}, two)
        # A floor the policy has now that the request's assessment did not know.
        floor = RiskFloorRule(
            id="deploy-notes", min_risk=RiskLevel.HIGH, reason="x", keywords=("deploy",)
        )
        floored = replace(two, policy=two.policy.model_copy(update={"risk_floors": (floor,)}))
        moved, unasked = made({"claude-sonnet": "no", "gpt-codex": proposed()}, floored)
        # A policy without retries: one planner is asked.
        limits = two.policy.limits.model_copy(update={"max_retries": 0})
        strict = replace(two, policy=two.policy.model_copy(update={"limits": limits}))
        capped, capper = made(
            {"claude-sonnet": "no", "gpt-codex": proposed()}, strict, refresh=lambda: strict
        )
        later, asked_once = made(
            {"claude-sonnet": "no", "gpt-codex": proposed()}, two, refresh=lambda: floored
        )
        old = got.model_copy(
            update={"effective": got.effective.model_copy(update={"policy_version": "9/9"})}
        )
        stale, _ = made({"claude-sonnet": proposed()}, got=old)
        with pytest.raises(ValueError, match="one planner, or two"):
            made({}, tries=3)
        with pytest.raises(ValueError, match="another run"):
            made({}, got=got.model_copy(update={"run_id": "run_" + "e" * 32}))
        with pytest.raises(ValueError, match="not of this request"):
            made(
                {},
                got=got.model_copy(
                    update={"subject": got.subject.model_copy(update={"kind": "plan"})}
                ),
            )
        made_plan = second.plan
        assert made_plan is not None
        schedule_ = Schedule(second, two, who, request, built, use_mode=INTERACTIVE, tokens=TOKENS)
        assert schedule_.risk == second.assessment.effective.risk  # type: ignore[union-attr]
    # Turned down in the router's words: how many nodes ask for how many capabilities the
    # policy does not give, never which (ADR 0029).
    assert beyond.plan is None and beyond.rejected == (
        (
            "claude-sonnet",
            "1 of its 2 nodes ask for capabilities the policy does not give their role "
            "(1 not given)",
        ),
    )
    assert "deploy" not in beyond.blockers[0].message
    # Allowed, but no model has it: a plan whose node says why nobody can take it, at no price.
    assert unrouted.plan is not None and [b.code for b in unrouted.blockers] == [
        "no_eligible_model"
    ]
    assert "node 'look'" in unrouted.blockers[0].message
    assert unrouted.plan.estimate.basis == "unknown"
    assert unrouted.plan.nodes[0].estimate is not None
    assert unrouted.plan.nodes[0].estimate.basis == "unknown"
    assert circle.plan is None and circle.rejected
    assert [b.code for b in beyond.blockers] == ["no_eligible_model"]
    # Only claude-sonnet plans in this registry: nobody else is asked.
    assert alone.plan is None and [m for m, _ in lone.asked] == ["claude-sonnet"]
    assert alone.rejected == (("claude-sonnet", "its answer is no plan in the contract"),)
    # A question larger than the dispatch may read is not asked.
    assert small.plan is None and tiny.asked == []
    assert [m for m, _ in both.asked] == ["claude-sonnet", "gpt-codex"]
    assert both.replaced == [None, "claude-sonnet"]
    # A planner its question is too large for is passed over before it is chosen: no try,
    # and the next is asked as the first, not as its fallback.
    assert over.plan is not None and over.plan.origin.model == "gpt-codex"
    assert [m for m, _ in passed.asked] == ["gpt-codex"] and passed.replaced == [None]
    assert ("claude-sonnet", "the question is more than it can be held to read") in over.rejected
    assert second.plan is not None and second.plan.origin.model == "gpt-codex"
    assert once.plan is None and [m for m, _ in one.asked] == ["claude-sonnet"]
    assert capped.plan is None and [m for m, _ in capper.asked] == ["claude-sonnet"]
    assert ("router", "the policy allows no other planner to be asked") in capped.rejected
    assert skipped.plan is not None and skipped.plan.origin.model == "gpt-codex"
    assert [m for m, _ in skipper.asked] == ["claude-sonnet", "gpt-codex"]
    assert skipper.replaced == [None, None]
    assert skipped.terms == newer.terms != two.terms
    assert second.terms == two.terms
    assert ("claude-sonnet", "the question is more than it can be held to read") in skipped.rejected
    for nobody, asker in ((gone, withdrawn), (stopped, none)):
        assert nobody.plan is None and [m for m, _ in asker.asked] == ["claude-sonnet"]
    # An assessment that no longer stands is assessed again before anything is planned.
    for no in (moved, stale, later):
        assert no.plan is None and [b.code for b in no.blockers] == ["stale_evidence"]
    assert unasked.asked == [] and [m for m, _ in asked_once.asked] == ["claude-sonnet"]


#: A planner's answer in the shapes of the Claude planner's that the reference install turned
#: down (TCD-106): four nodes in a chain, each asking for capabilities nobody defined. Its words
#: are made up for the test, so that any of them found in what the router says is the planner's.
INVENTED: dict[str, Any] = {
    "contract_version": "1",
    "nodes": [
        {
            "id": "zq-inventory",
            "role": "investigator",
            "title": "Zq inventory",
            "instructions": "Zq: list what the firewall holds.",
            "capabilities": ["zq-health-read", "zq-firewall-read", "zq-tracker-read"],
            "checks": [],
            "depends_on": [],
            "write_scope": [],
        },
        {
            "id": "zq-decision",
            "role": "reviewer",
            "title": "Zq decision",
            "instructions": "Zq: decide what to move.",
            "capabilities": ["zq-tracker-read"],
            "checks": [],
            "depends_on": ["zq-inventory"],
            "write_scope": [],
        },
        {
            "id": "zq-migrate",
            "role": "implementer",
            "title": "Zq migrate",
            "instructions": "Zq: move the rules.",
            "capabilities": ["zq-firewall-write", "zq-iac-write"],
            "checks": [],
            "depends_on": ["zq-decision"],
            "write_scope": ["docs/zq/**"],
        },
        {
            "id": "zq-verify",
            "role": "reviewer",
            "title": "Zq verify",
            "instructions": "Zq: check the move.",
            "capabilities": ["zq-firewall-read", "zq-tracker-read"],
            "checks": [],
            "depends_on": ["zq-migrate"],
            "write_scope": [],
        },
    ],
    "rationale": "Zq: inventory, decide, move, verify.",
}
#: The same answer with only capabilities the policy gives each role: a plan that is taken
#: unless something else turns it down.
GIVEN: dict[str, Any] = {
    **INVENTED,
    "nodes": [
        {**node, "capabilities": ["edit-files"] if node["role"] == "implementer" else ["read-repo"]}
        for node in INVENTED["nodes"]
    ],
}


def words_of(answer: dict[str, Any]) -> set[str]:
    """What a planner wrote in its answer: node IDs, titles, instructions and capabilities."""
    said = {answer.get("rationale") or ""}
    for node in answer["nodes"]:
        said |= {node["id"], node["title"], node["instructions"], *node.get("capabilities", ())}
    return said - {""} - {"read-repo", "edit-files"}


def test_each_answer_a_planner_is_turned_down_for_is_said_by_reason_in_the_router_s_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every way ``make_plan`` turns a planner's answer down tells the caller why, by one of the
    router's reasons and counts (ADR 0029), before another planner is asked; ``rejected`` and
    the blocker say the same words, and none of them is the planner's."""
    with bench(tmp_path, Sources(), policy="infra-inherit.yaml") as found:
        request = found.request(
            "execute-text.json", client=CLI, task={"text": "Tidy the deploy notes."}
        )
        built = found.context(request)
        run, who = found.run, found.identity(request)
        got = assess.assess(
            run, who, built, request, claim(risk="medium"), clock=lambda: INTAKE_NOW
        )

        def turned(
            answer: dict[str, Any] | str, under: RunConfiguration = run, **more: Any
        ) -> planning.Rejection:
            told: list[tuple[str, planning.Rejection]] = []
            text = answer if isinstance(answer, str) else json.dumps(answer)
            made = make(
                under,
                who,
                built,
                request,
                got,
                Asker({"claude-sonnet": text}),
                turned_down=lambda model, why: told.append((model, why)),
                **more,
            )
            assert made.plan is None
            (said,) = told
            assert made.rejected == (("claude-sonnet", said[1].why),)
            assert [blocker.message for blocker in made.blockers] == [
                f"claude-sonnet: {said[1].why}"
            ]
            if not isinstance(answer, str):
                for word in words_of(answer):
                    assert word not in said[1].why, word
            return said[1]

        def limited(**changed: Any) -> RunConfiguration:
            limits = run.policy.limits.model_copy(
                update={
                    k: v for k, v in changed.items() if k in type(run.policy.limits).model_fields
                }
            )
            budget = run.policy.budget.model_copy(
                update={
                    k: v for k, v in changed.items() if k in type(run.policy.budget).model_fields
                }
            )
            return replace(
                run, policy=run.policy.model_copy(update={"limits": limits, "budget": budget})
            )

        cycle = {
            **GIVEN,
            "nodes": [{**GIVEN["nodes"][0], "depends_on": ["zq-verify"]}, *GIVEN["nodes"][1:]],
        }
        # One node of four asks for one capability its role is not given, beside one it is.
        last = GIVEN["nodes"][-1]
        partly = {
            **GIVEN,
            "nodes": [*GIVEN["nodes"][:-1], {**last, "capabilities": ["read-repo", "zq-read"]}],
        }
        # The last node depends on the second, beside the third: a fan-out of two.
        wide = {**GIVEN, "nodes": [*GIVEN["nodes"][:-1], {**last, "depends_on": ["zq-decision"]}]}
        found_reasons = {
            "words": turned("Zq: here is no plan."),
            "cycle": turned(cycle),
            "invented": turned(INVENTED),
            "partly": turned(partly),
            "split": turned(GIVEN, replace(run, directory=True)),
            "budget": turned(GIVEN, limited(max_agent_runs=3)),
            "left": turned(GIVEN, places=lambda _: 2),
            "limits": turned(GIVEN, limited(max_depth=2)),
            "nodes": turned(GIVEN, limited(max_nodes=3)),
            "fan-out": turned(wide, limited(max_fan_out=1)),
        }
        with monkeypatch.context() as patched:
            patched.setattr(planning, "_total", lambda routes: Decimal("1000"))
            found_reasons["ceiling"] = turned(GIVEN)
        # A proposal's graph is checked as it is read. What the plan's contract says of the
        # plan with the router's nodes beside it may quote the planner: the router's words.
        quoted = ValueError("node 'zq-verify' depends on unknown node 'zq-migrate'")

        def refused(*_: Any, **__: Any) -> Any:
            raise quoted

        with monkeypatch.context() as patched:
            patched.setattr(planning, "shape", refused)
            found_reasons["graph"] = turned(GIVEN)
        with monkeypatch.context() as patched:
            patched.setattr(planning.ExecutionPlan, "from_proposal", refused)
            found_reasons["contract"] = turned(GIVEN)
        with monkeypatch.context() as patched:
            # A risk that is higher every time the plan is assessed again never settles.
            higher = itertools.count(1_000, -1)
            patched.setattr(planning, "risk_rank", lambda level: next(higher))
            found_reasons["risk"] = turned(GIVEN)
    counted = {
        name: (one.reason, one.nodes, one.at_fault, one.capabilities)
        for name, one in found_reasons.items()
    }
    assert counted == {
        "words": ("not_a_plan", 0, 0, 0),
        "cycle": ("not_a_plan", 0, 0, 0),
        "graph": ("not_a_plan", 0, 0, 0),
        "contract": ("not_a_plan", 0, 0, 0),
        # Four nodes, every one asking for one at least, five names among them.
        "invented": ("capability_not_given", 4, 4, 5),
        "partly": ("capability_not_given", 4, 1, 1),
        "split": ("split_outside_a_repository", 4, 0, 0),
        "budget": ("more_nodes_than_the_budget", 4, 0, 0),
        "left": ("more_dispatches_than_left", 4, 0, 0),
        "limits": ("over_the_plan_limits", 4, 0, 0),
        "nodes": ("over_the_plan_limits", 4, 0, 0),
        "fan-out": ("over_the_plan_limits", 4, 0, 0),
        "ceiling": ("over_the_ceiling", 4, 0, 0),
        "risk": ("risk_unsettled", 4, 0, 0),
    }
    assert found_reasons["invented"].why == (
        "4 of its 4 nodes ask for capabilities the policy does not give their role (5 not given)"
    )


def test_a_planner_is_told_what_each_role_may_ask_for_by_the_policy_in_force(
    tmp_path: Path,
) -> None:
    """The planner's question lists, for each role a node may have, the capabilities the policy
    in force gives its profile (ADR 0029); a capability the operator took since is not in it,
    and the classifier is shown none."""
    with bench(tmp_path, Sources(), policy="infra-inherit.yaml") as found:
        request = found.request(
            "execute-text.json", client=CLI, task={"text": "Tidy the deploy notes."}
        )
        built = found.context(request)
        run = found.run
        asked = planning.question(run, built, request, "claude-sonnet")
        listed = {one.role: one.capabilities for one in asked.input.capabilities}
        assert listed == {
            role: tuple(sorted(route_module.allowed(run.policy, Role(role))))
            for role in ("investigator", "implementer", "integrator", "reviewer")
        }
        assert "edit-files" in listed["implementer"] and "edit-files" not in listed["reviewer"]
        # Shown as the question's data, and the instructions say what it is for.
        assert json.loads(asked.canonical_json())["input"]["capabilities"]
        assert "'capabilities' lists for its role" in asked.instructions
        # A profile narrowed since: what is listed is the policy's as it is now.
        narrowed = run.policy.model_copy(
            update={
                "profiles": tuple(
                    one.model_copy(update={"capabilities": ("read-repo",)})
                    if one.profile == "worker"
                    else one
                    for one in run.policy.profiles
                )
            }
        )
        now = planning.question(replace(run, policy=narrowed), built, request, "claude-sonnet")
        assert {one.role: one.capabilities for one in now.input.capabilities}["implementer"] == (
            "read-repo",
        )
        shown = classify.shown(run, built, request, "claude-haiku").input
        assert shown.capabilities == ()
        # Only a planner is shown what a node may ask for.
        with pytest.raises(ValueError, match="only a planner is shown"):
            EvalInput.parse(
                {
                    **shown.model_dump(mode="json"),
                    "capabilities": [{"role": "reviewer", "capabilities": ["read-repo"]}],
                }
            )
        with pytest.raises(ValueError, match="listed once"):
            EvalInput.parse(
                {
                    **asked.input.model_dump(mode="json"),
                    "capabilities": [{"role": "reviewer"}, {"role": "reviewer"}],
                }
            )


def test_a_model_whose_window_cannot_hold_its_tools_is_passed_over_before_it_is_chosen() -> None:
    """A large tool surface: each name a Claude Code child is handed is counted in the dispatch's
    size, every byte a token (ADR 0029). A model whose window leaves less than that to read is
    passed over, Codex's one line of the server fits, and a role given no tools is not
    concerned."""
    names = tuple(f"monitoring__item_get_{n:04d}_of_a_host_by_its_name" for n in range(400))
    shown = handed("claude-code", names)
    assert shown == 4_096 + sum(len(f"mcp__tools__{name}") + 4 for name in names)
    assert 0 < handed("codex", names) < 512 and handed("gemini-cli", names) == 0
    # What the first request of Codex 0.173 and 0.174 grew by with the run's server, as sent
    # (``test_runtime_live``), whatever its tools: counted, and not too low.
    assert handed("codex", names) == handed("codex", names[:1]) >= 289
    assert handed("claude-code", ()) == handed("codex", ()) == 0
    # claude-sonnet reads 20,000 at most beside the 4,000 it writes in a window of 24,000; its
    # tools take more than that.
    small = registry(**{"claude-sonnet": {"context_window": 24_000}})
    bare = DispatchTerms(policy=POLICY, registry=small)
    tooled = replace(bare, tools=(("worker", names),))
    assert route(bare, need(Role.IMPLEMENTER)).model == "claude-sonnet"
    passed = route(tooled, need(Role.IMPLEMENTER))
    why = {each.model: each.excluded for each in passed.considered}
    assert why["claude-sonnet"] == "the tools it would be handed are more than it may read"
    assert passed.model == "gpt-codex"
    # With its prompt known, the tools are counted beside it.
    assert route(replace(bare, tools=(("worker", names[:10]),)), need(Role.IMPLEMENTER)).model == (
        "claude-sonnet"
    )
    assert (
        route(
            replace(bare, tools=(("worker", names[:10]),)),
            need(Role.IMPLEMENTER, reads=20_000 - handed("claude-code", names[:10]) + 1),
        ).model
        != "claude-sonnet"
    )
    # A reviewer's profile is given none of them: the window is the reviewer's.
    assert (
        route(tooled, need(Role.REVIEWER, eligible=ELIGIBLE)).model
        == route(bare, need(Role.REVIEWER, eligible=ELIGIBLE)).model
    )


def test_a_direct_plan_writes_only_the_one_file_the_request_names(tmp_path: Path) -> None:
    files = {"README.md": "# Readme\n", "Makefile": "all:\n", "docs/old.md": "# Old\n"}
    cases = (
        ("Update the README for version 2.4.", None),
        ("Update README using docs/old.md as a reference.", None),
        ("Update README.md and docs/old.md.", None),
        ("Update the Makefile.", ("Makefile",)),
        ("Fix the typo in docs/old.md.", ("docs/old.md",)),
    )
    for number, (text, scope) in enumerate(cases):
        with bench(
            tmp_path / str(number), Sources(), policy="infra-inherit.yaml", files=files
        ) as found:
            request = found.request("execute-text.json", client=CLI, task={"text": text})
            built = found.context(request)
            run, who = found.run, found.identity(request)
            got = assess.assess(run, who, built, request, claim(), clock=lambda: INTAKE_NOW)
            asker = Asker({"claude-sonnet": proposed()})
            made = make(run, who, built, request, got, asker)
        assert made.plan is not None, text
        if scope is None:
            assert made.rejected[0] == (
                "router",
                "the requirements do not name the one file they change",
            ), text
            assert made.plan.origin.source == "model", text
        else:
            assert made.plan.origin.source == "direct" and asker.asked == [], text
            assert made.plan.nodes[0].write_scope == scope, text


def test_a_plan_of_more_nodes_than_the_run_has_dispatches_left_is_turned_down(
    tmp_path: Path,
) -> None:
    """The run's own questions took places: a plan that cannot be carried out never starts."""
    with bench(tmp_path, Sources(), policy="infra-inherit.yaml") as found:
        request = found.request(
            "execute-text.json", client=CLI, task={"text": "Tidy the deploy notes."}
        )
        built = found.context(request)
        run, who = found.run, found.identity(request)
        got = assess.assess(run, who, built, request, claim(), clock=lambda: INTAKE_NOW)
        fits = make(
            run, who, built, request, got, Asker({"claude-sonnet": proposed()}), places=lambda _: 3
        )
        short = make(
            run, who, built, request, got, Asker({"claude-sonnet": proposed()}), places=lambda _: 2
        )
    # Two nodes, and the assessment of the final diff after them.
    assert fits.plan is not None and len(fits.plan.nodes) == 2
    assert short.plan is None
    assert [blocker.code for blocker in short.blockers] == ["budget_exhausted"]
    assert any(
        "final diff one assessment; the run has 2 of the" in why for _, why in short.rejected
    )
    # Readers alone make no diff, but a planner is asked again after them (ADR 0025): two
    # nodes need three places. Their second plan is followed by no planner: two fit two.
    read = proposed({}, {"role": "investigator", "write_scope": [], "capabilities": ["read-repo"]})
    with bench(tmp_path / "read", Sources(), policy="infra-inherit.yaml") as found:
        request = found.request(
            "execute-text.json", client=CLI, task={"text": "Tidy the deploy notes."}
        )
        built = found.context(request)
        run, who = found.run, found.identity(request)
        got = assess.assess(run, who, built, request, claim(), clock=lambda: INTAKE_NOW)
        readers = make(
            run, who, built, request, got, Asker({"claude-sonnet": read}), places=lambda _: 3
        )
        crowded = make(
            run, who, built, request, got, Asker({"claude-sonnet": read}), places=lambda _: 2
        )
        assert readers.plan is not None and len(readers.plan.nodes) == 2, readers.rejected
        # Made after them, a plan with a writer needs its places and the assessment of its
        # final diff, and no planner after it: two nodes fit three.
        again = make(
            run,
            who,
            built,
            request,
            got,
            Asker({"claude-sonnet": proposed()}),
            places=lambda _: 3,
            investigation=readers.plan,
            reached=readers.assessment,
        )
        # One that changes nothing is not carried out: it needs no place at all.
        unchanged = make(
            run,
            who,
            built,
            request,
            got,
            Asker({"claude-sonnet": read}),
            places=lambda _: 0,
            investigation=readers.plan,
            reached=readers.assessment,
        )
        # Readers that ask for what their role is not given are no "unchanged" (ADR 0029).
        invented = proposed(
            {}, {"role": "investigator", "write_scope": [], "capabilities": ["invented"]}
        )
        turned: list[tuple[str, planning.Rejection]] = []
        refused = make(
            run,
            who,
            built,
            request,
            got,
            Asker({"claude-sonnet": invented}),
            places=lambda _: 0,
            investigation=readers.plan,
            reached=readers.assessment,
            turned_down=lambda model, why: turned.append((model, why)),
        )
    assert not refused.unchanged and refused.plan is None
    assert [(model, why.reason, why.at_fault) for model, why in turned] == [
        ("claude-sonnet", "capability_not_given", 1)
    ]
    assert crowded.plan is None
    assert [blocker.code for blocker in crowded.blockers] == ["budget_exhausted"]
    assert any("the planner after its readers one dispatch" in why for _, why in crowded.rejected)
    assert again.plan is not None, again.rejected
    assert unchanged.unchanged and unchanged.plan is None and unchanged.blockers == ()
    # A node named as one the investigation ran is renamed, and what depends on it follows.
    first = [node.id for node in readers.plan.nodes]
    renamed = {node.id: node.depends_on for node in again.plan.nodes}
    assert set(renamed) == {f"{one}-2" for one in first}
    assert renamed["change-2"] == ("look-2",)


def test_a_node_a_planner_names_as_the_planner_asked_again_is_renamed(tmp_path: Path) -> None:
    """``replan`` names the planner asked again (ADR 0025): a planner's node of that name is
    renamed, its dependents following it. A plan recorded before keeps its own."""
    with bench(tmp_path, Sources(), policy="infra-inherit.yaml") as found:
        request = found.request(
            "execute-text.json", client=CLI, task={"text": "Tidy the deploy notes."}
        )
        built = found.context(request)
        run, who = found.run, found.identity(request)
        got = assess.assess(run, who, built, request, claim(), clock=lambda: INTAKE_NOW)
        named = proposed({"id": "replan"}, {"depends_on": ["replan"]})
        made = make(run, who, built, request, got, Asker({"claude-sonnet": named}))
    assert made.plan is not None, made.rejected
    assert {node.id: node.depends_on for node in made.plan.nodes} == {
        "replan-2": (),
        "change": ("replan-2",),
    }


def test_no_review_the_router_adds_is_named_as_a_node_of_the_investigation() -> None:
    """The reviews a split plan owes are named apart from the investigation's nodes, the
    review of all the work and each part's (ADR 0025): a dispatch is named by its node."""
    split_ = PlanProposal.parse(
        {
            "contract_version": "1",
            "rationale": "Two parts.",
            "nodes": [
                {**PROPOSAL["nodes"][1], "id": "a", "depends_on": []},
                {**PROPOSAL["nodes"][1], "id": "b", "depends_on": ["a"]},
            ],
        }
    )
    plain = planning._with_review(split_, True)
    assert {"review", "review-a"} <= {node.id for node in plain.nodes}
    looked = frozenset({"review", "review-a", "review-2"})
    apart = planning._with_review(split_, True, looked)
    reviews = [node for node in apart.nodes if node.role == "reviewer"]
    assert len(reviews) == len([node for node in plain.nodes if node.role == "reviewer"])
    assert not {node.id for node in apart.nodes} & looked
    ids = {node.id for node in apart.nodes}
    assert all(set(node.depends_on) <= ids for node in apart.nodes)


def test_a_plan_made_after_an_investigation_is_never_below_the_risk_reached(
    tmp_path: Path,
) -> None:
    """The second plan is made from the request's assessment and the risk the run reached with
    its readers (ADR 0025): never lower, and never the direct path."""
    named = "Tidy the deploy notes in docs/deploy.md."
    with bench(
        tmp_path, Sources(), policy="infra-inherit.yaml", files={"docs/deploy.md": "# Deploy\n"}
    ) as found:
        request = found.request("execute-text.json", client=CLI, task={"text": named})
        built = found.context(request)
        run, who = found.run, found.identity(request)
        got = assess.assess(run, who, built, request, claim(), clock=lambda: INTAKE_NOW)
        higher = assess.assess(
            run, who, built, request, claim(risk="medium"), clock=lambda: INTAKE_NOW
        )
        first = make(run, who, built, request, got, Asker({"claude-sonnet": proposed()}))
        assert first.plan is not None and first.plan.origin.source == "direct"
        asked = Asker({"claude-sonnet": proposed()})
        again = make(run, who, built, request, got, asked, investigation=first.plan)
        raised = make(
            run,
            who,
            built,
            request,
            got,
            Asker({"claude-sonnet": proposed()}),
            investigation=first.plan,
            reached=higher,
        )
    # The same low request goes to a planner the second time.
    assert again.plan is not None and again.assessment is not None, again.rejected
    assert again.plan.origin.source == "model" and asked.asked
    assert again.assessment.effective.risk == "low"
    assert raised.plan is not None and raised.assessment is not None, raised.rejected
    assert raised.assessment.effective.risk == "medium"


def test_a_planner_s_review_of_one_step_is_taken_out_while_the_policy_demands_none(
    tmp_path: Path,
) -> None:
    """One step gets no review below ``review_from`` (ADR 0022), whoever proposed one."""
    with bench(tmp_path, Sources(), policy="infra-inherit.yaml") as found:
        request = found.request(
            "execute-text.json", client=CLI, task={"text": "Tidy the deploy notes."}
        )
        built = found.context(request)
        run, who = found.run, found.identity(request)
        got = assess.assess(run, who, built, request, claim(), clock=lambda: INTAKE_NOW)
        made = make(
            run, who, built, request, got, Asker({"claude-sonnet": proposed(extra=(CHECK,))})
        )
    assert made.plan is not None and made.assessment is not None
    assert made.assessment.effective.risk == "low"
    assert not made.policy.controls(RiskLevel.LOW)[0]  # type: ignore[union-attr]
    by_id = {node.id: node for node in made.plan.nodes}
    assert set(by_id) == {"look", "change"}


def test_a_plan_s_reviews_are_each_kept_a_maker_and_one_none_is_left_for_says_so(
    tmp_path: Path,
) -> None:
    def changed(run: RunConfiguration, sonnet: list[str], kimi: list[str]) -> RunConfiguration:
        document = run.snapshot.registry.model_dump(mode="json")
        for entry in document["models"]:
            if entry["id"] == "claude-sonnet":
                entry["capabilities"] = sonnet
            if entry["id"] == "kimi-coder":
                entry["capabilities"] = kimi
                entry["qualifications"].append({"role": "reviewer", "max_risk": "high", "tier": 1})
        models_ = ModelRegistry.parse(document)
        return replace(run, snapshot=replace(run.snapshot, registry=models_))

    def writer(node_id: str) -> dict[str, Any]:
        return {
            "id": node_id,
            "role": "integrator",
            "title": node_id,
            "instructions": "Merge.",
            "write_scope": [f"docs/{node_id}.md"],
        }

    def review(node_id: str, after: list[str], needs: list[str]) -> dict[str, Any]:
        return {
            "id": node_id,
            "role": "reviewer",
            "title": node_id,
            "instructions": "Check.",
            "depends_on": after,
            "capabilities": needs,
        }

    answer = json.dumps(
        {
            "contract_version": "1",
            "nodes": [
                writer("a"),
                writer("b"),
                review("check-a", ["a"], ["read-repo"]),
                review("check-b", ["b"], ["monitoring-read"]),
                review("check", ["a", "b"], []),
            ],
        }
    )

    made = {}
    with bench(tmp_path, Sources(), policy="infra-inherit.yaml") as found:
        request = found.request(
            "execute-text.json", client=CLI, task={"text": "Merge the two notes."}
        )
        found_ = found.context(request)
        # A third manufacturer's model may see the data here: it is public.
        seen = found_.eligibility.model_copy(
            update={
                "eligible_models": (*found_.eligibility.eligible_models, "kimi-coder"),
                "max_sensitivity": Sensitivity.PUBLIC,
            }
        )
        built = found_.model_copy(update={"eligibility": seen})
        who = found.identity(request)
        got = assess.assess(
            found.run, who, built, request, claim(risk="medium"), clock=lambda: INTAKE_NOW
        )
        kimi = ["edit-files", "read-repo"]
        for name, sonnet, kimi_ in (
            ("split", ["monitoring-read", "edit-files"], kimi),
            # Codex alone reads the repository then, and Codex is the one writer.
            ("none", ["monitoring-read", "edit-files"], ["edit-files"]),
            ("one", ["read-repo", "monitoring-read", "edit-files"], kimi),
        ):
            run = changed(found.run, sonnet, kimi_)
            made[name] = make(run, who, built, request, got, Asker({"claude-sonnet": answer}))
    # No one manufacturer does every review: each is kept its own, of none of the writers.
    split = made["split"]
    assert split.plan is not None and split.blockers == ()
    assert {node.id: node.routing.model for node in split.plan.nodes if node.routing} == {
        "a": "gpt-codex",
        "b": "gpt-codex",
        "check-a": "kimi-coder",
        "check-b": "claude-sonnet",
        "check": "claude-sonnet",
    }
    # The first review has no reviewer but Codex, the writers' maker: the reviews say so, and
    # the writers, which no reviewer of their work would be left for, cannot be routed.
    none = made["none"]
    assert none.plan is not None
    said = {blocker.code: blocker.message for blocker in none.blockers}
    assert set(said) == {"missing_independent_review", "no_eligible_model"}
    assert "no one manufacturer is left to do every review" in said["missing_independent_review"]
    one = made["one"]
    assert one.plan is not None and one.blockers == ()
    routed = {node.id: node.routing.model for node in one.plan.nodes if node.routing}
    assert routed == {
        "a": "gpt-codex",
        "b": "gpt-codex",
        "check-a": "claude-sonnet",
        "check-b": "claude-sonnet",
        "check": "claude-sonnet",
    }


def test_a_direct_plan_is_not_made_of_a_reference_or_of_a_name_that_is_not_exactly_one_file(
    tmp_path: Path,
) -> None:
    files = {
        ".notes": "a\n",
        "notes": "b\n",
        "README.md": "# R\n",
        "Readme.md": "# r\n",
        "docs/old.md": "# Old\n",
        "docs/new.md": "# New\n",
    }
    cases = (
        ("Correct the date in docs/new.md. Use docs/old.md as a reference.", None),
        ("Create a glossary using docs/old.md as a reference.", None),
        ("Fix the typo in readme.md.", None),
        ("Fix the typo in .notes.", (".notes",)),
        ("Fix the typo in notes.", ("notes",)),
        ("Add a glossary to docs/old.md.", ("docs/old.md",)),
    )
    for number, (text, scope) in enumerate(cases):
        with bench(
            tmp_path / str(number), Sources(), policy="infra-inherit.yaml", files=files
        ) as found:
            request = found.request("execute-text.json", client=CLI, task={"text": text})
            built = found.context(request)
            run, who = found.run, found.identity(request)
            got = assess.assess(run, who, built, request, claim(), clock=lambda: INTAKE_NOW)
            made = make(run, who, built, request, got, Asker({"claude-sonnet": proposed()}))
        assert made.plan is not None, text
        if scope is None:
            assert made.plan.origin.source == "model", text
        else:
            assert made.plan.origin.source == "direct", text
            assert made.plan.nodes[0].write_scope == scope, text


# --- a plan carried out for a caller ----------------------------------------------------------


def test_a_run_works_on_its_caller_s_manufacturer_and_is_reviewed_by_another() -> None:
    executed = plan(node("change", "implementer"), node("review", "reviewer", "change"))
    for client, writer, reviewer in (
        ("codex", "gpt-codex", "claude-sonnet"),
        ("claude-code", "claude-sonnet", "gpt-codex"),
    ):
        done, _, _ = run(executed, ended, risk=RiskLevel.MEDIUM, request=from_client(client))
        assert done.state == "completed", done.blockers
        assert models(done) == [
            ("change", writer, "succeeded"),
            ("review", reviewer, "succeeded"),
        ]
        change, review = done.attempts
        assert "caller_manufacturer" in change.routed.reasons
        assert "independent_reviewer" in review.routed.reasons


def test_a_caller_s_model_out_of_quota_leaves_the_rest_of_the_run_to_another_maker() -> None:
    def limited(attempt: Attempt) -> AgentRun:
        if attempt.run.model.registry_id == "gpt-codex":
            return ended(attempt, "failed", "rate_limited", retryable=True)
        return ended(attempt)

    done, _, _ = run(
        plan(node("first", "implementer"), node("then", "investigator", "first")),
        limited,
        request=from_client("codex"),
    )
    assert done.state == "completed", done.blockers
    # The failed attempt falls back to what the registry names for it; the next node goes to
    # the cheapest of the rest.
    assert models(done) == [
        ("first", "gpt-codex", "failed"),
        ("first", "kimi-coder", "succeeded"),
        ("then", "claude-haiku", "succeeded"),
    ]
    assert [a.routed.reasons[-1] for a in done.attempts] == [
        "caller_manufacturer",
        "caller_manufacturer_unavailable",
        "caller_manufacturer_unavailable",
    ]


def test_a_caller_s_model_busy_with_the_run_s_own_work_is_waited_for() -> None:
    one_at_a_time = registry(**{"gpt-codex": {"concurrency": 1}})
    looks = plan(node("look-a", "investigator"), node("look-b", "investigator"))
    done, runner, _ = run(looks, ended, request=from_client("codex"), models=one_at_a_time)
    assert done.state == "completed", done.blockers
    assert [[a.node for a in batch] for batch in runner.batches] == [["look-a"], ["look-b"]]
    assert {model for _, model, _ in models(done)} == {"gpt-codex"}
    # By cost alone neither waits: they go to the cheapest that is free.
    plain, runner, _ = run(looks, ended, models=one_at_a_time)
    assert [[a.node for a in batch] for batch in runner.batches] == [["look-a", "look-b"]]


def test_a_direct_plan_goes_to_the_caller_s_manufacturer(tmp_path: Path) -> None:
    text = "Tidy the deploy notes in docs/deploy.md."
    for client, model in (
        ("codex", "gpt-codex"),
        ("claude-code", "claude-sonnet"),
        ("cli", "claude-sonnet"),
    ):
        with bench(
            tmp_path / client,
            Sources(),
            policy="infra-inherit.yaml",
            files={"docs/deploy.md": "# Deploy\n"},
        ) as found:
            request = found.request(
                "execute-text.json",
                client={"name": client, "version": "1.0.0"},
                task={"text": text},
            )
            built = found.context(request)
            run_, who = found.run, found.identity(request)
            got = assess.assess(run_, who, built, request, claim(), clock=lambda: INTAKE_NOW)
            made = make(run_, who, built, request, got, Asker({}))
        assert made.plan is not None and made.plan.origin.source == "direct"
        (only,) = made.plan.nodes
        assert only.routing is not None and only.routing.model == model, only.routing


def test_a_planner_is_of_the_caller_s_manufacturer_and_so_is_its_plan_s_work(
    tmp_path: Path,
) -> None:
    text = "Tidy the deploy notes in docs/deploy.md."
    for client, planner, writer, reviewer in (
        ("codex", "gpt-codex", "gpt-codex", "claude-sonnet"),
        ("cli", "claude-sonnet", "claude-sonnet", "gpt-codex"),
    ):
        # The project reviews everything: the request is planned, and its change reviewed.
        with bench(tmp_path / client, Sources(), files={"docs/deploy.md": "# Deploy\n"}) as found:
            request = found.request(
                "execute-text.json",
                client={"name": client, "version": "1.0.0"},
                task={"text": text},
            )
            built = found.context(request)
            run_, who = planners(found.run), found.identity(request)
            got = assess.assess(run_, who, built, request, claim(), clock=lambda: INTAKE_NOW)
            asker = Asker({planner: proposed()})
            made = make(run_, who, built, request, got, asker)
        assert [model for model, _ in asker.asked] == [planner]
        assert made.plan is not None and made.blockers == ()
        routed = {node.id: node.routing.model for node in made.plan.nodes if node.routing}
        assert (routed["change"], routed["review"]) == (writer, reviewer)


#: Codex paid by use at kimi-coder's rates: one attempt of 20,000 tokens in and 4,000 out is
#: estimated at 0.022 USD.
PAID_CODEX = {
    "cost": {"kind": "metered", "input_usd_per_mtok": "0.6", "output_usd_per_mtok": "2.5"},
    "auth": {"mode": "api_key", "credential": "env:AGENT_ROUTER_TEST_KEY"},
}


def within(client: str, usd: str) -> TaskRequest:
    return from_client(client).model_copy(update={"budget": BudgetHint(max_cost_usd=Decimal(usd))})


def test_the_caller_s_models_are_preferred_only_where_the_budget_allows_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The plan is split: the router adds the review of the first part (ADR 0022).
    two = reviewed_plan(
        node("first", "implementer"),
        node("then", "implementer", "first"),
        node("review", "reviewer", "first", "then"),
    )
    paid = registry(**{"gpt-codex": PAID_CODEX, "kimi-coder": OPENAI_REVIEWS})
    for client, usd, writer, reviewer in (
        ("codex", "1.00", "gpt-codex", "claude-sonnet"),
        # On Codex the two writers (0.044 USD) would not fit in 0.03: every writer goes by
        # cost alone, and both reviews to Kimi, OpenAI's on its subscription, which fits.
        ("codex", "0.03", "claude-sonnet", "kimi-coder"),
        ("cli", "0.03", "claude-sonnet", "kimi-coder"),
    ):
        done, _, made = run(
            two, ended, risk=RiskLevel.MEDIUM, request=within(client, usd), models=paid
        )
        assert done.state == "completed", (client, usd, done.blockers)
        assert models(done) == [
            ("first", writer, "succeeded"),
            ("then", writer, "succeeded"),
            ("review-first", reviewer, "succeeded"),
            ("review", reviewer, "succeeded"),
        ], (client, usd)
    # Without a reviewer of OpenAI's that costs nothing, the reviews the split owes cost 0.044
    # USD on Codex, wherever the writers go: the run cannot afford them, and nothing starts.
    done, runner, _ = run(
        two,
        ended,
        risk=RiskLevel.MEDIUM,
        request=within("codex", "0.03"),
        models=registry(**{"gpt-codex": PAID_CODEX}),
    )
    assert done.state == "blocked" and codes(done) == ["budget_exhausted"], done.blockers
    assert runner.batches == []
    # One writer and no money at all: it is decided by cost alone from the start, on the
    # subscription, with nothing refused.
    alone = plan(node("change", "implementer"))
    done, _, made = run(
        alone,
        ended,
        request=from_client("codex"),
        models=paid,
        under=policy(max_cost_usd=Decimal(0)),
    )
    assert done.state == "completed", done.blockers
    assert models(done) == [("change", "claude-sonnet", "succeeded")]
    assert made.unsent == []
    assert "caller_manufacturer" not in done.attempts[0].routed.reasons
    # Not foreseen (as what changed since would not be): the budget refuses the caller's paid
    # model, and the step is decided again by cost alone.
    monkeypatch.setattr(Schedule, "afford", lambda self, terms: None)
    done, _, made = run(
        alone,
        ended,
        request=from_client("codex"),
        models=paid,
        under=policy(max_cost_usd=Decimal(0)),
    )
    assert done.state == "completed", done.blockers
    assert models(done) == [("change", "claude-sonnet", "succeeded")]
    assert [each.why for each in made.unsent] == ["budget: ceiling"]
    assert "caller_manufacturer" not in done.attempts[0].routed.reasons


def test_a_plan_the_caller_s_models_would_take_past_the_ceiling_is_routed_by_cost(
    tmp_path: Path,
) -> None:
    def writer(name: str, *after: str) -> dict[str, Any]:
        return {
            "id": name,
            "role": "implementer",
            "title": name.title(),
            "instructions": "Tidy them.",
            "depends_on": list(after),
            "write_scope": ["docs/deploy.md"],
            "capabilities": ["edit-files"],
        }

    look = {
        "id": "look",
        "role": "investigator",
        "title": "Look",
        "instructions": "Find them.",
        "capabilities": ["read-repo"],
    }
    proposal = json.dumps(
        {"contract_version": "1", "nodes": [writer("first"), writer("then", "first"), look]}
    )
    for client, usd, wrote, reviewed in (
        ("codex", "1.00", "gpt-codex", "claude-sonnet"),
        ("codex", "0.03", "claude-sonnet", "kimi-coder"),
    ):
        # The plan is split: the router adds a review of the first part and one of both.
        with bench(
            tmp_path / f"{client}-{usd}", Sources(), files={"docs/deploy.md": "# Deploy\n"}
        ) as found:
            request = found.request(
                "execute-text.json",
                client={"name": client, "version": "1.0.0"},
                task={"text": "Tidy the deploy notes."},
                budget={"max_cost_usd": usd},
            )
            built = found.context(request)
            document = found.run.snapshot.registry.model_dump(mode="json")
            for entry in document["models"]:
                if entry["id"] == "gpt-codex":
                    entry.update(PAID_CODEX)
                if entry["id"] == "kimi-coder":
                    entry.update(OPENAI_REVIEWS)
            run_ = replace(
                found.run,
                snapshot=replace(found.run.snapshot, registry=ModelRegistry.parse(document)),
            )
            who = found.identity(request)
            # The data may go to the models of the registry as changed.
            eligibility = run_.eligibility(built.eligibility.max_sensitivity, INTERACTIVE)
            built = built.model_copy(update={"eligibility": eligibility})
            got = assess.assess(run_, who, built, request, claim(), clock=lambda: INTAKE_NOW)
            made = make(run_, who, built, request, got, Asker({"claude-sonnet": proposal}))
        assert made.plan is not None, (client, usd, made.blockers, made.rejected)
        routed = {
            node.id: (node.role, node.routing.model) for node in made.plan.nodes if node.routing
        }
        # The investigation costs nothing on the caller's manufacturer: it stays there.
        assert routed == {
            "first": ("implementer", wrote),
            "then": ("implementer", wrote),
            "look": ("investigator", "kimi-coder"),
            "review-first": ("reviewer", reviewed),
            "review": ("reviewer", reviewed),
        }, (client, usd)
        (looked,) = (node for node in made.plan.nodes if node.id == "look")
        assert looked.routing is not None
        assert "caller_manufacturer" in looked.routing.reason, looked.routing.reason


def test_a_writer_leaves_the_one_reviewer_of_a_review_its_plan_asks_for() -> None:
    document = FALLBACK.registry.model_dump(mode="json")
    for entry in document["models"]:
        if entry["id"] == "claude-sonnet":
            entry["qualifications"] = [
                each for each in entry["qualifications"] if each["role"] != "reviewer"
            ]
    only_codex_reviews = ModelRegistry.parse(document)
    reviewed_ = plan(node("change", "implementer"), node("review", "reviewer", "change"))
    # At low risk the policy demands no review; the plan asks for one, and only Codex can
    # do it: the caller's writer is routed away from it, at planning and at dispatch.
    for client in ("codex", "cli"):
        done, _, _ = run(reviewed_, ended, request=from_client(client), models=only_codex_reviews)
        assert done.state == "completed", (client, done.blockers)
        assert models(done) == [
            ("change", "claude-sonnet", "succeeded"),
            ("review", "gpt-codex", "succeeded"),
        ], client
    proposal = PlanProposal(
        contract_version="1",
        nodes=(
            ProposedNode(
                id="change",
                role="implementer",
                title="Change",
                instructions="Tidy them.",
                write_scope=("docs/deploy.md",),
                capabilities=("edit-files",),
            ),
            ProposedNode(
                id="review",
                role="reviewer",
                title="Review",
                instructions=planning.REVIEW_INSTRUCTIONS,
                depends_on=("change",),
            ),
        ),
    )
    routes = planning._routes(
        proposal,
        DispatchTerms(policy=POLICY, registry=only_codex_reviews),
        FALLBACK.context,
        USE,
        RiskLevel.LOW,
        RUN_TOKENS,
        False,
        "openai",
    )
    assert {node_id: each.model for node_id, each in routes.items()} == {
        "change": "claude-sonnet",
        "review": "gpt-codex",
    }


def test_a_planner_the_asker_did_not_send_the_question_to_is_no_try(tmp_path: Path) -> None:
    with bench(tmp_path, Sources(), files={"docs/deploy.md": "# Deploy\n"}) as found:
        request = found.request(
            "execute-text.json",
            client={"name": "codex", "version": "1.0.0"},
            task={"text": "Tidy the deploy notes."},
        )
        built = found.context(request)
        run_, who = planners(found.run), found.identity(request)
        got = assess.assess(run_, who, built, request, claim(), clock=lambda: INTAKE_NOW)
        asker = Asker({"gpt-codex": classify.UNSENT, "claude-sonnet": proposed()})
        made = make(run_, who, built, request, got, asker, tries=1)
    # Not sent (it cannot be launched or held here): the next planner is asked as a first
    # choice, not as its fallback, and the one try is its.
    assert [model for model, _ in asker.asked] == ["gpt-codex", "claude-sonnet"]
    assert asker.replaced == [None, None]
    assert made.plan is not None and made.plan.origin.model == "claude-sonnet"
    assert ("gpt-codex", "not sent: it cannot be launched or held here") in made.rejected
    assert "caller_manufacturer" in asker.reasons[0]
    assert "caller_manufacturer_unavailable" in asker.reasons[1]
    # A planner the run saw run out is not asked.
    with bench(tmp_path / "seen", Sources(), files={"docs/deploy.md": "# Deploy\n"}) as found:
        request = found.request(
            "execute-text.json",
            client={"name": "codex", "version": "1.0.0"},
            task={"text": "Tidy the deploy notes."},
        )
        built = found.context(request)
        run_, who = planners(found.run), found.identity(request)
        got = assess.assess(run_, who, built, request, claim(), clock=lambda: INTAKE_NOW)
        asker = Asker({"claude-sonnet": proposed()})
        made = make(
            run_,
            who,
            built,
            request,
            got,
            asker,
            seen=lambda _: Signals(exhausted=frozenset({"gpt-codex"})),
        )
    assert [model for model, _ in asker.asked] == ["claude-sonnet"]
    assert made.plan is not None
    # Nor are its nodes routed to it: the investigator goes to the cheapest of the rest.
    routed = {node.id: node.routing.model for node in made.plan.nodes if node.routing}
    assert routed["look"] == "claude-haiku"


def _qualification(model: str, role: str) -> dict[str, Any]:
    entry = FALLBACK.registry.get(model)
    assert entry is not None
    found = next(each for each in entry.qualifications if each.role == role)
    return found.model_dump(mode="json")


def test_a_plan_with_no_review_keeps_the_caller_s_models_where_the_rest_still_fits() -> None:
    # One step and a reader, at low risk: no review. On Codex the change and the look (0.044
    # USD) would not fit in 0.03: the change, first in the plan, stays the caller's, and the
    # look goes by cost alone. Two writers would be a split plan, reviewed (ADR 0022).
    chain = plan(node("change", "implementer"), node("look", "investigator", "change"))
    paid = registry(**{"gpt-codex": PAID_CODEX})
    for client, usd, change, look in (
        ("codex", "1.00", "gpt-codex", "gpt-codex"),
        ("codex", "0.03", "gpt-codex", "claude-haiku"),
        ("cli", "0.03", "claude-sonnet", "claude-haiku"),
    ):
        done, _, made = run(chain, ended, request=within(client, usd), models=paid)
        assert done.state == "completed", (client, usd, done.blockers)
        assert models(done) == [
            ("change", change, "succeeded"),
            ("look", look, "succeeded"),
        ], (client, usd)
        assert made.unsent == [], (client, usd)
    first, looked = done.attempts
    assert not {"caller_manufacturer", "caller_manufacturer_unavailable"} & set(
        first.routed.reasons
    )
    done, _, _ = run(chain, ended, request=within("codex", "0.03"), models=paid)
    first, looked = done.attempts
    assert first.routed.reasons[-1] == "caller_manufacturer"
    assert not {"caller_manufacturer", "caller_manufacturer_unavailable"} & set(
        looked.routed.reasons
    )


def test_a_ceiling_lowered_after_admission_is_the_one_the_caller_s_models_must_fit() -> None:
    # A paid Haiku is Anthropic's only reviewer; Sonnet still writes on the subscription.
    document = FALLBACK.registry.model_dump(mode="json")
    for entry in document["models"]:
        if entry["id"] == "claude-sonnet":
            entry["qualifications"] = [
                each for each in entry["qualifications"] if each["role"] != "reviewer"
            ]
        if entry["id"] == "claude-haiku":
            entry.update(PAID_CODEX)
            entry["qualifications"].append(_qualification("claude-sonnet", "reviewer"))
    paid_review = ModelRegistry.parse(document)
    reviewed_ = plan(node("change", "implementer"), node("review", "reviewer", "change"))
    lowered = DispatchTerms(policy=policy(max_cost_usd=Decimal(0)), registry=paid_review)
    # Admitted with a dollar, then the operator's ceiling is 0: on Codex the change would
    # leave the review to the paid Haiku. Both free, the other way round, from the start.
    for client in ("codex", "cli"):
        done, _, made = run(
            reviewed_,
            ended,
            risk=RiskLevel.MEDIUM,
            request=within(client, "1.00"),
            models=paid_review,
            terms=lambda: lowered,
        )
        assert done.state == "completed", (client, done.blockers)
        assert models(done) == [
            ("change", "claude-sonnet", "succeeded"),
            ("review", "gpt-codex", "succeeded"),
        ], client
        assert made.unsent == [], client


def test_review_reserves_are_replaced_together_whatever_their_order() -> None:
    # The first review's reserve is raised and the second's lowered: one after the other, the
    # first would not fit beside the second's old amount; together they do.
    executed = plan(
        node("change", "implementer"),
        node("first", "reviewer", "change"),
        node("second", "reviewer", "change"),
    )
    found = accepted(executed, risk=RiskLevel.MEDIUM, request=within("cli", "0.03"))
    budgets = Budgets(MemoryUsageStore())
    budgets.open(found.identity, found.request, found.run.policy, found.run.snapshot.registry, NOW)
    terms, run_id = found.run.terms, found.identity.run_id
    version = terms.policy.version
    old = {"first": Decimal(0), "second": Decimal("0.012")}
    budgets.keep_all(run_id, old, NOW, policy=terms.policy)
    kept = {node_id: (usd, version) for node_id, usd in old.items()}
    blocked: list[object] = []

    class Wanting:
        identity = found.identity

        def reserves(self, _: DispatchTerms) -> dict[str, Decimal]:
            return {"first": Decimal("0.024"), "second": Decimal(0)}

        def block(self, blocker: object) -> None:
            blocked.append(blocker)

        def blocked_by(self, refusal: object) -> None:
            blocked.append(refusal)

    schedule_module._keep(Wanting(), budgets, terms, kept, lambda: NOW)  # type: ignore[arg-type]
    assert blocked == []
    reserves = {each.node: each.usd for each in budgets.account(run_id).reserves}
    assert reserves == {"first": Decimal("0.024"), "second": Decimal(0)}
    assert kept == {node_id: (usd, version) for node_id, usd in reserves.items()}


def test_past_a_ceiling_lowered_below_what_was_charged_what_costs_nothing_still_fits() -> None:
    # Only a paid Haiku investigates. Its look is charged; then the operator's ceiling is 0.
    # The change and the review cost nothing on the subscriptions: Codex keeps its own
    # writer, with its reason, and the review is Anthropic's; nothing is refused.
    document = FALLBACK.registry.model_dump(mode="json")
    for entry in document["models"]:
        if entry["id"] in ("kimi-coder", "gpt-codex"):
            entry["qualifications"] = [
                each for each in entry["qualifications"] if each["role"] != "investigator"
            ]
        if entry["id"] == "claude-haiku":
            entry.update(PAID_CODEX)
    paid_look = ModelRegistry.parse(document)
    executed = plan(
        node("look", "investigator"),
        node("change", "implementer", "look"),
        node("review", "reviewer", "change"),
    )
    normal = DispatchTerms(policy=POLICY, registry=paid_look)
    lowered = DispatchTerms(policy=policy(max_cost_usd=Decimal(0)), registry=paid_look)
    for risk in (RiskLevel.LOW, RiskLevel.MEDIUM):
        for client, change, review in (
            ("codex", "gpt-codex", "claude-sonnet"),
            ("cli", "claude-sonnet", "gpt-codex"),
        ):
            looked: list[str] = []

            def dispatch(attempt: Attempt, looked: list[str] = looked) -> AgentRun:
                looked.append(attempt.run.node)
                return ended(attempt)

            def terms(looked: list[str] = looked) -> DispatchTerms:
                return lowered if looked else normal

            done, _, made = run(
                executed,
                dispatch,
                risk=risk,
                request=within(client, "1.00"),
                models=paid_look,
                terms=terms,
            )
            assert done.state == "completed", (risk, client, done.blockers)
            assert models(done) == [
                ("look", "claude-haiku", "succeeded"),
                ("change", change, "succeeded"),
                ("review", review, "succeeded"),
            ], (risk, client)
            assert made.unsent == []
            reasons = done.attempts[1].routed.reasons
            assert ("caller_manufacturer" in reasons) is (client == "codex"), (risk, client)


def test_a_writer_after_a_review_is_not_counted_among_the_work_it_reviews() -> None:
    document = FALLBACK.registry.model_dump(mode="json")
    for entry in document["models"]:
        if entry["id"] == "claude-sonnet":
            entry["qualifications"] = [
                each for each in entry["qualifications"] if each["role"] != "reviewer"
            ]
    only_codex_reviews = ModelRegistry.parse(document)
    # Only Codex reviews and integrates; the merge comes after the review and adds nothing
    # it reads. The change leaves the review its one reviewer, at dispatch and at planning.
    steps = (
        node("change", "implementer"),
        node("review", "reviewer", "change"),
        node("merge", "integrator", "review"),
    )
    chain = plan(*steps)
    # The plan is split, and owes a review of both, by neither Anthropic nor OpenAI: none.
    done, runner, _ = run(chain, ended, request=from_client("cli"), models=only_codex_reviews)
    assert done.state == "blocked" and codes(done) == ["missing_independent_review"]
    assert runner.batches == []
    # Kimi reviews too: the router's review of both is Kimi's, and the merge is still Codex's,
    # the maker of the review before it.
    kimi = only_codex_reviews.model_dump(mode="json")
    for entry in kimi["models"]:
        if entry["id"] == "kimi-coder":
            entry["qualifications"].append(_qualification("gpt-codex", "reviewer"))
    also_kimi = ModelRegistry.parse(kimi)
    whole = reviewed_plan(*steps)
    done, _, _ = run(whole, ended, request=from_client("cli"), models=also_kimi)
    assert done.state == "completed", done.blockers
    assert models(done) == [
        ("change", "claude-sonnet", "succeeded"),
        ("review", "gpt-codex", "succeeded"),
        ("merge", "gpt-codex", "succeeded"),
        ("review-2", "kimi-coder", "succeeded"),
    ]
    proposal = PlanProposal(
        contract_version="1",
        nodes=(
            ProposedNode(
                id="change",
                role="implementer",
                title="Change",
                instructions="Tidy them.",
                write_scope=("docs/deploy.md",),
                capabilities=("edit-files",),
            ),
            ProposedNode(
                id="review",
                role="reviewer",
                title="Review",
                instructions=planning.REVIEW_INSTRUCTIONS,
                depends_on=("change",),
            ),
            ProposedNode(
                id="merge",
                role="integrator",
                title="Merge",
                instructions="Merge them.",
                depends_on=("review",),
                write_scope=("docs/deploy.md",),
                capabilities=("edit-files",),
            ),
        ),
    )
    routes = planning._routes(
        planning._with_review(proposal, False),
        DispatchTerms(policy=POLICY, registry=also_kimi),
        FALLBACK.context,
        USE,
        RiskLevel.LOW,
        RUN_TOKENS,
        False,
        None,
    )
    assert {node_id: each.model for node_id, each in routes.items()} == {
        "change": "claude-sonnet",
        "review": "gpt-codex",
        "merge": "gpt-codex",
        "review-2": "kimi-coder",
    }


def test_two_reviews_with_a_writer_between_them_are_each_kept_their_own_maker() -> None:
    # Only Codex reads monitoring, so only Codex does the first review; only Codex integrates,
    # after it. Kimi reviews too. The first review reads the change, the second the change
    # and the merge: Codex is kept for the first, Kimi for the second, and the merge, which
    # the first never reads, is Codex's. One maker for both reviews would leave no route.
    capabilities = FALLBACK.registry.get("gpt-codex").capabilities  # type: ignore[union-attr]
    models_ = registry(
        **{
            "gpt-codex": {"capabilities": sorted({*capabilities, "monitoring-read"})},
            "kimi-coder": {"qualify": {"role": "reviewer", "max_risk": "high", "tier": 1}},
        }
    )
    expected_ = {
        "change": "claude-sonnet",
        "review-a": "gpt-codex",
        "merge": "gpt-codex",
        "review-b": "kimi-coder",
    }
    chain = (
        node("change", "implementer"),
        node("review-a", "reviewer", "change", capabilities=("monitoring-read",)),
        node("merge", "integrator", "review-a"),
        node("review-b", "reviewer", "merge"),
    )
    for risk in (RiskLevel.LOW, RiskLevel.MEDIUM):
        for client in ("codex", "cli"):
            done, _, _ = run(
                plan(*chain), ended, request=from_client(client), models=models_, risk=risk
            )
            assert done.state == "completed", (risk, client, done.blockers)
            assert {each[0]: each[1] for each in models(done)} == expected_, (risk, client)
            routes = planning._routes(
                PlanProposal(contract_version="1", nodes=chain),
                DispatchTerms(policy=POLICY, registry=models_),
                FALLBACK.context,
                USE,
                risk,
                RUN_TOKENS,
                True,
                caller(from_client(client)),
            )
            assert {node_id: each.model for node_id, each in routes.items()} == expected_


#: Kimi made an investigator of OpenAI's on the Codex subscription: free, as Haiku is.
OPENAI_LOOKS = {
    "manufacturer": "openai",
    "provider": "openai",
    "runtime_adapter": "codex",
    "auth": {"mode": "native_subscription", "credential": "native:alice-codex"},
    "account": "alice-codex",
    "max_sensitivity": "confidential",
    "use_modes": next(
        entry["use_modes"]
        for entry in FALLBACK.registry.model_dump(mode="json")["models"]
        if entry["id"] == "gpt-codex"
    ),
    "cost": {"kind": "subscription"},
    "qualifications": [_qualification("gpt-codex", "investigator")],
}


#: Kimi also a reviewer of OpenAI's on the Codex subscription: the reviews of a split cost nothing.
OPENAI_REVIEWS = {
    **OPENAI_LOOKS,
    "qualifications": [
        _qualification("gpt-codex", "investigator"),
        _qualification("gpt-codex", "reviewer"),
    ],
}


def test_a_step_whose_preference_costs_nothing_keeps_it_when_others_cannot() -> None:
    four = reviewed_plan(
        node("first", "implementer"),
        node("then", "implementer", "first"),
        node("review", "reviewer", "first", "then"),
        node("look", "investigator"),
    )
    paid = registry(**{"gpt-codex": PAID_CODEX, "kimi-coder": OPENAI_REVIEWS})
    # The writers go by cost alone to fit 0.03, and the reviews the split owes to Kimi; the
    # investigation costs nothing on either manufacturer, and stays the caller's.
    done, _, made = run(
        four, ended, risk=RiskLevel.MEDIUM, request=within("codex", "0.03"), models=paid
    )
    assert done.state == "completed", done.blockers
    assert sorted(models(done)) == [
        ("first", "claude-sonnet", "succeeded"),
        ("look", "kimi-coder", "succeeded"),
        ("review", "kimi-coder", "succeeded"),
        ("review-first", "kimi-coder", "succeeded"),
        ("then", "claude-sonnet", "succeeded"),
    ]
    look = next(each for each in done.attempts if each.node == "look")
    assert look.routed.reasons[-1] == "caller_manufacturer"
    assert made.unsent == []


def _metered(run: RunConfiguration, **prices: tuple[str, str]) -> ModelRegistry:
    """Each named model a planner paid by use at (in, out) USD a million tokens."""
    document = run.snapshot.registry.model_dump(mode="json")
    for entry in document["models"]:
        if entry["id"] not in prices:
            continue
        if not any(each["role"] == "planner" for each in entry["qualifications"]):
            entry["qualifications"].append({"role": "planner", "max_risk": "high", "tier": 1})
        entry["auth"] = {"mode": "api_key", "credential": "env:AGENT_ROUTER_TEST_KEY"}
        into, out = prices[entry["id"]]
        entry["cost"] = {"kind": "metered", "input_usd_per_mtok": into, "output_usd_per_mtok": out}
    return ModelRegistry.parse(document)


def test_the_planner_after_one_not_sent_is_routed_on_the_run_as_it_is_now(
    tmp_path: Path,
) -> None:
    with bench(tmp_path, Sources(), files={"docs/deploy.md": "# Deploy\n"}) as found:
        request = found.request(
            "execute-text.json",
            client=CLI,
            task={"text": "Tidy the deploy notes."},
            budget={"max_cost_usd": "1.00"},
        )
        built = found.context(request)
        base, who = found.run, found.identity(request)
        # At the run's prices gpt-codex is the cheaper of the two paid planners; at the
        # operator's of the moment, claude-haiku.
        run_ = replace(
            base,
            snapshot=replace(
                base.snapshot,
                registry=_metered(
                    base, **{"gpt-codex": ("0.5", "2.0"), "claude-haiku": ("0.6", "2.5")}
                ),
            ),
        )
        today = replace(
            run_,
            today=replace(
                base.snapshot,
                registry=_metered(
                    base, **{"gpt-codex": ("3", "15"), "claude-haiku": ("0.6", "2.5")}
                ),
            ),
        )
        got = assess.assess(run_, who, built, request, claim(), clock=lambda: INTAKE_NOW)
        asker = Asker({"claude-sonnet": classify.UNSENT, "claude-haiku": proposed()})
        made = make(run_, who, built, request, got, asker, tries=1, refresh=lambda: today)
    assert [model for model, _ in asker.asked] == ["claude-sonnet", "claude-haiku"]
    assert asker.replaced == [None, None]
    assert made.plan is not None and made.plan.origin.model == "claude-haiku"
    assert asker.reasons[1][0] == "cheapest_qualified"


def test_the_planner_and_the_plan_spend_only_what_the_run_has_left(tmp_path: Path) -> None:
    with bench(tmp_path, Sources(), files={"docs/deploy.md": "# Deploy\n"}) as found:
        request = found.request(
            "execute-text.json",
            client={"name": "codex", "version": "1.0.0"},
            task={"text": "Tidy the deploy notes."},
            budget={"max_cost_usd": "1.00"},
        )
        built = found.context(request)
        base, who = found.run, found.identity(request)
        # Codex, the caller's, plans and writes paid by use; Sonnet on the subscription.
        run_ = replace(
            base,
            snapshot=replace(base.snapshot, registry=_metered(base, **{"gpt-codex": ("3", "15")})),
        )
        got = assess.assess(run_, who, built, request, claim(), clock=lambda: INTAKE_NOW)
        made = {}
        for name, purse in (
            ("spare", (Decimal("1"), Decimal("0"))),
            # All that is left is what the work needs: the planner's question takes none of it.
            ("needed", (Decimal("1"), Decimal("1"))),
            # 0.12 USD left, what the plan costs at its cheapest: the plan's routes fit in it,
            # not in the request's dollar.
            ("short", (Decimal("0.12"), Decimal("0"))),
        ):
            asker = Asker({"gpt-codex": proposed(), "claude-sonnet": proposed()})
            planned = make(run_, who, built, request, got, asker, purse=lambda _, held=purse: held)
            assert planned.plan is not None, (name, planned.blockers)
            routed = {node.id: node.routing.model for node in planned.plan.nodes if node.routing}
            made[name] = (asker.asked[0][0], routed)
    preferred = {"look": "gpt-codex", "change": "gpt-codex", "review": "claude-sonnet"}
    assert made["spare"] == ("gpt-codex", preferred)
    assert made["needed"] == ("claude-sonnet", preferred)
    # The change keeps the caller's model; the look, which no longer fits beside it, is free.
    assert made["short"] == ("gpt-codex", {**preferred, "look": "claude-haiku"})


def test_planners_all_passed_over_for_want_of_money_block_on_the_budget(tmp_path: Path) -> None:
    with bench(tmp_path, Sources(), files={"docs/deploy.md": "# Deploy\n"}) as found:
        request = found.request(
            "execute-text.json",
            client={"name": "codex", "version": "1.0.0"},
            task={"text": "Tidy the deploy notes."},
        )
        built = found.context(request)
        run_, who = planners(found.run), found.identity(request)
        got = assess.assess(run_, who, built, request, claim(), clock=lambda: INTAKE_NOW)
        short = Blocker(code="budget_exhausted", message="budget (ceiling): needed 0.02 USD")
        priced = classify.Unsent(short)
        asker = Asker({"gpt-codex": priced, "claude-sonnet": priced})
        made = make(run_, who, built, request, got, asker)
        # One not sent for another reason is passed over as before, and not called money.
        other = Asker({"gpt-codex": classify.UNSENT, "claude-sonnet": classify.UNSENT})
        unlaunched = make(run_, who, built, request, got, other)
    # Each is passed over, and the next tried: the budget, not the models, is why none ran.
    assert [model for model, _ in asker.asked] == ["gpt-codex", "claude-sonnet"]
    assert made.plan is None and made.blockers == (short,)
    assert ("gpt-codex", "not sent: the budget has no money for it") in made.rejected
    assert unlaunched.plan is None
    assert [blocker.code for blocker in unlaunched.blockers] == ["no_eligible_model"]


def test_a_plan_question_the_run_may_not_send_at_all_blocks_with_its_reason(
    tmp_path: Path,
) -> None:
    with bench(tmp_path, Sources(), files={"docs/deploy.md": "# Deploy\n"}) as found:
        request = found.request(
            "execute-text.json",
            client={"name": "codex", "version": "1.0.0"},
            task={"text": "Tidy the deploy notes."},
        )
        built = found.context(request)
        run_, who = planners(found.run), found.identity(request)
        got = assess.assess(run_, who, built, request, claim(), clock=lambda: INTAKE_NOW)
        out = Blocker(code="budget_exhausted", message="the run has no dispatch left")
        asker = Asker({"gpt-codex": classify.Declined(out), "claude-sonnet": proposed()})
        made = make(run_, who, built, request, got, asker)
    # Another planner would be refused alike: none is asked.
    assert [model for model, _ in asker.asked] == ["gpt-codex"]
    assert made.plan is None and made.blockers == (out,)


def test_a_planner_whose_question_and_tools_together_are_more_than_it_may_read_is_not_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Routing passes over a model whose tools alone are more than it may read; the question
    is known only once its planner is. The two are held to the planner's input together before
    it is asked (ADR 0029): one they do not fit is passed over, and not asked."""
    with bench(tmp_path, Sources(), policy="infra-inherit.yaml") as found:
        request = found.request(
            "execute-text.json", client=CLI, task={"text": "Tidy the deploy notes."}
        )
        built = found.context(request)
        run, who = found.run, found.identity(request)
        got = assess.assess(
            run, who, built, request, claim(risk="medium"), clock=lambda: INTAKE_NOW
        )
        asked = Asker({"claude-sonnet": json.dumps(GIVEN)})
        assert make(run, who, built, request, got, asked).plan is not None
        # Its tools alone fit what it may read, as routing counts them; with the question
        # they do not.
        monkeypatch.setattr(
            planning,
            "tools_handed",
            lambda terms, entry, role: 10**6 if entry.id == "claude-sonnet" else 0,
        )
        passed = Asker({"claude-sonnet": json.dumps(GIVEN)})
        made = make(run, who, built, request, got, passed)
    assert [model for model, _ in asked.asked] == ["claude-sonnet"]
    assert passed.asked == [] and made.plan is None
    assert ("claude-sonnet", "the question is more than it can be held to read") in made.rejected
