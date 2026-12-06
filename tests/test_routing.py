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
from agent_router.contracts.identity import Lineage, RunIdentity
from agent_router.contracts.plan import ExecutionPlan, PlanLimits, PlanProposal, ProposedNode
from agent_router.contracts.project import ContextConfig, EffectivePolicy, RiskFloorRule
from agent_router.contracts.registry import ModelRegistry
from agent_router.contracts.result import Blocker
from agent_router.contracts.run import AgentRun, ModelBinding, NormalizedError, Usage
from agent_router.contracts.task import BudgetHint, ClientInfo, TaskRequest
from agent_router.evaluation import prompts
from agent_router.intake import assess, classify
from agent_router.ledger import executor as executing
from agent_router.routing import planning, schedule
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
    executed = plan(node("one", "implementer"), node("two", "implementer"))
    done, runner, _ = run(executed, ended)
    assert done.state == "completed"
    assert [[a.node for a in batch] for batch in runner.batches] == [["one", "two"]]
    meeting = plan(
        node("one", "implementer", write_scope=("docs/shared.md",)),
        node("two", "implementer", write_scope=("docs/shared.md", "docs/two.md")),
    )
    done, runner, _ = run(meeting, ended)
    assert done.state == "completed"
    assert [[a.node for a in batch] for batch in runner.batches] == [["one"], ["two"]]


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


def test_writers_are_routed_so_that_a_review_of_all_their_work_is_left() -> None:
    executed = plan(
        node("change", "implementer"),
        node("join", "integrator", "change"),
        node("review", "reviewer", "join"),
    )
    done, _, _ = run(executed, ended, risk=RiskLevel.MEDIUM)
    assert done.state == "completed"
    assert models(done) == [
        ("change", "gpt-codex", "succeeded"),
        ("join", "gpt-codex", "succeeded"),
        ("review", "claude-sonnet", "succeeded"),
    ]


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
        plan(node("first", "implementer"), node("then", "implementer", "first")), limited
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
    # Two places for three nodes and a review: the writer does not start.
    three = plan(
        node("look", "investigator"),
        node("change", "implementer", "look"),
        node("review", "reviewer", "change"),
    )
    short, _, _ = run(three, ended, risk=RiskLevel.MEDIUM, under=policy(max_agent_runs=2))
    assert short.state == "blocked" and codes(short) == ["budget_exhausted"]
    assert [one.node for one in short.agent_runs] == ["look"]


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
    assert "no dispatch left for the review" in short.blockers[0].message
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
    late, _, made = run(
        halves, ended, reassess=lambda end: RiskLevel.HIGH if end.node == "two" else None
    )
    assert made.risk == RiskLevel.HIGH
    assert late.state == "blocked" and codes(late) == ["missing_independent_review"]
    assert "two" in [one.node for one in late.agent_runs]
    assert "check-two" not in [one.node for one in late.agent_runs]
    # With a review of both, by a maker that wrote neither, it completes.
    whole = plan(
        node("one", "implementer"),
        node("two", "implementer", "one"),
        node("check", "reviewer", "one", "two"),
    )
    done, _, _ = run(whole, ended, risk=RiskLevel.MEDIUM)
    assert done.state == "completed"
    makers = {one.node: one.model.manufacturer for one in done.agent_runs}
    assert makers["check"] not in {makers["one"], makers["two"]}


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
    assert beyond.plan is None and "['deploy']" in beyond.rejected[0][1]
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
    assert alone.rejected == (("claude-sonnet", "no plan in the contract"),)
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


