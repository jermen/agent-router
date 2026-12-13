"""Reference model of the run lifecycle.

A small in-memory ledger that defines, executably, what the asynchronous task
interface promises: ownership, idempotency, immutable mode, cancellation racing
completion, result retention and recovery of uncertain external actions. It also
defines what is recorded while a run is alive, so that a crash loses nothing that
already happened: the request, every finished dispatch with its usage, the gate's
decision for a head, and the intent of every push and merge request.

It is the oracle for the scenario fixtures. The persistent store implements the
same ``Ledger`` and ``LedgerStore`` protocols and must pass the same scenarios.
"""

from __future__ import annotations

import copy
import secrets
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal, Protocol

from pydantic import ValidationError

from .api import (
    TERMINAL_STATES,
    CancelResponse,
    ErrorCode,
    ProgressEvent,
    RunState,
    RunStatus,
    SubmitResponse,
)
from .base import MAX_DISPATCHES, WRITING_ROLES, Mode, Revision, Role, Slug, accepted_part
from .identity import ConfigVersions, Lineage, Principal, RunIdentity, WorkspaceRef
from .result import (
    ActionKey,
    Blocker,
    CostSummary,
    ExternalAction,
    GateDecision,
    RejectedAnswer,
    TaskResult,
)
from .review import ReviewResult
from .run import AgentRun, NormalizedError
from .task import TaskRequest

ActionState = Literal["pending", "confirmed", "absent", "uncertain"]
#: What the external system says about an action: it exists, it does not, or no answer.
ProbeResult = Literal["present", "absent", "unknown"]
#: Asks the external system about one action of one run: for a push, whether the
#: run branch is at that head; for a merge request, whether one exists for the branch.
Probe = Callable[[str, ActionKey, str | None], ProbeResult]
#: A push is one action per head revision; a run has one merge request.
_Action = tuple[ActionKey, str | None]

#: Trusted answer to "which repository really contains this directory?": the top
#: level of the enclosing repository after resolving symbolic links, or ``None``.
#: A request names a directory; only this answer is compared with the bindings.
Resolver = Callable[[str], str | None]

_PROBED: dict[ProbeResult, ActionState] = {
    "present": "confirmed",
    "absent": "absent",
    "unknown": "uncertain",
}
_INTERRUPTED = NormalizedError(
    code="interrupted",
    message="the router restarted while the run was in progress; nothing was resumed",
    retryable=True,
)
_UNCERTAIN = Blocker(
    code="uncertain_external_action",
    message="an external action may or may not have happened; check it before retrying",
)
#: States of a dispatch that was authorized and has no recorded end yet.
_OPEN = ("queued", "running")


def _dispatched(agent_run: AgentRun) -> dict[str, Any]:
    """What was authorized (``AgentRun.as_authorized``): one definition for the ledger
    and for the spending account, so the two cannot come to differ."""
    return agent_run.as_authorized()


def _cost(agent_runs: Iterable[AgentRun]) -> dict[str, Any]:
    """The cost of a result is what its recorded dispatches reported, and nothing else."""
    return CostSummary.of(agent_runs).model_dump(mode="json", exclude_none=True)


class LedgerError(Exception):
    def __init__(self, code: ErrorCode, message: str) -> None:
        self.code = code
        super().__init__(message)


class LedgerRefused(LedgerError):
    """What the ledger holds refuses the write, and would again: it is not a store that failed,
    and the same write is not made again (ADR 0029)."""


class LedgerTakenOver(LedgerRefused):
    """Another opening of the store has taken it over: this one writes nothing more, and what
    it carried is the other's to end (ADR 0029)."""


@dataclass(frozen=True)
class Caller:
    """The authenticated caller of one operation.

    ``lineage_depth`` comes from the credential: 0 for a user's session, more for
    a credential issued to a child runtime. It is never read from a request.
    """

    principal: Principal
    lineage_depth: int = 0


@dataclass(frozen=True)
class GrantedWorkspace:
    repository: Slug
    root: str
    base_revision: Revision


@dataclass(frozen=True)
class Grant:
    """One project a principal may select, with its allowed modes and workspaces."""

    project: Slug
    modes: frozenset[Mode]
    workspaces: tuple[GrantedWorkspace, ...]
    #: The project a checkout's own documents name, for a grant of the default project
    #: under them (ADR 0024): a request may select the grant by that name too.
    documents_of: Slug | None = None


