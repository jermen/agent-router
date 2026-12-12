"""Budgets as the rest of the router calls them: one method per step of a run.

Each method is one transaction of the store: the account changes and its event
is recorded, or neither. A refusal is recorded and then raised. Every method
takes the moment it happens, as the ledger's do. A record of a run is never
dated before the run's last one: when the clock has gone back, the record is
written at the time of the one before it, so a run's history reads in one
order whether it is read by sequence or by time.

The order of a dispatch's steps is the order of the ledger's own: ``reserve``
with its authorization, ``launch`` when the ledger records the dispatch as
running and before the runtime is started, ``settle`` with its terminal
record. A step that is repeated after a crash changes nothing.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Literal

from ..contracts.base import Cost, RiskLevel, utc
from ..contracts.dispatch import DispatchTerms
from ..contracts.identity import Principal, RunIdentity
from ..contracts.project import EffectivePolicy
from ..contracts.registry import ModelRegistry
from ..contracts.result import RejectionReason, TaskResult
from ..contracts.run import AgentRun
from ..contracts.task import ClientInfo, TaskRequest
from ..contracts.telemetry import (
    ClientOverhead,
    DispatchKind,
    DispatchRefused,
    Pins,
    QuotaObservation,
    RoutingReason,
    RunAccepted,
    UsageEvent,
    release,
)
from . import account as rules
from .account import Account, BudgetError, BudgetRefused, Hold, NoAccount
from .store import Outcome, Scope, UsageStore

#: A step of an account at a moment: the account after it, and what to record.
#: One event, several, or none when the step changed nothing.
Rule = Callable[[Account, datetime], tuple[Account, object | None | Sequence[object]]]


@dataclass(frozen=True)
class Reservation:
    """The place a dispatch has, and whether it was given by this call.

    * ``new``: given now. The dispatch may be launched.
    * ``replay``: given before, under these very terms, and the dispatch has
      not ended. Nothing was held twice.
    * ``ended``: the dispatch was settled before. It is not dispatched again.
    """

    hold: Hold
    outcome: Literal["new", "replay", "ended"]


class Budgets:
    """The spending accounts of an installation's runs, and their log."""

    def __init__(self, store: UsageStore, clock: Callable[[], datetime] | None = None) -> None:
        """``clock``: read again inside each write's transaction, once the store is this
        writer's (``_dated``); without it a record is made when its caller says. It must not
        read or write the store: it is read while the store is held."""
        self._store = store
        self._clock = clock

    def _dated(self, now: datetime) -> datetime:
        """When a record made inside the store's transaction is dated: ``now``, or later as
        the clock says then. A record that waited for the store is not dated before what a
        reader saw while it waited (ADR 0029)."""
        return now if self._clock is None else max(now, utc(self._clock()))

    @staticmethod
    def _event(account: Account, now: datetime, body: object) -> UsageEvent:
        return UsageEvent(
            contract_version="1",
            at=now,
            tenant=account.tenant,
            project=account.project,
            run_id=account.run_id,
            event=body,  # type: ignore[arg-type]
        )

    def _step(
        self,
        run_id: str,
        now: datetime,
        rule: Rule,
        policy: EffectivePolicy | None = None,
    ) -> Outcome:
        """One step of one account, with its events, as one transaction of the store.

        With ``policy``, the policy in force for the step: the account is
        brought under its budget first, in the same transaction, so a dispatch
        is never given a place by bounds the operator has lowered since. A
        policy of another tenant or project than the run's is refused.

        The step happens at ``now``, or at the time of the run's last record
        when that is later: the rule is told which, and its events carry it.
        With a clock, it happens no earlier than the clock says inside the
        step's transaction: a step that waited for the store is not dated before
        what a reader saw while it waited, and a snapshot ``as_of`` a moment
        that has passed stays as it was (``UsageStore.histories``).
        """

        moment = utc(now)

        def step(account: Account) -> Outcome:
            at = self._dated(max(moment, account.recorded_at))
            bodies: list[object] = []
            if policy is not None:
                rules.governed(account, policy)
                account, lowered = rules.restrict(account, policy.budget, policy.version)
                if lowered is not None:
                    bodies.append(lowered)
            refusal: BudgetRefused | None = None
            try:
                after, made = rule(account, at)
            except BudgetRefused as refused:
                # A refusal changes nothing of its own. A restriction that came
                # with it stands: it is the operator's, not the step's.
                after, made, refusal = account, None, refused
            if made is not None:
                bodies.extend(made if isinstance(made, list | tuple) else [made])
            for body in bodies:
                if isinstance(body, DispatchRefused):
                    refusal = BudgetRefused(body.reason, body.needed_usd, after)
            if bodies:
                after = rules.recorded(after, at)
            events = tuple(self._event(after, at, body) for body in bodies)
            return Outcome(after, events, refusal)

        outcome = self._store.change(run_id, step)
        if outcome.refused is not None:
            raise outcome.refused
        return outcome

    def account(self, run_id: str) -> Account:
        account = self._store.account(run_id)
        if account is None:
            raise NoAccount("the run has no account")
        return account

    def open(
        self,
        identity: RunIdentity,
        request: TaskRequest,
        policy: EffectivePolicy,
        registry: ModelRegistry,
        now: datetime,
    ) -> Account:
        """The account of an accepted run. Opening it again changes nothing.

        ``policy`` is the policy the run was accepted under and ``registry``
        the registry it pinned (``RunConfiguration.accepted`` and its
        snapshot). They are the ones the identity names, and the account keeps
        them as the run's pins: no later step is priced, judged or ended by
        anything else that is handed in under their names. Raises
        ``BudgetError`` when they are not the identity's, and when the run has
        an account that was opened as something else.
        """
        # The submission the identity was made for: its key and its payload.
        # The client's labels are neither (``TaskRequest.fingerprint``), so a
        # request that only shares the payload could otherwise put its own
        # into the record of the admission.
        now = utc(now)
        if (request.idempotency_key, request.fingerprint()) != (
            identity.idempotency_key,
            identity.request_fingerprint,
        ):
            raise BudgetError("the request is not the one the run was accepted for")
        account = rules.open_account(identity, policy, registry, request.budget, now)
        pinned = identity.config_versions
        accepted = RunAccepted(
            kind="run_accepted",
            mode=identity.mode,
            principal=identity.principal.id,
            ticket=request.task.jira_key,
            client=request.client.name,
            # What a client says about itself is its own word. A release
            # number is kept; anything else is unknown.
            client_version=release(request.client.version),
            bundle_version=release(request.client.bundle_version),
            versions=Pins(
                router=pinned.router,
                registry=pinned.registry,
                trusted_policy=pinned.trusted_policy,
                project_config=pinned.project_config,
                project_policy=pinned.project_policy,
                client_bundle=release(pinned.client_bundle),
            ),
            lineage_depth=identity.lineage.depth,
            ceiling_usd=account.ceiling_usd,
            policy_ceiling_usd=account.policy_ceiling_usd,
            stated_usd=account.stated_usd,
            max_agent_runs=account.max_agent_runs,
            max_parallel=account.max_parallel,
        )

        def opening() -> tuple[Account, list[UsageEvent]]:
            at = self._dated(now)
            opened = (
                account
                if at == now
                else rules.open_account(identity, policy, registry, request.budget, at)
            )
            return opened, [self._event(opened, at, accepted)]

        kept = self._store.create(account.run_id, opening)
        if kept.admitted.model_dump(exclude={"at"}) != account.admitted.model_dump(exclude={"at"}):
            raise BudgetError("the run has an account, and it was accepted as something else")
        return kept

    def keep(
        self, run_id: str, node: str, usd: Decimal, now: datetime, *, policy: EffectivePolicy
    ) -> Account:
        """Keep money back for a step the gate demands. Raises ``BudgetRefused``.

        ``policy`` is the run's policy in force (``RunConfiguration.policy``).
        """
        return self._step(
            run_id, now, lambda account, _: rules.set_reserve(account, node, usd), policy
        ).account

    def keep_all(
        self,
        run_id: str,
        wanted: Mapping[str, Decimal],
        now: datetime,
        *,
        policy: EffectivePolicy,
    ) -> Account:
        """Keep money back for several steps in one step (``rules.set_reserves``): measured
        against what they all come to, and none set when refused. Raises ``BudgetRefused``.
        """
        return self._step(
            run_id, now, lambda account, _: rules.set_reserves(account, wanted), policy
        ).account

    def reserve(
        self,
        run_id: str,
        agent_run: AgentRun,
        terms: DispatchTerms,
        now: datetime,
        *,
        input_tokens: int,
        output_tokens: int,
        required: bool = False,
        decision: DispatchKind = "initial",
        replaces: str | None = None,
        reasons: tuple[RoutingReason, ...] = (),
        risk: RiskLevel | None = None,
        task_class: str | None = None,
        owed: int = 0,
        joined: Callable[[], None] | None = None,
    ) -> Reservation:
        """Give a dispatch its place in the budget before it happens.

        Raises ``BudgetRefused``, after the refusal was recorded. The dispatch
        then does not happen. ``input_tokens`` and ``output_tokens`` are the
        limits the adapter will run it under: the hold is what they can cost
        at the highest rate the registries state.

        ``terms`` are what the dispatch is judged by at this moment
        (``RunConfiguration.terms``, ADR 0009): the policy in force, the
        registry the run pinned and the operator's registry of the moment. A
        budget the operator has lowered since the run was accepted binds from
        this dispatch on, and the versions are recorded with the decision.

        ``owed`` places are left for other required steps (``rules.reserve``).

        ``joined`` is done in the step's own transaction when the dispatch is
        given a new place, and only then: the ledger records the dispatch
        there, so neither is kept without the other. What it raises undoes the
        step.

        A dispatch id has one place, under the terms it was first asked with.
        Asking again with the same terms returns that place and says so
        (``Reservation.outcome``); other terms raise ``BudgetError``.
        """
        if agent_run.run_id != run_id:
            raise BudgetError("the dispatch is of another run")
        seen: list[bool] = []

        def rule(account: Account, _: datetime) -> tuple[Account, object | None]:
            seen.append(account.hold(agent_run.agent_run_id) is not None)
            after, made = rules.reserve(
                account,
                agent_run,
                terms,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                required=required,
                decision=decision,
                replaces=replaces,
                reasons=reasons,
                risk=risk,
                kind_of_work=task_class,
                owed=owed,
            )
            if joined is not None and not seen[-1] and not isinstance(made, DispatchRefused):
                joined()
            return after, made

        account = self._step(run_id, now, rule, terms.policy).account
        hold = account.hold(agent_run.agent_run_id)
        assert hold is not None
        if not seen[-1]:
            return Reservation(hold, "new")
        return Reservation(hold, "replay" if hold.state == "open" else "ended")

    def launch(self, run_id: str, agent_run_id: str, now: datetime) -> Account:
        """Record that a dispatch is about to be started. Call it before the runtime is.

        This is what later tells a dispatch that never ran from one that may
        have: only a hold without this mark is ever given back.
        """
        return self._step(
            run_id, now, lambda account, _: rules.launch(account, agent_run_id)
        ).account

    def reject(
        self,
        run_id: str,
        agent_run: AgentRun,
        reason: RejectionReason,
        now: datetime,
        *,
        nodes: int = 0,
        at_fault: int = 0,
        capabilities: int = 0,
        decided_at: datetime | None = None,
    ) -> Account:
        """Record that the router did not take the answer of a settled dispatch, and why, in
        its own codes and counts (``rules.reject``, ADR 0029). ``decided_at``: when it was
        turned down, which ``now`` is not when the write is made again."""
        if agent_run.run_id != run_id:
            raise BudgetError("the dispatch is of another run")
        return self._step(
            run_id,
            now,
            lambda account, _: rules.reject(
                account,
                agent_run,
                reason,
                nodes=nodes,
                at_fault=at_fault,
                capabilities=capabilities,
                decided_at=decided_at,
            ),
        ).account

    def settle(
        self,
        run_id: str,
        agent_run: AgentRun,
        now: datetime,
        *,
        quota: QuotaObservation | None = None,
        runtime_version: str | None = None,
        joined: Callable[[], None] | None = None,
    ) -> Account:
        """Record how a dispatch ended and what is known about what it cost.

        The record must be of the dispatch the place was given to. What the
        log says about the dispatch is what was fixed at its reservation.
        ``joined`` is done in the same transaction once the end is taken (the
        ledger's record of the end); what it raises undoes the step.
        """
        if agent_run.run_id != run_id:
            raise BudgetError("the dispatch is of another run")

        def rule(account: Account, _: datetime) -> tuple[Account, object | None]:
            settled = rules.settle(account, agent_run, quota=quota, runtime_version=runtime_version)
            if joined is not None:
                joined()
            return settled

        return self._step(run_id, now, rule).account

    def reconcile(self, run_id: str, agent_run_id: str, charged: Cost, now: datetime) -> Account:
        """Record a charge that became known after its dispatch, or its run, ended.

        The same charge again changes nothing; another one raises ``BudgetError``.
        """
        return self._step(
            run_id, now, lambda account, _: rules.reconcile(account, agent_run_id, charged)
        ).account

    def write_off(
        self, run_id: str, agent_run_id: str, operator: Principal, now: datetime
    ) -> Account:
        """Close an amount that is still open on an ended run. The operator's decision.

        The caller has verified who the principal is and that the run is theirs
        to administer. A principal of another tenant is refused here as well.
        """

        def rule(account: Account, _: datetime) -> tuple[Account, object | None]:
            if operator.tenant != account.tenant:
                raise BudgetError("the run is of another tenant")
            return rules.write_off(account, agent_run_id, operator.id)

        return self._step(run_id, now, rule).account

    def close_out(
        self, scope: Scope, before: datetime, operator: Principal, now: datetime
    ) -> list[tuple[str, str]]:
        """Write off what is still open on the runs in a scope that ended before a moment.

        Returns the (run, dispatch) pairs that were closed. Each is recorded as
        its own event with the operator's name.

        The runs are listed first and each is then closed in a transaction of
        its own, which decides again what is open on it: a charge that arrived
        in between is a charge and stays one, a run that was forgotten in
        between is passed over, and neither stops the others from being closed.
        """
        # Both moments are checked before anything is looked at: a clock is
        # not wrong only on the days there is something to close.
        before, now = utc(before), utc(now)
        if operator.tenant != scope.tenant:
            raise BudgetError("the scope is of another tenant")

        def rule(account: Account, _: datetime) -> tuple[Account, Sequence[object]]:
            if not scope.covers(account.tenant, account.project):
                return account, ()
            return rules.write_off_open(account, operator.id, before)

        closed: list[tuple[str, str]] = []
        for run_id in self._store.ended(scope, before):
            try:
                outcome = self._step(run_id, now, rule)
            except NoAccount:
                continue
            closed.extend(
                (run_id, event.event.agent_run_id)
                for event in outcome.events
                if event.event.kind == "charge_written_off"
            )
        return closed

    def raise_ceiling(
        self, run_id: str, principal: Principal, to_usd: Decimal, now: datetime
    ) -> Account:
        """The run's owner lets it spend more, inside the policy's ceiling.

        The caller has verified who the principal is. Whether that person owns
        the run is decided here, by tenant and name, in the transaction that
        raises the ceiling. Raises ``BudgetError``.
        """
        return self._step(
            run_id, now, lambda account, _: rules.raise_ceiling(account, principal, to_usd)
        ).account

    def finish(
        self,
        identity: RunIdentity,
        result: TaskResult,
        registry: ModelRegistry,
        now: datetime,
        *,
        task_class: str | None = None,
    ) -> UsageEvent:
        """Record how a run ended. The account stays: a late charge still finds its hold.

        One transaction: the end, its event and its samples are written with
        the account they were counted from, and the receipt that is returned
        comes out of that transaction. A run ends once. The same result again
        returns the event that was recorded the first time, as it was recorded;
        another result raises ``BudgetError``.

        ``identity`` is the one the run was accepted with and ``registry`` the
        one it pinned; the account knows both and refuses others. The result's
        dispatches are the ones the account recorded, each as it was settled,
        and its cost is theirs (``account.finish``). A task class is recorded
        when it is one of the names the pinned registry knows.
        """

        def rule(account: Account, at: datetime) -> tuple[Account, object | None]:
            return rules.finish(account, identity, result, registry, at, kind_of_work=task_class)

        account = self._step(identity.run_id, now, rule).account
        ended = account.ended
        assert ended is not None
        return self._event(account, ended.at, ended.event)

    def observe_client(
        self,
        tenant: str,
        project: str,
        client: ClientInfo,
        now: datetime,
        *,
        basis: Literal["measured", "estimated"],
        installed_context_tokens: int | None = None,
        ordinary_prompt_tokens: int | None = None,
        routed_prompt_tokens: int | None = None,
    ) -> None:
        """Record what a client bundle says its installation costs in context tokens.

        Three numbers, each only when it was measured: what the installed
        descriptions add to every prompt, what the bundle adds to an ordinary
        prompt on top of that, and what it adds to a routed one.

        ``tenant`` and ``project`` are those of the caller's verified identity
        and of a project it is granted: the caller has checked both. What the
        client says about itself is kept as far as it is a release number.
        """
        now = utc(now)
        overhead = ClientOverhead(
            kind="client_overhead",
            client=client.name,
            client_version=release(client.version),
            bundle_version=release(client.bundle_version),
            installed_context_tokens=installed_context_tokens,
            ordinary_prompt_tokens=ordinary_prompt_tokens,
            routed_prompt_tokens=routed_prompt_tokens,
            basis=basis,
        )
        self._store.append(
            lambda: [
                UsageEvent(
                    contract_version="1",
                    at=self._dated(now),
                    tenant=tenant,
                    project=project,
                    event=overhead,
                )
            ]
        )