def test_a_review_of_a_writer_is_asked_in_full_also_before_the_policy_demands_it(
    tmp_path: Path,
) -> None:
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
    by_id = {node.id: node for node in made.plan.nodes}
    assert set(by_id) == {"look", "change", "check"}
    assert by_id["check"].instructions.startswith(planning.REVIEW_INSTRUCTIONS)
    assert by_id["check"].instructions.endswith("Do check.")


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
        plan(node("first", "implementer"), node("then", "implementer", "first")),
        limited,
        request=from_client("codex"),
    )
    assert done.state == "completed", done.blockers
    # The failed attempt falls back to what the registry names for it; the next node goes to
    # the cheapest of the rest.
    assert models(done) == [
        ("first", "gpt-codex", "failed"),
        ("first", "kimi-coder", "succeeded"),
        ("then", "claude-sonnet", "succeeded"),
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
    two = plan(
        node("first", "implementer"),
        node("then", "implementer", "first"),
        node("review", "reviewer", "first", "then"),
    )
    paid = registry(**{"gpt-codex": PAID_CODEX})
    for client, usd, writer, reviewer in (
        ("codex", "1.00", "gpt-codex", "claude-sonnet"),
        # On Codex the two writers (0.044 USD) would not fit in 0.03: every writer goes by
        # cost alone, and the review the policy demands to Codex (0.022 USD), which fits.
        ("codex", "0.03", "claude-sonnet", "gpt-codex"),
        ("cli", "0.03", "claude-sonnet", "gpt-codex"),
    ):
        done, _, made = run(
            two, ended, risk=RiskLevel.MEDIUM, request=within(client, usd), models=paid
        )
        assert done.state == "completed", (client, usd, done.blockers)
        assert models(done) == [
            ("first", writer, "succeeded"),
            ("then", writer, "succeeded"),
            ("review", reviewer, "succeeded"),
        ], (client, usd)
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
        ("codex", "0.03", "claude-sonnet", "gpt-codex"),
    ):
        # The project reviews everything: the router adds the review the policy demands.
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
                    entry.update(OPENAI_LOOKS)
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
    # Only Codex integrates. On Codex the change and the merge (0.044 USD) would not fit in
    # 0.03: the change goes by cost alone, and the merge, which costs the same either way,
    # stays the caller's.
    chain = plan(node("change", "implementer"), node("merge", "integrator", "change"))
    paid = registry(**{"gpt-codex": PAID_CODEX})
    for client, usd, change in (
        ("codex", "1.00", "gpt-codex"),
        ("codex", "0.03", "claude-sonnet"),
        ("cli", "0.03", "claude-sonnet"),
    ):
        done, _, made = run(chain, ended, request=within(client, usd), models=paid)
        assert done.state == "completed", (client, usd, done.blockers)
        assert models(done) == [
            ("change", change, "succeeded"),
            ("merge", "gpt-codex", "succeeded"),
        ], (client, usd)
        assert made.unsent == [], (client, usd)
    first, merge = done.attempts
    assert not {"caller_manufacturer", "caller_manufacturer_unavailable"} & set(
        first.routed.reasons
    )
    done, _, _ = run(chain, ended, request=within("codex", "0.03"), models=paid)
    first, merge = done.attempts
    assert "caller_manufacturer" not in first.routed.reasons
    assert merge.routed.reasons[-1] == "caller_manufacturer"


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
    chain = plan(
        node("change", "implementer"),
        node("review", "reviewer", "change"),
        node("merge", "integrator", "review"),
    )
    for client in ("codex", "cli"):
        done, _, _ = run(chain, ended, request=from_client(client), models=only_codex_reviews)
        assert done.state == "completed", (client, done.blockers)
        assert models(done) == [
            ("change", "claude-sonnet", "succeeded"),
            ("review", "gpt-codex", "succeeded"),
            ("merge", "gpt-codex", "succeeded"),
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
        "merge": "gpt-codex",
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


def test_a_step_whose_preference_costs_nothing_keeps_it_when_others_cannot() -> None:
    four = plan(
        node("first", "implementer"),
        node("then", "implementer", "first"),
        node("review", "reviewer", "first", "then"),
        node("look", "investigator"),
    )
    paid = registry(**{"gpt-codex": PAID_CODEX, "kimi-coder": OPENAI_LOOKS})
    # The writers go by cost alone to fit 0.03; the investigation costs nothing on either
    # manufacturer, and stays the caller's.
    done, _, made = run(
        four, ended, risk=RiskLevel.MEDIUM, request=within("codex", "0.03"), models=paid
    )
    assert done.state == "completed", done.blockers
    assert sorted(models(done)) == [
        ("first", "claude-sonnet", "succeeded"),
        ("look", "kimi-coder", "succeeded"),
        ("review", "gpt-codex", "succeeded"),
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
