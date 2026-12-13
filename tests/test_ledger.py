"""The persistent ledger: one transaction with the budget, takeover, and what it keeps beside runs.

The lifecycle rules themselves are the scenarios' (``test_scenarios.py`` runs
every one of them against this store as well).
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from conftest import ROOT
from test_budget import FALLBACK, LIMITS, _metered

from agent_router.budget.account import BudgetRefused
from agent_router.budget.store import APPLICATION, USAGE_FILE, SqliteUsageStore, UsageStoreError
from agent_router.contracts import harness
from agent_router.contracts.api import ErrorCode
from agent_router.contracts.dispatch import DispatchTerms
from agent_router.contracts.lifecycle import Caller, Grant, GrantedWorkspace, LedgerError
from agent_router.contracts.run import AgentRun
from agent_router.ledger.store import Artifact, Child, Recorded, SqliteLedger, SqliteStore

NOW = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)
IDENTITY = FALLBACK.identity
CALLER = Caller(IDENTITY.principal, 0)


def _store(tmp_path: Path) -> SqliteStore:
    """A store whose one grant is the fallback journey's project and workspace."""
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    workspace = IDENTITY.workspace
    grant = Grant(
        project=IDENTITY.project,
        modes=frozenset({IDENTITY.mode}),
        workspaces=(
            GrantedWorkspace(workspace.repository, workspace.root, workspace.base_revision),
        ),
    )
    authority = {(IDENTITY.principal.tenant, IDENTITY.principal.id): (grant,)}
    return SqliteStore(
        SqliteUsageStore(state / USAGE_FILE),
        authority,
        IDENTITY.config_versions,
        lambda _cwd: workspace.root,
    )


def _running(tmp_path: Path) -> tuple[SqliteStore, SqliteLedger, Recorded, str]:
    """A started run with its account: the store, the ledger, the budget and the run ID."""
    store = _store(tmp_path)
    ledger = store.open()
    run_id = ledger.submit(CALLER, FALLBACK.request, NOW).run_id
    ledger.start(run_id, NOW)
    budgets = Recorded(store.file, ledger)
    budgets.open(
        ledger.identity(run_id), FALLBACK.request, FALLBACK.policy(), FALLBACK.registry, NOW
    )
    return store, ledger, budgets, run_id


def _dispatch(run_id: str, number: int, **options: Any) -> AgentRun:
    """A metered dispatch of the journey, as this run's: the end and what was authorized."""
    document = harness.rebind(_metered(number, **options).model_dump(mode="json"), run_id)
    document["run_id"] = run_id
    return AgentRun.parse(document)


def _terms() -> DispatchTerms:
    return DispatchTerms(policy=FALLBACK.policy(), registry=FALLBACK.registry)


def test_a_place_in_the_budget_and_the_record_of_the_dispatch_are_one_step(tmp_path: Path) -> None:
    _store, ledger, budgets, run_id = _running(tmp_path)
    end = _dispatch(run_id, 1, cost={"basis": "measured", "usd": "0.004"})
    authorized = AgentRun.parse(harness.opened(end.model_dump(mode="json")))
    budgets.reserve(run_id, authorized, _terms(), NOW, **LIMITS)
    assert ledger.run(run_id).agent_runs == {authorized.agent_run_id: authorized}
    assert store_hold(budgets, run_id, authorized.agent_run_id) == "open"
    # The same place asked again is a replay: the ledger is not asked again.
    assert budgets.reserve(run_id, authorized, _terms(), NOW, **LIMITS).outcome == "replay"
    budgets.launch(run_id, authorized.agent_run_id, NOW)
    budgets.settle(run_id, end, NOW)
    assert ledger.run(run_id).agent_runs == {end.agent_run_id: end}
    assert store_hold(budgets, run_id, end.agent_run_id) == "measured"


def store_hold(budgets: Recorded, run_id: str, agent_run_id: str) -> str | None:
    account = budgets.account(run_id)
    assert account is not None
    hold = account.hold(agent_run_id)
    return None if hold is None else hold.state