#: Trusted lookup: (tenant, principal id) -> grants. Built from policy and bindings.
Authority = Mapping[tuple[str, str], tuple[Grant, ...]]


class Ledger(Protocol):
    """Operations of the task interface plus the router-internal transitions."""

    def submit(self, caller: Caller, request: TaskRequest, now: datetime) -> SubmitResponse: ...
    def status(self, caller: Caller, run_id: str, now: datetime) -> RunStatus: ...
    def result(self, caller: Caller, run_id: str, now: datetime) -> TaskResult: ...
    def cancel(self, caller: Caller, run_id: str, now: datetime) -> CancelResponse: ...
    def queued(self) -> tuple[str, ...]: ...
    def request(self, run_id: str) -> TaskRequest: ...
    def start(self, run_id: str, now: datetime) -> RunState: ...
    def authorize_dispatch(self, run_id: str, agent_run: AgentRun) -> None: ...
    def record_agent_run(self, run_id: str, agent_run: AgentRun) -> None: ...
    def record_gate(self, run_id: str, decision: GateDecision) -> None: ...
    def finish(
        self, run_id: str, result: TaskResult, now: datetime, *, recorded: bool = False
    ) -> RunState: ...
    def begin_action(
        self, run_id: str, key: ActionKey, revision: str | None = None
    ) -> ActionState: ...
    def resolve_action(
        self, run_id: str, key: ActionKey, outcome: ProbeResult, revision: str | None = None
    ) -> ActionState: ...
    def recover(self, now: datetime, probe: Probe) -> None: ...
    def recover_run(
        self, run_id: str, now: datetime, probe: Probe, *, error: NormalizedError | None = None
    ) -> None: ...


class LedgerStore(Protocol):
    """Durable state of one principal's router.

    ``open`` is what a starting supervisor does: it takes over the state and is
    from then on its only writer. Whatever an earlier process held in memory is
    gone. ``Ledger.recover`` runs once after ``open``, before anything is served,
    or ``Ledger.recover_run`` for each run under way.
    """

    def open(self) -> Ledger: ...


@dataclass
class _Run:
    """Everything a later supervisor needs: the request itself, not only its digest,
    every dispatch from the moment it was authorized, with its usage once it ended,
    the gate's decision and the intents."""

    identity: RunIdentity
    request: TaskRequest
    state: RunState
    updated_at: datetime
    cancel_requested: bool = False
    result: TaskResult | None = None
    result_expires_at: datetime | None = None
    progress: list[ProgressEvent] = field(default_factory=list)
    actions: dict[_Action, ActionState] = field(default_factory=dict)
    agent_runs: dict[str, AgentRun] = field(default_factory=dict)
    gate: GateDecision | None = None


@dataclass
class _State:
    runs: dict[str, _Run] = field(default_factory=dict)
    keys: dict[tuple[str, str, str], str] = field(default_factory=dict)


def _holds(
    read: Callable[[Any], TaskResult],
    document: Mapping[str, Any],
    rejected: Sequence[RejectedAnswer] = (),
) -> bool:
    """Whether a result is one with these answers turned down, and no other."""
    try:
        read({**document, "rejected": [one.model_dump(mode="json") for one in rejected]})
    except ValidationError:
        return False
    return True