def test_what_the_ledger_refuses_undoes_the_place_in_the_budget(tmp_path: Path) -> None:
    """A dispatch the ledger does not authorize gets no place, and its record no end."""
    _store, ledger, budgets, run_id = _running(tmp_path)
    end = _dispatch(run_id, 1)
    authorized = AgentRun.parse(harness.opened(end.model_dump(mode="json")))
    before = budgets.account(run_id)
    # A dispatch whose record is of another node's attempt the ledger has: refused there.
    ledger.authorize_dispatch(run_id, authorized)
    with pytest.raises(LedgerError) as refused:
        budgets.reserve(run_id, authorized, _terms(), NOW, **LIMITS)
    assert refused.value.code is ErrorCode.INTERNAL
    assert budgets.account(run_id) == before
    # An end the ledger refuses is not settled either: this one was never given a place.
    other = _dispatch(run_id, 2, node="other")
    with pytest.raises(Exception):  # noqa: B017 - the budget refuses it first or the ledger does
        budgets.settle(run_id, other, NOW)
    assert budgets.account(run_id) == before
    assert other.agent_run_id not in ledger.run(run_id).agent_runs


def test_a_refused_place_records_no_dispatch(tmp_path: Path) -> None:
    """A dispatch the budget refuses is not authorized in the ledger."""
    _store, ledger, budgets, run_id = _running(tmp_path)
    end = _dispatch(run_id, 1)
    authorized = AgentRun.parse(harness.opened(end.model_dump(mode="json")))
    with pytest.raises(BudgetRefused):
        budgets.reserve(run_id, authorized, _terms(), NOW, input_tokens=10**9, output_tokens=10**9)
    assert ledger.run(run_id).agent_runs == {}


def test_a_new_opening_takes_the_store_over(tmp_path: Path) -> None:
    from agent_router.contracts.lifecycle import LedgerTakenOver

    store = _store(tmp_path)
    old = store.open()
    run_id = old.submit(CALLER, FALLBACK.request, NOW).run_id
    assert old.holds()
    new = store.open()
    # The old one says so before it writes, and its writes are refused as what they are.
    assert not old.holds() and new.holds()
    with pytest.raises(LedgerTakenOver, match="taken it over"):
        old.start(run_id, NOW)
    assert new.start(run_id, NOW).value == "running"
    assert new.queued() == ()


def test_a_note_of_an_answer_written_late_keeps_its_moment_and_not_the_runs_last_change(
    tmp_path: Path,
) -> None:
    """An answer turned down is noted with when it was (ADR 0029), also when the note is
    written after something else changed the run, a cancellation say: its progress line is
    at that moment, and the run's ``updated_at`` stays the later change, never going back."""
    from agent_router.ledger.store import REJECTED_NOTE

    ledger = _store(tmp_path).open()
    run_id = ledger.submit(CALLER, FALLBACK.request, NOW).run_id
    ledger.start(run_id, NOW)
    decided, cancelled = NOW + timedelta(seconds=1), NOW + timedelta(seconds=2)
    ledger.cancel(CALLER, run_id, cancelled)
    assert ledger.status(CALLER, run_id, cancelled).updated_at == cancelled
    name = f"{REJECTED_NOTE}arun_{'1' * 32}"
    ledger.turned_down(run_id, name, "{}", decided, "planning", "the plan was not taken")
    status = ledger.status(CALLER, run_id, cancelled)
    assert status.updated_at == cancelled
    line = ledger.run(run_id).progress[-1]
    assert (line.at, line.message) == (decided, "the plan was not taken")


def test_no_run_is_accepted_with_the_note_of_an_answer_turned_down(tmp_path: Path) -> None:
    """The name of an answer turned down is ``turned_down``'s alone, also among the notes a run
    is accepted with: refused before the run is made, and before what accepting it calls."""
    from agent_router.ledger.store import REJECTED_NOTE

    ledger = _store(tmp_path).open()
    called: list[int] = []
    with pytest.raises(LedgerError, match="kept with its word"):
        ledger.submit(
            CALLER,
            FALLBACK.request,
            NOW,
            notes={f"{REJECTED_NOTE}arun_{'0' * 32}": "{}"},
            accepted=lambda: called.append(1),
        )
    assert called == [] and ledger.queued() == ()


@pytest.mark.parametrize("pending", [False, True], ids=["interrupted", "an-action-unknown"])
def test_a_run_recovered_alone_says_why_and_no_other_run_does(
    tmp_path: Path, pending: bool
) -> None:
    """``recover_run`` recovers one run, with the error the supervisor knows of it: a run that
    fails is failed with it, and one blocked on an action whose outcome is not known says it
    beside. Recovering every run (``recover``) takes no error, and says of each that it was
    interrupted; the reference ledger is the same (ADR 0029)."""
    from agent_router.contracts.lifecycle import Ledger
    from agent_router.contracts.run import NormalizedError

    store = _store(tmp_path)
    ledger: Ledger = store.open()
    first = ledger.submit(CALLER, FALLBACK.request, NOW).run_id
    other = FALLBACK.request.model_copy(update={"idempotency_key": "key-other"})
    second = ledger.submit(CALLER, other, NOW).run_id
    for run_id in (first, second):
        ledger.start(run_id, NOW)
    if pending:
        ledger.begin_action(first, "push-run-branch", "a" * 40)
    why = NormalizedError(code="internal", message="the ledger refused it; here", retryable=False)
    ledger.recover_run(first, NOW, lambda *_: "unknown", error=why)
    assert ledger.status(CALLER, second, NOW).state == "running"
    result = ledger.result(CALLER, first, NOW)
    if pending:
        assert result.status == "blocked" and result.error is None
        assert [one.code for one in result.blockers] == [
            "uncertain_external_action",
            "router_error",
        ]
        assert result.blockers[1].message == why.message
    else:
        assert result.status == "failed" and result.error == why
    ledger.recover(NOW, lambda *_: "unknown")
    ended = ledger.result(CALLER, second, NOW)
    assert ended.status == "failed" and ended.error is not None
    assert ended.error.code == "interrupted"


def test_what_the_supervisor_keeps_beside_a_run(tmp_path: Path) -> None:
    store = _store(tmp_path)
    ledger = store.open()
    run_id = ledger.submit(CALLER, FALLBACK.request, NOW).run_id
    ledger.note(run_id, "pin", "{}")
    ledger.note(run_id, "pin", "{}")
    with pytest.raises(LedgerError):
        ledger.note(run_id, "pin", '{"other": 1}')
    assert ledger.read_note(run_id, "pin") == "{}"
    assert ledger.read_note(run_id, "workspace") is None

    child = Child(run_id, "arun_" + "1" * 32, 4242, "1234")
    ledger.started(child)
    assert store.open().children() == [child]
    ledger = store.open()
    ledger.gone(run_id, child.agent_run_id)
    assert ledger.children() == []

    artifact = Artifact(run_id, "diff", "diff", "sha256:" + "a" * 64, 10, "b" * 40, "c" * 40)
    ledger.keep_artifact(artifact)
    ledger.keep_artifact(artifact)
    with pytest.raises(LedgerError):
        ledger.keep_artifact(Artifact(run_id, "diff", "diff", "sha256:" + "b" * 64, 10))
    assert ledger.artifacts(run_id) == [artifact]

    ledger.keep_document("registry", "7", "sha256:x", b"{}")
    with pytest.raises(LedgerError):
        ledger.keep_document("registry", "7", "sha256:y", b"{ }")
    assert ledger.document("registry", "7") == ("sha256:x", b"{}")
    assert ledger.document("registry", "8") is None


def test_a_store_of_the_format_before_the_ledger_is_refused(tmp_path: Path) -> None:
    """Format 3 had no ledger. It is refused as it is and nothing in it is changed."""
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    path = state / USAGE_FILE
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE accounts (run_id TEXT PRIMARY KEY)")
    db.execute(f"PRAGMA application_id = {APPLICATION}")
    db.execute("PRAGMA user_version = 3")
    db.commit()
    db.close()
    path.chmod(0o600)
    before = path.read_bytes()
    with pytest.raises(UsageStoreError, match="format 3 and this release reads format 5"):
        SqliteUsageStore(path)
    assert path.read_bytes() == before


def test_the_scenarios_name_the_persistent_store() -> None:
    from test_scenarios import STORES

    assert "sqlite" in STORES
    assert (ROOT / "fixtures" / "v1" / "scenarios" / "recovery-keeps-the-record.yaml").is_file()