class ReferenceLedger:
    """Single-threaded reference implementation of ``Ledger``.

    Deterministic except for run IDs, which are random here as everywhere else;
    scenarios refer to runs by the names they give them.
    """

    def __init__(
        self,
        authority: Authority,
        versions: ConfigVersions,
        resolve: Resolver,
        *,
        retention: timedelta = timedelta(days=7),
        state: _State | None = None,
        reviews: Callable[[str], Iterable[ReviewResult]] | None = None,
        rejected: Callable[[str], Iterable[RejectedAnswer]] | None = None,
    ) -> None:
        self._authority = authority
        self._versions = versions
        self._resolve = resolve
        self._retention = retention
        self._state = state if state is not None else _State()
        # The reviews kept beside a run, by run id: what a result the ledger writes keeps.
        self._reviews = reviews or (lambda _: ())
        # The answers of a run's dispatches the router did not take, kept beside the run, by run
        # id (ADR 0029): what a result the ledger writes says of them.
        self._rejected = rejected or (lambda _: ())

    # --- task interface ----------------------------------------------------------------------

    def submit(self, caller: Caller, request: TaskRequest, now: datetime) -> SubmitResponse:
        principal = self._user(caller)
        grant = self._grant(principal, request.project)
        if request.mode not in grant.modes:
            raise LedgerError(ErrorCode.MODE_NOT_ALLOWED, f"mode '{request.mode}' is not allowed")
        workspace = self._workspace(grant, request)

        key = (principal.tenant, principal.id, request.idempotency_key)
        fingerprint = request.fingerprint()
        existing = self._state.keys.get(key)
        if existing is not None:
            run = self._state.runs[existing]
            if run.identity.request_fingerprint != fingerprint:
                raise LedgerError(
                    ErrorCode.IDEMPOTENCY_CONFLICT,
                    "idempotency key was already used for a different request",
                )
            # The run is answered for only while the request selects what it was accepted
            # for: a request that names no project selects by the operator's documents of
            # today, and a grant taken away or a workspace bound since is not the run's.
            recorded = run.identity
            if (
                recorded.project,
                recorded.documents_of,
                recorded.workspace.root,
                recorded.workspace.repository,
            ) != (grant.project, grant.documents_of, workspace.root, workspace.repository):
                raise LedgerError(
                    ErrorCode.PROJECT_NOT_AUTHORIZED,
                    "the run this idempotency key names was accepted for another project or "
                    "workspace than the request selects now",
                )
            return self._submitted(run, created=False)

        # 128 random bits: a run ID names the run branch on a shared git host, so
        # it must not repeat across principals, stores or reinstallations.
        run_id = f"run_{secrets.token_hex(16)}"
        while run_id in self._state.runs:
            run_id = f"run_{secrets.token_hex(16)}"
        identity = RunIdentity(
            contract_version="1",
            run_id=run_id,
            principal=principal,
            project=grant.project,
            documents_of=grant.documents_of,
            workspace=workspace,
            mode=request.mode,
            config_versions=self._versions,
            request_fingerprint=fingerprint,
            idempotency_key=request.idempotency_key,
            lineage=Lineage(root_run_id=run_id, depth=0),
            created_at=now,
        )
        run = _Run(identity=identity, request=request, state=RunState.ACCEPTED, updated_at=now)
        self._state.runs[run_id] = run
        self._state.keys[key] = run_id
        self._progress(run, now, "accepted", "request accepted")
        return self._submitted(run, created=True)

    def status(self, caller: Caller, run_id: str, now: datetime) -> RunStatus:
        run = self._owned(caller, run_id)
        return RunStatus(
            contract_version="1",
            run_id=run_id,
            mode=run.identity.mode,
            state=run.state,
            cancel_requested=run.cancel_requested,
            result_available=self._result_available(run, now),
            result_expires_at=run.result_expires_at,
            progress=tuple(run.progress),
            updated_at=run.updated_at,
        )

    def result(self, caller: Caller, run_id: str, now: datetime) -> TaskResult:
        run = self._owned(caller, run_id)
        if run.state not in TERMINAL_STATES or run.result is None:
            raise LedgerError(ErrorCode.NOT_READY, "the run has not finished")
        if not self._result_available(run, now):
            raise LedgerError(ErrorCode.RESULT_EXPIRED, "the result is past its retention")
        return run.result

    def cancel(self, caller: Caller, run_id: str, now: datetime) -> CancelResponse:
        run = self._owned(caller, run_id)
        if run.state in TERMINAL_STATES:
            # Completion was committed first; cancelling is a harmless no-op.
            effective = run.state is RunState.CANCELLED and run.cancel_requested
            return CancelResponse(
                contract_version="1", run_id=run_id, state=run.state, effective=effective
            )
        if ("write-working-tree", None) in run.actions:
            # The accepted patch is being written into the caller's working tree, or was,
            # whatever came of it (a conflict wrote nothing): what became of it stands, and
            # the run ends with it (ADR 0023).
            return CancelResponse(
                contract_version="1", run_id=run_id, state=run.state, effective=False
            )
        run.cancel_requested = True
        if run.state is RunState.ACCEPTED:
            self._terminate(run, self._own_result(run, "cancelled", now), now)
        else:
            run.state = RunState.CANCELLING
            run.updated_at = now
        return CancelResponse(contract_version="1", run_id=run_id, state=run.state, effective=True)

    # --- router-internal transitions ---------------------------------------------------------

    def queued(self) -> tuple[str, ...]:
        """Runs that were accepted and not started, oldest first.

        A starting supervisor finds its work here, in the store. It does not
        depend on a client asking again or on IDs an earlier process remembered.
        """
        return tuple(
            run_id for run_id, run in self._state.runs.items() if run.state is RunState.ACCEPTED
        )

    def request(self, run_id: str) -> TaskRequest:
        """The request as it was accepted, for the supervisor that starts the run.

        A run can be accepted by one process and started by the next, so the
        store keeps the payload and not only its fingerprint.
        """
        return self._state.runs[run_id].request

    def start(self, run_id: str, now: datetime) -> RunState:
        run = self._state.runs[run_id]
        if run.state is not RunState.ACCEPTED:
            raise LedgerError(ErrorCode.DISPATCH_DENIED, f"cannot start a {run.state} run")
        run.state = RunState.RUNNING
        run.updated_at = now
        return run.state

    def authorize_dispatch(self, run_id: str, agent_run: AgentRun) -> None:
        """Checked and recorded before every dispatch, retry, fallback and child run.

        From here on the dispatch is on record. A run does not end while one of
        its dispatches has no recorded end, and a restart finds every dispatch
        that was under way.
        """
        run = self._state.runs[run_id]
        if run.state is not RunState.RUNNING:
            raise LedgerError(ErrorCode.DISPATCH_DENIED, f"no dispatch for a {run.state} run")
        writes = agent_run.workspace.writable or agent_run.role in WRITING_ROLES
        if run.identity.mode is Mode.PLAN and writes:
            raise LedgerError(ErrorCode.MODE_VIOLATION, "a plan run never dispatches a writer")
        if agent_run.run_id != run_id or agent_run.state not in _OPEN:
            raise LedgerError(ErrorCode.INTERNAL, "not a new dispatch of this run")
        if agent_run.usage or agent_run.artifacts or agent_run.model.actual_model:
            # Usage, output and the answering model are what the end reports. An
            # open dispatch that carried a charge would hide that it is unaccounted for.
            raise LedgerError(
                ErrorCode.INTERNAL, "a dispatch is authorized before it has anything to report"
            )
        taken = {(other.node, other.attempt) for other in run.agent_runs.values()}
        if agent_run.agent_run_id in run.agent_runs or (agent_run.node, agent_run.attempt) in taken:
            raise LedgerError(ErrorCode.INTERNAL, "this dispatch was authorized before")
        if len(run.agent_runs) >= MAX_DISPATCHES:
            raise LedgerError(ErrorCode.DISPATCH_DENIED, "the run has used all its dispatches")
        run.agent_runs[agent_run.agent_run_id] = agent_run

    def record_agent_run(self, run_id: str, agent_run: AgentRun) -> None:
        """Record the end of an authorized dispatch, with its usage, as soon as it ends.

        What ran and what it cost must survive a cancellation and a crash, so it
        cannot wait for the result. Still accepted while the run is being
        cancelled: a worker that was already running reports in. The same record
        delivered again changes nothing; a different one for a dispatch that
        already ended is refused, so a receipt cannot be taken back.
        """
        run = self._state.runs[run_id]
        authorized = run.agent_runs.get(agent_run.agent_run_id)
        if authorized == agent_run and agent_run.state not in _OPEN:
            return
        if run.state in TERMINAL_STATES or run.state is RunState.ACCEPTED:
            raise LedgerError(
                ErrorCode.DISPATCH_DENIED, f"no dispatch record for a {run.state} run"
            )
        if agent_run.run_id != run_id or authorized is None or agent_run.state in _OPEN:
            raise LedgerError(ErrorCode.INTERNAL, "not the end of an authorized dispatch")
        if authorized.state not in _OPEN:
            raise LedgerError(ErrorCode.INTERNAL, "this dispatch already ended with another record")
        if _dispatched(authorized) != _dispatched(agent_run):
            raise LedgerError(ErrorCode.INTERNAL, "not the dispatch that was authorized")
        run.agent_runs[agent_run.agent_run_id] = agent_run

    def record_gate(self, run_id: str, decision: GateDecision) -> None:
        """Record the gate's decision for a head. A later head needs a later decision.

        The decision must be this run's: made for it, under the policy versions
        it pinned, restricted since or not. One that accepts must also be about
        a patch from the run's pinned base revision; a refusal of a patch from
        elsewhere is recorded as the refusal it is. Once the hand-over has begun
        nothing changes any more.
        """
        run = self._state.runs[run_id]
        identity = run.identity
        if identity.mode is Mode.PLAN:
            raise LedgerError(ErrorCode.MODE_VIOLATION, "a plan run has no gate")
        if run.state is not RunState.RUNNING or self._handing_over(run):
            raise LedgerError(ErrorCode.DISPATCH_DENIED, "no gate decision for this run now")
        pins = identity.config_versions
        mine = (run_id, f"{pins.trusted_policy}/{pins.project_policy}")
        elsewhere = decision.subject.base_revision != identity.workspace.base_revision
        if (decision.run_id, accepted_part(decision.policy_version)) != mine or (
            decision.decision == "accepted" and elsewhere
        ):
            raise LedgerError(ErrorCode.INTERNAL, "the gate decision was not made for this run")
        run.gate = decision

    def finish(
        self, run_id: str, result: TaskResult, now: datetime, *, recorded: bool = False
    ) -> RunState:
        """Commit the end of a run that was started.

        The offered result must be this run's. What the client then receives is
        decided here, not by the caller: a late completion of a cancelled run is
        ``cancelled``, an action with an unknown outcome makes the run ``blocked``
        (the ledger's own result; for a write into the working tree, the offered one
        when it says so, blocked by the uncertainty, so the person keeps the patch
        and what the tree showed),
        the external actions, the cost and the answers turned down (ADR 0029) in
        the stored result are the ledger's own, and its gate decision and
        dispatches are exactly the ones the ledger holds: none left out, none
        added, none changed. A run whose write into the
        working tree began is ended only with its delivery.

        ``recorded``: the run is ended after a restart, by a gate decision on
        record from before it. That decision is read by the rules it was made
        under (``TaskResult.recorded``): a split an earlier version accepted
        without reviews of its parts keeps its patch and delivery (ADR 0022).
        Without a decision on record for the patch the result returns, it is
        read as every new end is.
        """
        run = self._state.runs[run_id]
        if run.state in TERMINAL_STATES:
            return run.state  # a late completion loses; the committed state stands
        if run.state is RunState.ACCEPTED:
            raise LedgerError(ErrorCode.DISPATCH_DENIED, "cannot finish a run that never started")
        identity = run.identity
        mine = (identity.run_id, identity.project, identity.mode)
        if (result.run_id, result.project, result.mode) != mine or result.status == "cancelled":
            raise LedgerError(ErrorCode.INTERNAL, "the result is not a completion of this run")
        if "pending" in run.actions.values():
            # Cancelled or not: the run does not end while an effect is unaccounted for.
            raise LedgerError(
                ErrorCode.UNCERTAIN_EXTERNAL_ACTION,
                "an external action has no recorded outcome; resolve it first",
            )
        if any(agent_run.state in _OPEN for agent_run in run.agent_runs.values()):
            # The same for work: every authorized dispatch has ended one way or another.
            raise LedgerError(
                ErrorCode.INTERNAL, "a dispatch has no recorded end; record it before finishing"
            )
        uncertain = {key for (key, _), state in run.actions.items() if state == "uncertain"}
        if uncertain - {"write-working-tree"}:
            stored = self._own_result(run, "blocked", now, blockers=(_UNCERTAIN,))
        elif run.state is RunState.CANCELLING:
            # The reviews of a cancelled run are the ones on record, not the offered copies.
            stored = self._own_result(run, "cancelled", now)
        else:
            offered = {agent_run.agent_run_id: agent_run for agent_run in result.agent_runs}
            # The decision a result may carry is the recorded one for the patch it returns.
            decided = (
                run.gate
                if run.gate and result.patch and run.gate.subject == result.patch.subject
                else None
            )
            if result.gate != decided or offered != run.agent_runs:
                raise LedgerError(
                    ErrorCode.INTERNAL,
                    "the result contradicts the recorded gate decision or dispatches",
                )
            if ("write-working-tree", None) in run.actions and result.delivery is None:
                # Only the ledger's own end of a run names that write without a delivery.
                raise LedgerError(
                    ErrorCode.INTERNAL, "the result leaves out the delivery the run began"
                )
            read = TaskResult.recorded if recorded and decided is not None else TaskResult.parse
            turned_down = self._turned_down(run)
            document = {
                **result.model_dump(mode="json"),
                "external_actions": self._reported(run),
                "cost": _cost(run.agent_runs.values()),
            }
            try:
                stored = read(
                    {**document, "rejected": [one.model_dump(mode="json") for one in turned_down]}
                )
            except ValidationError as error:
                if turned_down and _holds(read, document):
                    # Only what was kept beside the run contradicts it: an answer the result
                    # took is noted as turned down. Offered again, it is refused again. It
                    # names the answers that contradict it each on its own, and all of them
                    # only when none does alone.
                    named = [one for one in turned_down if not _holds(read, document, (one,))]
                    raise LedgerRefused(
                        ErrorCode.INTERNAL,
                        "the result takes an answer the run noted as turned down ("
                        + ", ".join(one.agent_run_id for one in named or turned_down)
                        + ")",
                    ) from error
                if not uncertain:
                    raise LedgerError(
                        ErrorCode.INTERNAL, "the result contradicts the run's external actions"
                    ) from error
                # A write into the working tree whose outcome is not known: the offered
                # result does not hold that, and the ledger's own does.
                stored = self._own_result(run, "blocked", now, blockers=(_UNCERTAIN,))
        self._terminate(run, stored, now)
        return run.state

    def begin_action(self, run_id: str, key: ActionKey, revision: str | None = None) -> ActionState:
        """Record the intent before an external side effect (push, merge request, the
        delivery of an accepted patch into the working tree).

        A push is identified by the head it pushes: pushing a corrected revision
        is a new action, pushing the same head again is not. Returns ``confirmed``
        when this very action already happened and must not be repeated,
        ``pending`` when the caller may now perform it.

        Pushes and the merge request of one run happen one after another. Pushes
        only fast-forward, so the run branch holds the head of the last confirmed
        push, and nothing starts while the outcome of an earlier action is unknown:
        a merge request follows its branch, and a push in doubt may have moved it.

        A merge request is the hand-over. It is allowed only when the gate's
        recorded decision accepts the head the run branch holds, and once it has
        begun the branch is frozen: no further push.
        """
        run = self._state.runs[run_id]
        if run.identity.mode is Mode.PLAN:
            raise LedgerError(ErrorCode.MODE_VIOLATION, "a plan run has no external actions")
        if run.state is not RunState.RUNNING:
            raise LedgerError(ErrorCode.DISPATCH_DENIED, f"no action for a {run.state} run")
        action = self._action(key, revision)
        if run.actions.get(action) == "confirmed":
            return "confirmed"  # it happened; the caller must not repeat it
        if any(state in ("pending", "uncertain") for state in run.actions.values()):
            raise LedgerError(
                ErrorCode.UNCERTAIN_EXTERNAL_ACTION,
                "an action was started before and its outcome is not known",
            )
        if key == "push-run-branch" and self._handing_over(run):
            raise LedgerError(
                ErrorCode.DISPATCH_DENIED, "the run branch is frozen once the hand-over has begun"
            )
        if key == "write-working-tree" and (run.gate is None or run.gate.decision != "accepted"):
            # Begun only while the run is running: a cancellation that took effect first
            # leaves the working tree alone.
            raise LedgerError(
                ErrorCode.DISPATCH_DENIED,
                "only a patch the gate accepted is written into the working tree",
            )
        if key == "open-merge-request":
            gate = run.gate
            if (
                gate is None
                or gate.decision != "accepted"
                or gate.subject.head_revision != self._branch_head(run)
            ):
                raise LedgerError(
                    ErrorCode.DISPATCH_DENIED,
                    "a merge request needs the gate to accept the head the run branch holds",
                )
        if run.actions.get(action, "absent") == "absent":
            # Recorded anew, at the end: the order of the record is the order of events.
            run.actions.pop(action, None)
            run.actions[action] = "pending"
        return run.actions[action]

    def resolve_action(
        self, run_id: str, key: ActionKey, outcome: ProbeResult, revision: str | None = None
    ) -> ActionState:
        """Record what became of a pending action: the answer of the attempt or of a probe.

        Allowed while the run is running or being cancelled, so an acknowledgement
        that arrives after a cancel request is still recorded.
        """
        run = self._state.runs[run_id]
        action = self._action(key, revision)
        if run.state in TERMINAL_STATES or run.actions.get(action) != "pending":
            raise LedgerError(ErrorCode.INTERNAL, f"action '{key}' is not pending")
        run.actions[action] = _PROBED[outcome]
        return run.actions[action]

    def recover(self, now: datetime, probe: Probe) -> None:
        """Reconcile after a restart.

        Interrupted work is never re-dispatched silently. A pending external
        action is resolved by asking the external system; no answer is not proof
        that nothing happened, so such a run is blocked for a human.
        """
        for run in self._state.runs.values():
            self._recovered(run, now, probe)

    def recover_run(
        self, run_id: str, now: datetime, probe: Probe, *, error: NormalizedError | None = None
    ) -> None:
        """Recover one run as ``recover`` would. ``error``: why it ended, when the supervisor
        knows better than that it was interrupted (ADR 0029): a run that fails is failed with
        it, and a run blocked on an action whose outcome is not known says it beside."""
        run = self._state.runs.get(run_id)
        if run is None:
            raise LedgerError(ErrorCode.NOT_FOUND, "no such run")
        self._recovered(run, now, probe, error)

    def _recovered(
        self, run: _Run, now: datetime, probe: Probe, error: NormalizedError | None = None
    ) -> None:
        if run.state in TERMINAL_STATES or run.state is RunState.ACCEPTED:
            return
        run_id = run.identity.run_id
        for (key, revision), state in run.actions.items():
            if state == "pending":
                run.actions[key, revision] = _PROBED[probe(run_id, key, revision)]
        for agent_run_id, agent_run in run.agent_runs.items():
            if agent_run.state in _OPEN:
                # Its process is gone. Whether it changed or charged anything
                # is not known, and the record says exactly that.
                run.agent_runs[agent_run_id] = AgentRun.parse(
                    {
                        **agent_run.model_dump(mode="json"),
                        "state": "uncertain",
                        "error": _INTERRUPTED.model_dump(mode="json"),
                        "finished_at": now.isoformat(),
                    }
                )
        self._progress(run, now, "recovery", "reconciled after restart")
        if "uncertain" in run.actions.values():
            said = () if error is None else (Blocker(code="router_error", message=error.message),)
            stored = self._own_result(run, "blocked", now, blockers=(_UNCERTAIN, *said))
        elif run.state is RunState.CANCELLING:
            stored = self._own_result(run, "cancelled", now)
        else:
            stored = self._own_result(run, "failed", now, error=error or _INTERRUPTED)
        self._terminate(run, stored, now)

    # --- helpers -----------------------------------------------------------------------------

    @staticmethod
    def _branch_head(run: _Run) -> str | None:
        """What the run branch holds: the head of the last confirmed push."""
        pushed = [
            revision
            for (key, revision), state in run.actions.items()
            if key == "push-run-branch" and state == "confirmed"
        ]
        return pushed[-1] if pushed else None

    @staticmethod
    def _handing_over(run: _Run) -> bool:
        """The merge request was begun and is not known to be absent."""
        return run.actions.get(("open-merge-request", None), "absent") != "absent"

    @staticmethod
    def _action(key: ActionKey, revision: str | None) -> _Action:
        """Nothing is recorded that could not be reported: a push names a full head."""
        try:
            ExternalAction(key=key, revision=revision, state="absent")
        except ValidationError as error:
            raise LedgerError(
                ErrorCode.INTERNAL, "a push names the full head it pushes; a merge request none"
            ) from error
        return key, revision

    def _user(self, caller: Caller) -> Principal:
        if caller.lineage_depth > 0:
            raise LedgerError(
                ErrorCode.RECURSION_DENIED, "a child run cannot use the task interface"
            )
        return caller.principal

    def _grant(self, principal: Principal, project: str | None) -> Grant:
        """The grant a request selects. One that names no project selects the one grant
        the authority has for the caller (a supervisor's: the pin's), and no other."""
        grants = self._authority.get((principal.tenant, principal.id), ())
        if project is None and len(grants) == 1:
            return grants[0]
        for grant in grants:
            if project is not None and project in (grant.project, grant.documents_of):
                return grant
        raise LedgerError(ErrorCode.PROJECT_NOT_AUTHORIZED, "project is not authorized")

    def _workspace(self, grant: Grant, request: TaskRequest) -> WorkspaceRef:
        """The repository that really contains the caller's directory must be bound.

        The comparison uses the resolver's answer, not the spelling of the path: a
        symbolic link out of a bound workspace, or another repository nested in
        it, is not that workspace.
        """
        root = self._resolve(request.workspace.cwd)
        wanted = request.workspace.repository
        for workspace in grant.workspaces:
            if workspace.root == root and wanted in (None, workspace.repository):
                return WorkspaceRef(
                    repository=workspace.repository,
                    root=workspace.root,
                    base_revision=workspace.base_revision,
                )
        raise LedgerError(
            ErrorCode.WORKSPACE_NOT_AUTHORIZED, "workspace is not bound to the project"
        )

    def _owned(self, caller: Caller, run_id: str) -> _Run:
        principal = self._user(caller)
        run = self._state.runs.get(run_id)
        if run is None or (run.identity.principal.tenant, run.identity.principal.id) != (
            principal.tenant,
            principal.id,
        ):
            raise LedgerError(ErrorCode.NOT_FOUND, "no such run")
        return run

    def _submitted(self, run: _Run, *, created: bool) -> SubmitResponse:
        return SubmitResponse(
            contract_version="1",
            run_id=run.identity.run_id,
            mode=run.identity.mode,
            state=run.state,
            created=created,
            poll_after_s=2,
        )

    def _reported(self, run: _Run) -> list[dict[str, str | None]]:
        return [
            {"key": key, "revision": revision, "state": state}
            for (key, revision), state in run.actions.items()
        ]

    def _own_result(
        self,
        run: _Run,
        status: Literal["blocked", "failed", "cancelled"],
        now: datetime,
        *,
        error: NormalizedError | None = None,
        blockers: tuple[Blocker, ...] = (),
    ) -> TaskResult:
        """A result the ledger writes itself, from what it recorded.

        Work that was offered too late is not returned, but every dispatch that
        was recorded and what it is known to have cost stays in the result, and
        so does every review kept beside the run whose reviewer dispatch it
        recorded as done, in the order of the dispatches.
        """
        recorded = tuple(run.agent_runs.values())
        order = {key: place for place, key in enumerate(run.agent_runs)}
        reviews = sorted(
            (
                review
                for review in self._reviews(run.identity.run_id)
                if review.run_id == run.identity.run_id
                and (done := run.agent_runs.get(review.reviewer.agent_run_id)) is not None
                and done.state == "succeeded"
                and done.role is Role.REVIEWER
                and done.model.registry_id == review.reviewer.registry_id
            ),
            key=lambda review: order[review.reviewer.agent_run_id],
        )
        cost = CostSummary.parse(_cost(recorded))
        return TaskResult(
            contract_version="1",
            run_id=run.identity.run_id,
            project=run.identity.project,
            mode=run.identity.mode,
            status=status,
            agent_runs=recorded,
            cost=cost,
            error=error,
            blockers=blockers,
            reviews=tuple(reviews),
            rejected=self._turned_down(run),
            external_actions=tuple(ExternalAction.parse(a) for a in self._reported(run)),
            deployed=False,
            finished_at=now,
        )

    def _turned_down(self, run: _Run) -> tuple[RejectedAnswer, ...]:
        """The answers the router did not take, as kept beside the run (ADR 0029): of a dispatch
        it recorded as succeeded, on that model and in that role, in the order of the
        dispatches."""
        kept: dict[str, RejectedAnswer] = {}
        for answer in self._rejected(run.identity.run_id):
            done = run.agent_runs.get(answer.agent_run_id)
            if (
                done is not None
                and done.state == "succeeded"
                and done.role is answer.role
                and done.model.registry_id == answer.model
            ):
                kept.setdefault(answer.agent_run_id, answer)
        return tuple(kept[key] for key in run.agent_runs if key in kept)

    def _terminate(self, run: _Run, result: TaskResult, now: datetime) -> None:
        run.state = RunState(result.status)
        run.result = result
        run.result_expires_at = now + self._retention
        run.updated_at = now

    def _result_available(self, run: _Run, now: datetime) -> bool:
        return run.result_expires_at is not None and now < run.result_expires_at

    def _progress(self, run: _Run, now: datetime, phase: Any, message: str) -> None:
        """A line of the run's progress, at the moment it says. The run was last changed then
        or later: a line written again with an earlier moment (an answer turned down, whose
        note keeps when it was) does not move ``updated_at`` back."""
        run.progress.append(
            ProgressEvent(seq=len(run.progress) + 1, at=now, phase=phase, message=message)
        )
        run.updated_at = max(run.updated_at, now)


class ReferenceStore:
    """In-memory ``LedgerStore``.

    Every ``open`` hands the state to a new ledger and cuts off the previous one,
    as a process restart does: nothing the old ledger still does reaches the store.
    """

    def __init__(
        self,
        authority: Authority,
        versions: ConfigVersions,
        resolve: Resolver,
        retention: timedelta,
    ) -> None:
        self._arguments = (authority, versions, resolve)
        self._retention = retention
        self._state = _State()

    def open(self) -> Ledger:
        self._state = copy.deepcopy(self._state)
        return ReferenceLedger(*self._arguments, retention=self._retention, state=self._state)
